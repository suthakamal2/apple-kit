"""Physical-device verbs: list, deploy (generate → signed build → install → launch → verify), launch,
logs (wireless trace pull) and crashlogs (wireless ``systemCrashLogs`` domain).

Every ``xcodebuild`` / ``xcodegen`` / ``devicectl`` call goes through ``aqua.run`` (GUI domain).
devicectl output is consumed only through ``--json-output`` files, the one supported script interface.
A locked device makes the ``launch`` stage BLOCKED with detail ``needs_unlock`` (exit 2), never failed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import time
import uuid
from collections import deque
from pathlib import Path

from apple_kit import aqua, bridge, governor, locks, project, xcode_path
from apple_kit.receipt import BlockedError, Receipt

DD_ROOT = Path("~/Library/Caches/apple-kit/dd").expanduser()
JSON_DIR = Path("~/Library/Caches/apple-kit/devicectl").expanduser()
UNREACHABLE = {"unavailable"}
LOCKED_MARKERS = ("10002", "locked", "Locked", "passcode", "PasscodeLocked")
# devicectl/xcodebuild wording for "paired but the tunnel cannot be brought up right now"
UNREACHABLE_MARKERS = ("could not be established", "rejected the Bluetooth", "code 4000", "code 1035",
                       "ControlChannelConnectionError", "peer is no longer reachable",
                       "Timed out waiting for all destinations", "Unable to find a destination")
OTA_UNAVAILABLE = "ota is not available in apple-kit"


# --- apple.toml access ---------------------------------------------------------

def app_cfg(slug: str) -> dict:
    """The ``apple.toml`` view of app ``slug`` used by the device and mac verbs."""
    try:
        proj = project.load_project()
        found = project.app(proj, slug)
    except project.ProjectError as exc:
        raise BlockedError(str(exc)) from exc
    watch_app = found.watch_app
    return {
        "slug": found.slug,
        "bundle": found.bundle,
        "dir": found.dir,
        "project": found.project,
        "scheme": found.scheme,
        "process": found.process,
        "product": found.product,
        "signing": found.signing,
        "platforms": list(found.platforms),
        "watch": list(found.watch),
        "build": found.build,
        "model": found.model,
        "ota_target": found.ota_target,
        "watch_app": (
            {"scheme": watch_app.scheme, "product": watch_app.product, "bundle": watch_app.bundle}
            if watch_app is not None
            else None
        ),
        "app_dir": str((proj.root / found.dir).absolute()),
    }


def repo_root() -> Path:
    """The project root (the directory holding ``apple.toml``)."""
    try:
        return project.load_project().root
    except project.ProjectError as exc:
        raise BlockedError(str(exc)) from exc


def ensure_model(slug: str) -> str | None:
    """``cfg["model"]`` when it names an existing path under the project root, else a block.

    Checks the model path only; nothing is provisioned.
    """
    cfg = app_cfg(slug)
    model = cfg.get("model")
    if not model:
        return None
    root = repo_root()
    path = Path(model).expanduser()
    resolved = path if path.is_absolute() else root / path
    if not resolved.exists():
        raise BlockedError(f"model asset missing: {model}")
    return model


# --- devicectl plumbing --------------------------------------------------------

def _devicectl(args: list[str], *, timeout: float = 120, developer_dir: str | None = None,
               log_path: str | None = None) -> tuple[aqua.Result, dict | None]:
    """Run ``xcrun devicectl <args> --json-output <tmp>`` in Aqua; return (result, parsed JSON or None)."""
    JSON_DIR.mkdir(parents=True, exist_ok=True)
    out = JSON_DIR / f"{uuid.uuid4().hex}.json"
    try:
        res = aqua.run(["xcrun", "devicectl", *args, "--json-output", str(out)], timeout=timeout,
                       developer_dir=developer_dir, log_path=log_path)
        try:
            data = json.loads(out.read_text())
        except (OSError, json.JSONDecodeError):
            data = None
        return res, data
    finally:
        out.unlink(missing_ok=True)


def _err(res: aqua.Result, data: dict | None) -> str:
    """One-line error from a devicectl JSON envelope, falling back to the stderr tail."""
    e = (data or {}).get("error") or {}
    ui = e.get("userInfo") or {}
    msg = (ui.get("NSLocalizedDescription") or {}).get("string") if isinstance(
        ui.get("NSLocalizedDescription"), dict) else ui.get("NSLocalizedDescription")
    code = e.get("code")
    if msg:
        return f"{msg} (code {code})" if code is not None else str(msg)
    lines = [ln.strip() for ln in (res.stderr or res.stdout).splitlines() if ln.strip()]
    tail = next((ln for ln in lines if ln.lower().startswith("error")), lines[-1] if lines else "")
    return f"rc={res.rc}{' (timed out)' if res.timed_out else ''} {tail}"[:400]


def _looks_locked(text: str) -> bool:
    return any(m in text for m in LOCKED_MARKERS)


def _slim(d: dict) -> dict:
    dp, hp, cp = d.get("deviceProperties", {}), d.get("hardwareProperties", {}), d.get("connectionProperties", {})
    return {
        "name": dp.get("name"),
        "identifier": d.get("identifier"),
        "udid": hp.get("udid"),
        "platform": hp.get("platform"),
        "device_type": hp.get("deviceType"),
        "model": hp.get("marketingName") or hp.get("productType"),
        "os": dp.get("osVersionNumber"),
        "os_build": dp.get("osBuildUpdate"),
        "transport": cp.get("transportType"),
        "tunnel": cp.get("tunnelState"),
        "paired": cp.get("pairingState") == "paired",
        "developer_mode": dp.get("developerModeStatus"),
        "reality": hp.get("reality"),
        "reachable": cp.get("tunnelState") not in UNREACHABLE and cp.get("pairingState") == "paired",
    }


def list_devices() -> list[dict]:
    res, data = _devicectl(["list", "devices"], timeout=60)
    if data is None:
        raise RuntimeError(f"devicectl list devices: {_err(res, data)}")
    devs = [_slim(d) for d in (data.get("result") or {}).get("devices", [])]
    # CoreDevice also lists booted simulators (reality=virtual, transport=sameMachine); those belong to `sim`.
    return [d for d in devs if d["reality"] != "virtual" and d["transport"] != "sameMachine"]


def lock_state(identifier: str) -> dict:
    """``{locked: bool|None, passcode_required, unlocked_since_boot, error}`` via ``device info lockState``."""
    res, data = _devicectl(["device", "info", "lockState", "--device", identifier], timeout=45)
    r = (data or {}).get("result")
    if res.rc != 0 or not r:
        return {"locked": None, "error": _err(res, data)}
    return {"locked": bool(r.get("passcodeRequired")), "passcode_required": r.get("passcodeRequired"),
            "unlocked_since_boot": r.get("unlockedSinceBoot"), "error": None}


def _unreachable(text: str) -> bool:
    return any(m in text for m in UNREACHABLE_MARKERS)


def _probe_reachable(dev: dict, st) -> None:
    """Cheap connection probe (lockState) so an unreachable device blocks before a long build."""
    ls = lock_state(dev["identifier"])
    st.data["lock_state"] = ls
    if ls.get("locked") is None and _unreachable(ls.get("error") or ""):
        raise BlockedError(f"device_unavailable: {dev['name']} paired but not connectable: {ls['error']}")


def _connect(target: str, dev: dict, st, *, use_bridge: bool = True) -> dict:
    """Return ``dev`` once CoreDevice can reach it. If it cannot and the bridge has the device saved, start
    the tailnet bridge, wait for Ready and resolve again; otherwise re-raise the original block."""
    try:
        if not dev["reachable"]:
            raise BlockedError(f"device_unavailable: {dev['name']} tunnel={dev['tunnel']} paired={dev['paired']}")
        _probe_reachable(dev, st)
        return dev
    except BlockedError as exc:
        name = bridge.profile_for(dev.get("udid")) if use_bridge else None
        if not name:
            raise
        status = bridge.up(name)
        st.data["bridge"] = {k: status.get(k) for k in ("name", "status", "network", "detail", "ready")}
        if not status["ready"]:
            raise BlockedError(f"{exc}; tailnet bridge {name} not ready: {status.get('status')}"
                               f"{' ' + str(status['detail']) if status.get('detail') else ''}") from exc
        dev = resolve_device(target, list_devices())
        if not dev["reachable"]:
            raise BlockedError(f"device_unavailable: {dev['name']} still tunnel={dev['tunnel']} "
                               f"with tailnet bridge {name} ready") from exc
        _probe_reachable(dev, st)
        st.data["via"] = "tailnet-bridge"
        return dev


def resolve_device(target: str, devices: list[dict]) -> dict:
    """A device name, ``watch`` / ``iphone`` / ``ipad`` (first reachable of that kind),
    a CoreDevice identifier, or a hardware UDID."""
    t = target.strip()
    kinds = {"watch": "appleWatch", "iphone": "iPhone", "phone": "iPhone", "ipad": "iPad"}
    if t.lower() in kinds:
        cands = [d for d in devices if d["device_type"] == kinds[t.lower()]]
        cands.sort(key=lambda d: not d["reachable"])
        if not cands:
            raise BlockedError(f"device_unavailable: no paired {kinds[t.lower()]} known to CoreDevice")
        return cands[0]
    for d in devices:
        if t in (d["identifier"], d["udid"]) or (d["name"] or "").lower() == t.lower():
            return d
    raise BlockedError(f"device_unavailable: {t!r} is not a CoreDevice device "
                       f"(known: {', '.join(str(d['name']) for d in devices)})")


# --- toolchain -----------------------------------------------------------------

def _sdk_version(developer_dir: str, sdk: str) -> str | None:
    if not Path(developer_dir).exists():
        return None
    res = aqua.run(["xcrun", "--sdk", sdk, "--show-sdk-version"], developer_dir=developer_dir, timeout=60)
    return res.stdout.strip() if res.rc == 0 and res.stdout.strip() else None


def _major(v: str | None) -> int:
    try:
        return int(str(v).split(".")[0])
    except ValueError:
        return 0


def select_xcode(platform: str, os_version: str | None) -> dict:
    """The toolchain package's ``select_xcode`` when present; else the first installed Xcode (releases
    newest first, then betas) whose device SDK major version covers the device OS."""
    try:
        from apple_kit import toolchain

        x = toolchain.select_xcode(platform=platform, target_os=os_version, purpose="device")
        path = str(getattr(x, "path", x))
        dev = path if path.endswith("/Contents/Developer") else f"{path.rstrip('/')}/Contents/Developer"
        return {"developer_dir": dev, "version": getattr(x, "version", None), "via": "toolchain"}
    except (ImportError, AttributeError):  # toolchain not available (or older API): local fallback
        pass
    sdk = "watchos" if platform == "watchOS" else "iphoneos"
    seen = []
    for dev in xcode_path.device_candidates():
        v = _sdk_version(dev, sdk)
        seen.append(f"{Path(dev).parents[1].name}:{sdk}{v}")
        if v and _major(v) >= _major(os_version):
            return {"developer_dir": dev, "sdk": f"{sdk}{v}", "via": "fallback"}
    raise BlockedError(f"no installed Xcode has a {sdk} SDK for {platform} {os_version} ({', '.join(seen)})")


# --- small helpers -------------------------------------------------------------

def _git_sha(repo: Path) -> str | None:
    try:
        r = subprocess.run(["git", "-C", str(repo), "rev-parse", "--short=12", "HEAD"], text=True,
                           capture_output=True, timeout=10)
        return r.stdout.strip() or None
    except (OSError, subprocess.TimeoutExpired):
        return None


def _sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _build_errors(text: str, n: int = 3) -> str:
    errs = [ln.strip() for ln in text.splitlines()
            if re.match(r"^(/\S+:\d+:\d+: error: |error: |xcodebuild: error: )", ln.strip())]
    return " | ".join(list(dict.fromkeys(errs))[:n])[:600] if errs else ""


def _target(cfg: dict, dev: dict) -> dict:
    """What to build for this device: the app itself, or its embedded watch app on a watch."""
    if dev["platform"] == "watchOS":
        w = cfg.get("watch_app")
        if not w:
            raise BlockedError(f"no_watch_target: {cfg['slug']} has no watchOS app "
                               f"(platforms={cfg.get('platforms')})")
        return {"scheme": w["scheme"], "product": w["product"], "process": w["product"], "bundle": w["bundle"],
                "sdk": "watchos"}
    if dev["platform"] not in (cfg.get("platforms") or ["iOS"]):
        raise BlockedError(f"platform_mismatch: {cfg['slug']} has no {dev['platform']} target")
    return {"scheme": cfg["scheme"], "product": cfg["product"], "process": cfg["process"], "bundle": cfg["bundle"],
            "sdk": "iphoneos"}


# --- launch + verify (shared by deploy and launch) --------------------------------

def _launch(r: Receipt, dev: dict, tgt: dict, developer_dir: str | None) -> None:
    with r.stage("launch") as st:
        ls = lock_state(dev["identifier"])
        st.data["lock_state"] = ls
        if ls.get("locked"):
            raise BlockedError("needs_unlock: device is locked (passcode required); unlock it and rerun "
                               "`device launch`")
        res, data = _devicectl(["device", "process", "launch", "--device", dev["identifier"],
                                "--terminate-existing", tgt["bundle"]], timeout=120, developer_dir=developer_dir)
        if res.rc != 0:
            msg = _err(res, data)
            if _looks_locked(msg + res.stderr):
                raise BlockedError(f"needs_unlock: {msg}")
            raise RuntimeError(f"launch failed: {msg}")
        pid = ((data or {}).get("result") or {}).get("process", {}).get("processIdentifier")
        st.data["pid"] = pid
        st.detail = f"launched {tgt['bundle']}" + (f" pid={pid}" if pid else "")


def _running(dev: dict, tgt: dict, developer_dir: str | None) -> dict | None:
    res, data = _devicectl(["device", "info", "processes", "--device", dev["identifier"]], timeout=60,
                           developer_dir=developer_dir)
    if res.rc != 0 or not data:
        raise RuntimeError(f"process listing failed: {_err(res, data)}")
    needle = f"/{tgt['product']}.app/{tgt['process']}"
    for p in (data.get("result") or {}).get("runningProcesses", []):
        if (p.get("executable") or "").endswith(needle):
            return p
    return None


def _verify(r: Receipt, dev: dict, tgt: dict, developer_dir: str | None, attempts: int = 6,
            delay: float = 1.5) -> None:
    if not any(s.name == "launch" and s.status == "passed" for s in r.stages):
        r.add("verify", "skipped", "launch did not pass")
        return
    with r.stage("verify") as st:
        for i in range(attempts):
            proc = _running(dev, tgt, developer_dir)
            if proc:
                st.data = proc
                st.detail = f"{tgt['process']} running pid={proc.get('processIdentifier')}"
                return
            if i < attempts - 1:
                time.sleep(delay)
        raise RuntimeError(f"{tgt['product']}.app/{tgt['process']} not in device process list after launch "
                           "(crashed on start or exited)")


# --- verbs -----------------------------------------------------------------------

def _lock_word(d: dict) -> str:
    if d.get("locked") is not None:
        return "locked" if d["locked"] else "unlocked"
    err = d.get("error") or ""
    return "unreachable" if err == "unreachable" or _unreachable(err) else "unknown"


def cmd_list(args) -> Receipt:
    r = Receipt(command="device list")
    devices: list[dict] = []
    with r.stage("list") as st:
        devices = list_devices()
        st.detail = f"{len(devices)} paired devices, {sum(d['reachable'] for d in devices)} reachable"
    if devices and not getattr(args, "no_lock_probe", False):
        with r.stage("lock-probe") as st:
            for d in devices:
                d.update(lock_state(d["identifier"]) if d["reachable"] else {"locked": None,
                                                                               "error": "unreachable"})
            st.detail = ", ".join(f"{d['name']}={_lock_word(d)}" for d in devices)
    r.context["devices"] = devices
    return r


def _deploy_ota(r: Receipt, args, cfg) -> Receipt:
    with r.stage("ota"):
        raise BlockedError(OTA_UNAVAILABLE)
    return r


def _deploy_generate(r: Receipt, args, cfg, app_dir: Path, ev: Path) -> None:
    with r.stage("generate") as st:
        st.data["model"] = ensure_model(args.app)
        if (app_dir / "project.yml").exists():
            res = aqua.run(["xcodegen", "generate"], cwd=app_dir, timeout=300, log_path=ev / "xcodegen.log")
            if res.rc != 0:
                raise RuntimeError(f"xcodegen rc={res.rc}: {res.tail(300)}")
            st.detail = f"xcodegen ok ({res.duration_s:.1f}s); model {st.data['model']}"
        else:
            st.detail = "no project.yml; using committed project"


def _deploy_build(r: Receipt, args, cfg, dev: dict, tgt: dict, ddir: str, app_dir: Path, ev: Path) -> Path | None:
    dd = DD_ROOT / f"dev-{cfg['slug']}"
    product = dd / f"Build/Products/Debug-{tgt['sdk']}" / f"{tgt['product']}.app"
    with r.stage("build") as st:
        creds = project.asc_credentials(project.load_project()) if cfg["signing"] == "asc-auto" else None
        if cfg["signing"] == "asc-auto" and not creds:
            raise BlockedError("asc_credentials_missing: ASC_ISSUER_ID or the .p8 key is unavailable")
        # Same Info.plist build stamp (KIT_BUILD_SHA) the shell build scripts pass; telemetry reports it as ``sha``.
        sha = _git_sha(repo_root())
        cmd = ["xcodebuild", "-project", cfg["project"], "-scheme", tgt["scheme"], "-configuration", "Debug",
               "-destination", f"id={dev['udid']}", "-derivedDataPath", str(dd), "-skipMacroValidation",
               *([f"KIT_BUILD_SHA={sha}"] if sha else []),
               *project.signing_args(cfg["signing"], creds), "build"]
        log = ev / "xcodebuild.log"
        st.log_path = str(log)
        st.data["cmd"] = project.redact(cmd, creds)
        with locks.hold(f"derived:{dd}", timeout=1800), governor.heavy("device build") as slot:
            st.data["governor"] = slot
            res = aqua.run(governor.wrap(governor.xcodebuild(cmd)), cwd=app_dir, developer_dir=ddir, timeout=2400,
                           log_path=log)
        if res.rc != 0:
            text = res.stdout + "\n" + res.stderr
            if log.exists():
                text = log.read_text(errors="replace")
            if _unreachable(text):
                raise BlockedError(f"device_unavailable: xcodebuild cannot reach {dev['name']}: "
                                   f"{_build_errors(text) or res.tail(200)}")
            raise RuntimeError(f"xcodebuild rc={res.rc}{' timed out' if res.timed_out else ''}: "
                               f"{_build_errors(text) or res.tail(300)}")
        if not product.exists():
            raise RuntimeError(f"build succeeded but {product} is missing")
        sha = _sha256(product / tgt["process"])
        r.context["artefact_sha256"] = sha
        r.artefacts.append(str(product))
        st.detail = f"{tgt['scheme']} signed ({cfg['signing']}) in {res.duration_s:.0f}s sha256={(sha or '?')[:12]}"
    if r.failed:
        return None
    return product


def _devicectl_install(dev: dict, product: Path, ddir: str, args) -> tuple[int, dict, str]:
    res, data = _devicectl(["device", "install", "app", "--device", dev["identifier"], str(product)],
                           timeout=900, developer_dir=ddir)
    if res.rc != 0:
        msg = _err(res, data)
        if _unreachable(msg + res.stderr) and not getattr(args, "no_bridge", False):
            name = bridge.profile_for(dev.get("udid"))
            if name and bridge.up(name).get("ready"):
                res, data = _devicectl(
                    ["device", "install", "app", "--device", dev["identifier"], str(product)],
                    timeout=900,
                    developer_dir=ddir,
                )

    msg = _err(res, data) if res.rc != 0 else ""
    return res.rc, data or {}, msg + (res.stderr if res.rc != 0 else "")


def _deploy_install(r: Receipt, args, dev: dict, tgt: dict, ddir: str, product: Path) -> None:
    with locks.hold(f"device:{dev['identifier']}", timeout=900):
        with r.stage("install") as st:
            rc, data, err_msg = _devicectl_install(dev, product, ddir, args)

            if rc != 0:
                if "0xe8008012" in err_msg or "not included in" in err_msg:
                    raise RuntimeError(f"install rejected (device not in provisioning profile): {err_msg}")
                if _looks_locked(err_msg):
                    raise BlockedError(f"needs_unlock: {err_msg}")
                raise RuntimeError(f"install failed: {err_msg}")

            inst = (data.get("result") or {}).get("installedApplications") or [{}]
            st.data = {"bundle": inst[0].get("bundleID"), "url": inst[0].get("installationURL")}
            st.detail = f"installed {inst[0].get('bundleID') or tgt['bundle']} on {dev['name']}"
        if r.failed:
            return
        if args.no_launch:
            r.add("launch", "skipped", "--no-launch")
            r.add("verify", "skipped", "--no-launch")
            return
        _launch(r, dev, tgt, ddir)
        _verify(r, dev, tgt, ddir)


def cmd_deploy(args) -> Receipt:
    r = Receipt(command="device deploy")
    r.context.update(app=args.app, device_arg=args.device)
    cfg = dev = tgt = None
    with r.stage("resolve") as st:
        # Project resolution lives inside the stage so a missing apple.toml blocks (exit 2),
        # never escapes as a BlockedError traceback.
        cfg = app_cfg(args.app)
        r.context["commit"] = _git_sha(repo_root())
        if args.ota:
            st.detail = f"{args.app} → OTA (target={cfg.get('ota_target')})"
        else:
            dev = resolve_device(args.device, list_devices())
            r.context.update(device=dev["name"], device_id=dev["identifier"], udid=dev["udid"], os=dev["os"])
            tgt = _target(cfg, dev)
            r.context.update(bundle=tgt["bundle"], scheme=tgt["scheme"], signing=cfg["signing"])
            dev = _connect(args.device, dev, st, use_bridge=not getattr(args, "no_bridge", False))
            r.context["via"] = st.data.get("via", "lan")
            st.detail = (f"{args.app}:{tgt['scheme']} → {dev['name']} ({dev['model']}, {dev['platform']} {dev['os']})"
                         + (" via tailnet bridge" if r.context["via"] == "tailnet-bridge" else ""))
    if r.failed:
        return r
    if args.ota:
        return _deploy_ota(r, args, cfg)

    xc = None
    with r.stage("select-xcode") as st:
        xc = select_xcode(dev["platform"], dev["os"])
        r.context["xcode"] = xc
        st.detail = f"{xc['developer_dir']} ({xc.get('sdk') or xc.get('version') or xc['via']})"
    if r.failed:
        return r

    app_dir = Path(cfg["app_dir"])
    ev = r.evidence_dir()

    _deploy_generate(r, args, cfg, app_dir, ev)
    if r.failed:
        return r

    ddir = xc["developer_dir"]
    product = _deploy_build(r, args, cfg, dev, tgt, ddir, app_dir, ev)
    if r.failed or getattr(args, "build_only", False) or not product:
        return r

    _deploy_install(r, args, dev, tgt, ddir, product)
    return r


def _resolve_app_device(r: Receipt, args) -> tuple[dict, dict, dict] | None:
    out = None
    with r.stage("resolve") as st:
        cfg = app_cfg(args.app)
        dev = resolve_device(args.device, list_devices())
        r.context.update(app=args.app, device=dev["name"], device_id=dev["identifier"])
        tgt = _target(cfg, dev)
        r.context["bundle"] = tgt["bundle"]
        dev = _connect(args.device, dev, st, use_bridge=not getattr(args, "no_bridge", False))
        st.detail = f"{tgt['bundle']} on {dev['name']}" + (" via tailnet bridge" if st.data.get("via") else "")
        out = (cfg, dev, tgt)
    return out


def cmd_launch(args) -> Receipt:
    r = Receipt(command="device launch")
    got = _resolve_app_device(r, args)
    if got:
        _, dev, tgt = got
        with locks.hold(f"device:{dev['identifier']}", timeout=600):
            _launch(r, dev, tgt, None)
            _verify(r, dev, tgt, None)
    return r


def _copy_from(dev: dict, domain: str, ident: str | None, source: str, dest: Path,
               timeout: float = 120) -> tuple[bool, str]:
    args = ["device", "copy", "from", "--device", dev["identifier"], "--domain-type", domain,
            *(["--domain-identifier", ident] if ident else []), "--source", source, "--destination", str(dest)]
    res, data = _devicectl(args, timeout=timeout)
    return (res.rc == 0 and dest.exists()), ("" if res.rc == 0 else _err(res, data))


def _log_filename(value: str) -> str:
    """Keep both the remote source and local destination inside their own directories."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*[.]log", value):
        raise argparse.ArgumentTypeError("expected a plain .log filename such as app.log")
    return value


def _line_count(value: str) -> int:
    try:
        count = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected a whole number of lines") from exc
    if count < 0:
        raise argparse.ArgumentTypeError("expected a non-negative line count")
    return count


def cmd_logs(args) -> Receipt:
    r = Receipt(command="device logs")
    got = _resolve_app_device(r, args)
    if not got:
        return r
    _, dev, tgt = got
    with r.stage("pull") as st:
        ev = r.evidence_dir()
        log = _log_filename(args.log_name)
        names = [log, "last_capture.jpg"] if args.include_capture else [log]
        pulled, missing = [], {}
        for name in names:
            ok, err = _copy_from(dev, "appDataContainer", tgt["bundle"], f"Documents/{name}", ev / name)
            if ok:
                pulled.append(name)
                r.artefacts.append(str(ev / name))
            else:
                missing[name] = err or "not present"
        st.data["missing"] = missing
        if log not in pulled:
            raise RuntimeError(f"{log} not pulled: {missing.get(log)}")
        tail = deque(maxlen=args.tail)
        count = 0
        with (ev / log).open(errors="replace") as stream:
            for count, line in enumerate(stream, start=1):
                tail.append(line.rstrip("\n"))
        st.data["tail"] = list(tail)
        st.detail = f"{log} {count} lines" + (" + last_capture.jpg" if len(pulled) > 1 else "")
    return r


def _crashlogs_resolve_proc(args, dev) -> str | None:
    if not args.app:
        return None
    cfg = app_cfg(args.app)
    return cfg["process"] if dev["platform"] != "watchOS" else (cfg.get("watch_app") or {}).get("product")


def _crashlogs_fetch(dev) -> list[dict]:
    res, data = _devicectl(["device", "info", "files", "--device", dev["identifier"], "--domain-type",
                            "systemCrashLogs"], timeout=120)
    if res.rc != 0 or data is None:
        raise BlockedError(f"crashlogs_unavailable: systemCrashLogs domain not readable: {_err(res, data)}")
    return (data.get("result") or {}).get("files", [])


def _crashlogs_filter(allf, proc: str | None) -> tuple[list[dict], list[dict]]:
    valid = [f for f in allf
             if not (f.get("resources") or {}).get("isDirectory") and f.get("name", "").endswith(".ips")]

    # names can carry a subdirectory (e.g. ProxiedDevice-<id>/ = the paired watch's reports)
    files = [f for f in valid if not proc or f["name"].rsplit("/", 1)[-1].startswith(proc)]
    files.sort(key=lambda f: (f.get("metadata") or {}).get("lastModDate", ""), reverse=True)
    return valid, files


def _crashlogs_list_files(dev, proc: str | None, limit: int, st) -> list[dict]:
    allf = _crashlogs_fetch(dev)
    valid, files = _crashlogs_filter(allf, proc)

    st.data["newest"] = [{"name": f["name"], "date": (f.get("metadata") or {}).get("lastModDate")}
                         for f in files[:limit]]
    st.detail = f"{len(files)} .ips" + (f" for {proc}" if proc else "") + f" of {len(valid)} total"

    return files


def _crashlogs_pull_files(dev, files: list[dict], limit: int, r, st) -> None:
    ev = r.evidence_dir()
    got = []
    for f in files[:limit]:
        dest = ev / f["name"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        ok, err = _copy_from(dev, "systemCrashLogs", None, f.get("relativePath") or f["name"], dest)
        if ok:
            got.append(f["name"])
            r.artefacts.append(str(dest))
        else:
            st.data.setdefault("errors", {})[f["name"]] = err

    if not got:
        raise RuntimeError(f"no crash logs copied: {st.data.get('errors')}")
    st.detail = f"copied {len(got)}: {', '.join(got)}"[:300]


def _crashlogs_resolve_device(args, r) -> dict | None:
    with r.stage("resolve") as st:
        dev = _connect(args.device, resolve_device(args.device, list_devices()), st,
                       use_bridge=not getattr(args, "no_bridge", False))
        st.detail = dev["name"] + (" via tailnet bridge" if st.data.get("via") else "")
        r.context.update(device=dev["name"], device_id=dev["identifier"])
        return dev


def cmd_crashlogs(args) -> Receipt:
    r = Receipt(command="device crashlogs")

    dev = _crashlogs_resolve_device(args, r)
    if r.failed:
        return r

    with r.stage("list") as st:
        # The app's process comes from apple.toml: resolve it in-stage so a missing project blocks.
        proc = _crashlogs_resolve_proc(args, dev)
        files = _crashlogs_list_files(dev, proc, args.limit, st)

    if r.failed or not files:
        return r

    with r.stage("pull") as st:
        _crashlogs_pull_files(dev, files, args.limit, r, st)

    return r


def _no_bridge_flag(v) -> None:
    v.add_argument("--no-bridge", action="store_true",
                   help="do not start the tailnet bridge when the device is off this Mac's LAN")


def register(sub) -> None:
    p = sub.add_parser("device", help="physical iPhone / iPad / Apple Watch: list, deploy, launch, logs")
    vs = p.add_subparsers(dest="verb", required=True)

    v = vs.add_parser("list", help="CoreDevice devices with state, transport and lock state")
    v.add_argument("--no-lock-probe", action="store_true")
    v.set_defaults(handler=cmd_list)

    v = vs.add_parser("deploy", help="generate → signed build → install → launch → verify")
    v.add_argument("--app", required=True)
    v.add_argument("--device", default="device",
                   help="device name from `device list`, watch|iphone|ipad, or UDID")
    v.add_argument("--no-launch", action="store_true")
    v.add_argument("--ota", action="store_true",
                   help="OTA hand-off (not available in apple-kit; the deploy stage reports it blocked)")
    v.add_argument("--ref", help="git ref for --ota")
    v.add_argument("--reason")
    _no_bridge_flag(v)
    v.set_defaults(handler=cmd_deploy)

    v = vs.add_parser("launch", help="launch an installed app and verify it is running")
    v.add_argument("--app", required=True)
    v.add_argument("--device", default="device")
    _no_bridge_flag(v)
    v.set_defaults(handler=cmd_launch)

    v = vs.add_parser("logs", help="copy an app log from Documents (default: app.log)")
    v.add_argument("--app", required=True)
    v.add_argument("--device", default="device")
    v.add_argument("--log-name", type=_log_filename, default="app.log", metavar="NAME.log",
                   help="filename in the app's Documents directory (default: app.log)")
    v.add_argument("--include-capture", action="store_true",
                   help="also request the app's Documents/last_capture.jpg if present")
    v.add_argument("--tail", type=_line_count, default=20,
                   help="log lines to include in the receipt (default: 20, 0 omits text). Copies the full file.")
    _no_bridge_flag(v)
    v.set_defaults(handler=cmd_logs)

    v = vs.add_parser("crashlogs", help="list + copy newest .ips crash reports wirelessly")
    v.add_argument("--device", default="device")
    v.add_argument("--app", help="filter to this app's process")
    v.add_argument("--limit", type=int, default=3)
    _no_bridge_flag(v)
    v.set_defaults(handler=cmd_crashlogs)

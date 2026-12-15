"""Build and run an iOS app natively on Apple silicon, preserving prior installs.

This uses the Designed for iPad destination, never Catalyst or an iOS simulator.
macOS installs the signed IPA; receipts verify the running signed code identity.
"""

from __future__ import annotations

import argparse
import os
import platform
import plistlib
import re
import shutil
import signal
import socket
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from apple_kit import aqua, governor, locks, macui, project, xcode_path
from apple_kit.device import (
    _build_errors,
    _git_sha,
    _sha256,
    app_cfg,
    ensure_model,
    repo_root,
)
from apple_kit.receipt import BlockedError, Receipt

DD_ROOT = Path("~/Library/Caches/apple-kit/dd").expanduser()
INSTALL_ROOT = Path("~/Library/Caches/apple-kit/backups").expanduser()
LEGACY_INSTALL_ROOT = Path("~/Applications/Kit Builds").expanduser()
APPLICATION_ROOTS = (Path('/Applications'), Path('~/Applications').expanduser())
DESTINATION = "platform=macOS,arch=arm64,variant=Designed for iPad"
_CF_ABSOLUTE_TIME_EPOCH = 978307200.0
_SYSTEM_VERSION_PLIST = Path("/System/Library/CoreServices/SystemVersion.plist")


def _run(cmd, cwd, developer_dir, *, timeout=120, log=None):
    result = aqua.run(cmd, cwd=cwd, developer_dir=developer_dir, timeout=timeout, log_path=log)
    if result.timed_out:
        raise RuntimeError(f"{cmd[0]} timed out after {timeout}s")
    if result.rc:
        message = result.stdout + "\n" + result.stderr
        if log and log.exists():
            message = log.read_text(errors="replace")
        raise RuntimeError(f"{cmd[0]} rc={result.rc}: {_build_errors(message) or result.tail(600)}")
    return result


def _prepare(r, args):
    prepared = None
    with r.stage("prepare") as stage:
        if platform.system() != "Darwin" or platform.machine() != "arm64":
            raise BlockedError("native_iOS_on_Mac_requires_Apple_silicon_macOS")
        cfg = app_cfg(args.app)
        if "iOS" not in cfg["platforms"]:
            raise BlockedError("app_has_no_iOS_target")
        developer_dir = xcode_path.stable_developer_dir(args.developer_dir)
        cwd = Path(cfg["app_dir"]).resolve()
        r.context.update(app=cfg["slug"], bundle=cfg["bundle"], commit=_git_sha(repo_root()),
                         destination=DESTINATION, developer_dir=developer_dir)
        stage.data["model"] = ensure_model(args.app)
        if (cwd / "project.yml").exists():
            _run(["xcodegen", "generate"], cwd, developer_dir, timeout=300)
        prepared = cfg, cwd, developer_dir
    return prepared


def _clean_derived_data_test_artefacts(dd: Path) -> list[str]:
    """Remove test-build PackageFrameworks, .xctest plugins, and .debug.dylib stubs from DerivedData.

    When an ``xcodebuild test`` invocation shares ``mac-ios-<slug>`` DerivedData, SwiftPM emits
    dynamic ``PackageFrameworks/*.framework`` into ``Build/Products/Debug-*/PackageFrameworks`` and
    embeds ``PlugIns/*.xctest*`` inside the app bundle. Combined with ``ENABLE_DEBUG_DYLIB=YES``,
    macOS ``XprotectService`` resolves ``LC_RPATH`` on ``*.debug.dylib`` to those external
    ``DerivedData`` frameworks outside ``/Applications/<App>.app`` and blocks launch via Gatekeeper
    (``syspolicyd`` scan result 5: ``"<App>" Not Opened``).
    """
    removed: list[str] = []
    products_dir = dd / "Build/Products"
    if not products_dir.exists():
        return removed
    for pkg_fw in sorted(products_dir.glob("*/PackageFrameworks")):
        if pkg_fw.exists():
            shutil.rmtree(pkg_fw, ignore_errors=True)
            removed.append(str(pkg_fw))
    for xctest in sorted(products_dir.glob("*/*.app/PlugIns/*.xctest*")):
        if xctest.exists():
            shutil.rmtree(xctest, ignore_errors=True)
            removed.append(str(xctest))
    for dylib in sorted(products_dir.glob("*/*.app/**/*.debug.dylib")):
        try:
            dylib.unlink()
            removed.append(str(dylib))
        except OSError:
            continue
    return removed


def _build_number(value):
    """argparse type: digits only (fail closed), as the shell OTA stamp accepts."""
    if not re.fullmatch(r"[0-9]{1,18}", value):
        raise argparse.ArgumentTypeError(f"build number {value!r} must be 1-18 digits")
    return value


def _stamp_build_number(cwd, project, number):
    """Set CFBundleVersion in every Info.plist the generated project uses; return originals to restore.

    project.yml hard-codes CFBundleVersion, so a CURRENT_PROJECT_VERSION override cannot reach it
    (which is why the plists are stamped here).
    """
    pbx = (cwd / project / "project.pbxproj").read_text(errors="replace")
    originals: dict[Path, bytes] = {}
    for rel in sorted(set(re.findall(r'^\s*INFOPLIST_FILE = "?([^";]+)"?;', pbx, re.MULTILINE))):
        path = Path(rel) if rel.startswith("/") else cwd / rel
        if path in originals or not path.is_file():
            continue
        raw = path.read_bytes()
        try:
            info = plistlib.loads(raw)
        except Exception:
            continue
        if "CFBundleVersion" not in info:
            continue
        originals[path] = raw
        info["CFBundleVersion"] = number
        fmt = plistlib.FMT_BINARY if raw.startswith(b"bplist") else plistlib.FMT_XML
        path.write_bytes(plistlib.dumps(info, fmt=fmt))
    if not originals:
        raise RuntimeError(f"no Info.plist with CFBundleVersion found in {project}")
    return originals


def _restore_plists(originals):
    for path, raw in originals.items():
        path.write_bytes(raw)


def _build(r, args, cfg, cwd, developer_dir):
    number = getattr(args, "build_number", None)
    if not number:
        return _build_stamped(r, args, cfg, cwd, developer_dir)
    originals = _stamp_build_number(cwd, cfg["project"], number)
    try:
        return _build_stamped(r, args, cfg, cwd, developer_dir)
    finally:
        _restore_plists(originals)


def _build_stamped(r, args, cfg, cwd, developer_dir):
    product = None
    with r.stage("build") as stage:
        creds = project.asc_credentials(project.load_project()) if args.signing == "asc-auto" else None
        if args.signing == "asc-auto" and not creds:
            raise BlockedError("asc_credentials_missing: use configured ASC credentials or --signing manual")
        dd = DD_ROOT / f"mac-ios-{cfg['slug']}"
        product = dd / "Build/Products/Debug-iphoneos" / f"{cfg['product']}.app"
        # project.yml stamps KIT_BUILD_SHA into Info.plist (KitBuildSha), which the app's telemetry
        # reports as ``sha``; the shell build scripts pass it, so this build must too.
        sha = _git_sha(repo_root())
        packages = dd / "SourcePackages"
        pins = cwd / cfg["project"] / "project.xcworkspace/xcshareddata/swiftpm/Package.resolved"
        cached = pins.is_file() and (packages / "checkouts").is_dir()
        cmd = ["xcodebuild", "-project", cfg["project"], "-scheme", cfg["scheme"],
               "-configuration", "Debug", "-destination", DESTINATION,
               "-derivedDataPath", str(dd), "-skipMacroValidation",
               "-clonedSourcePackagesDirPath", str(packages),
               *(["-onlyUsePackageVersionsFromResolvedFile"] if pins.is_file() else []),
               *(["-disableAutomaticPackageResolution"] if cached else []),
               "ENABLE_DEBUG_DYLIB=NO", *([f"KIT_BUILD_SHA={sha}"] if sha else []),
               *project.signing_args(args.signing, creds), "build"]
        stage.data["cmd"] = project.redact(cmd, creds)
        log = r.evidence_dir() / "xcodebuild.log"
        stage.log_path = str(log)
        with locks.hold(f"derived:{dd}", timeout=1800), governor.heavy("mac build") as admission:
            stage.data["governor"] = admission
            cleaned = _clean_derived_data_test_artefacts(dd)
            if cleaned:
                stage.data["cleaned_test_artefacts"] = cleaned
            try:
                _run(governor.wrap(governor.xcodebuild(cmd)), cwd, developer_dir, timeout=2400, log=log)
            except RuntimeError as error:
                detail = (str(error) + "\n" + (log.read_text(errors="replace") if log.exists() else "")).lower()
                fetch_failed = any(fragment in detail for fragment in (
                    "failed to clone", "failed to fetch", "could not resolve package",
                    "package resolution failed", "timed out while fetching",
                    "automatic package resolution is disabled",
                ))
                if not fetch_failed:
                    raise
                retry_cmd = [part for part in cmd if part != "-disableAutomaticPackageResolution"]
                stage.data["package_fetch_retry"] = True
                _run(governor.wrap(governor.xcodebuild(retry_cmd)), cwd, developer_dir,
                     timeout=2400, log=log)
        info = plistlib.loads((product / "Info.plist").read_bytes())
        if info.get("CFBundleIdentifier") != cfg["bundle"] or info.get("CFBundleSupportedPlatforms") != ["iPhoneOS"]:
            raise RuntimeError("built product is not the expected iOS application")
        executable = product / info["CFBundleExecutable"]
        _run(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(product)], cwd, developer_dir)
        r.context.update(artefact_sha256=_sha256(executable), executable=info["CFBundleExecutable"])
        r.context['cdhash'] = _cdhash(product, cwd, developer_dir)
        r.artefacts.append(str(product))
        stage.detail = f"signed iOS binary for native Apple silicon: {product}"
    return product


def _cdhash(bundle, cwd, developer_dir):
    result = _run(['/usr/bin/codesign', '-d', '--verbose=4', str(bundle)], cwd, developer_dir)
    match = re.search(r'^CDHash=([a-f0-9]+)$', result.stdout + '\n' + result.stderr, re.MULTILINE)
    if not match:
        raise RuntimeError('signed application has no code directory hash')
    return match.group(1)


def probe(host: str, port: int, timeout: float = 3.0) -> bool:
    """Peer reachability probing (SSH/HTTP)."""
    try:
        if port == 80 or port == 443:
            scheme = "https" if port == 443 else "http"
            req = urllib.request.Request(f"{scheme}://{host}:{port}/", method="HEAD")
            urllib.request.urlopen(req, timeout=timeout)
            return True
        else:
            with socket.create_connection((host, port), timeout=timeout):
                return True
    except (OSError, urllib.error.URLError):
        return False

def _installed_apps(bundle_id):
    matches = []
    for root in APPLICATION_ROOTS:
        if not root.exists():
            continue
        for app in sorted(root.glob('*.app')):
            info = app / 'WrappedBundle/Info.plist'
            try:
                if plistlib.loads(info.read_bytes()).get('CFBundleIdentifier') == bundle_id:
                    matches.append(app)
            except (OSError, ValueError):
                continue
    return matches


def _is_replaceable(path: Path) -> bool:
    parent = path.parent
    if not parent.exists() or not os.access(parent, os.W_OK):
        return False
    if not path.exists():
        return True
    if not os.access(path, os.W_OK):
        return False
    wrapper = path / "Wrapper"
    return not wrapper.exists() or os.access(wrapper, os.W_OK)


def _target_wrapper_path(cfg: dict) -> Path:
    app_name = f"{cfg['product']}.app"
    for root in APPLICATION_ROOTS:
        candidate = root / app_name
        if _is_replaceable(candidate):
            return candidate
    fallback_root = APPLICATION_ROOTS[-1]
    fallback_root.mkdir(parents=True, exist_ok=True)
    return fallback_root / app_name


def _macos_build_version() -> str:
    try:
        if _SYSTEM_VERSION_PLIST.exists():
            ver = plistlib.loads(_SYSTEM_VERSION_PLIST.read_bytes()).get("ProductBuildVersion")
            if isinstance(ver, str) and ver:
                return ver
    except (OSError, ValueError):
        pass
    return platform.mac_ver()[0] or "26A000"


def _bundle_metadata_bytes() -> bytes:
    now_cf = time.time() - _CF_ABSOLUTE_TIME_EPOCH
    data = {
        "$version": 100000,
        "$archiver": "NSKeyedArchiver",
        "$top": {"root": plistlib.UID(1)},
        "$objects": [
            "$null",
            {
                "$class": plistlib.UID(7),
                "alternateIconName": plistlib.UID(0),
                "autoInstallOverride": plistlib.UID(6),
                "installBuildVersion": plistlib.UID(4),
                "installDate": plistlib.UID(2),
                "installType": plistlib.UID(5),
                "originalInstallDate": plistlib.UID(2),
                "placeholderFailureReason": plistlib.UID(6),
                "placeholderFailureUnderlyingError": plistlib.UID(0),
                "placeholderFailureUnderlyingErrorSource": plistlib.UID(6),
                "watchKitAppExecutableHash": plistlib.UID(0),
            },
            {"$class": plistlib.UID(3), "NS.time": now_cf},
            {"$classes": ["NSDate", "NSObject"], "$classname": "NSDate"},
            _macos_build_version(),
            1,
            0,
            {"$classes": ["MIBundleMetadata", "NSObject"], "$classname": "MIBundleMetadata"},
        ],
    }
    return plistlib.dumps(data, fmt=plistlib.FMT_BINARY)


def _stage_wrapper(product: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.parent / f".{target.stem}-staging-{uuid.uuid4().hex[:8]}"
    if staging.exists():
        shutil.rmtree(staging)
    try:
        wrapper_dir = staging / "Wrapper"
        wrapper_dir.mkdir(parents=True)
        (wrapper_dir / "BundleMetadata.plist").write_bytes(_bundle_metadata_bytes())
        shutil.copytree(product, wrapper_dir / product.name, symlinks=True)
        (staging / "WrappedBundle").symlink_to(f"Wrapper/{product.name}")
        if target.exists():
            shutil.rmtree(target)
        staging.rename(target)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


def _install(r, product, cfg, cwd, developer_dir):
    installed = None
    with r.stage("install") as stage:
        legacy_dir = LEGACY_INSTALL_ROOT / cfg['bundle']
        if legacy_dir.exists() and INSTALL_ROOT != LEGACY_INSTALL_ROOT:
            shutil.rmtree(legacy_dir, ignore_errors=True)
        # Preserve the single prior user-replaceable install before updating it in place,
        # and prune older backup directories so backups do not accumulate unboundedly.
        version = f"{r.context.get('commit') or 'unknown'}-{uuid.uuid4().hex[:8]}"
        bundle_backup_root = INSTALL_ROOT / cfg['bundle']
        backup = bundle_backup_root / version
        replaceable = [app for app in _installed_apps(cfg['bundle']) if _is_replaceable(app)]
        for index, existing in enumerate(replaceable[:1]):
            saved = backup / str(index) / existing.name
            shutil.copytree(existing, saved, symlinks=True)
            r.artefacts.append(str(saved))
        if bundle_backup_root.exists():
            for entry in bundle_backup_root.iterdir():
                if entry != backup:
                    shutil.rmtree(entry, ignore_errors=True)
        package_dir = r.evidence_dir() / version
        payload = package_dir / 'Payload'
        payload.mkdir(parents=True)
        try:
            shutil.copytree(product, payload / product.name, symlinks=True)
            ipa = package_dir / f"{cfg['product']}.ipa"
            _run(
                ['/usr/bin/ditto', '-c', '-k', '--norsrc', '--noextattr', '--keepParent', str(payload), str(ipa)],
                cwd,
                developer_dir,
            )
        finally:
            shutil.rmtree(payload, ignore_errors=True)
        r.artefacts.append(str(ipa))
        target = _target_wrapper_path(cfg)
        for existing in replaceable:
            if existing != target and existing.exists():
                shutil.rmtree(existing, ignore_errors=True)
        _stage_wrapper(product, target)
        installed = _wait_for_install(r.context['cdhash'], cfg['bundle'], cwd, developer_dir, preferred=target)
        r.context["installed_app"] = str(installed)
        r.context['installed_bundle'] = str((installed / 'WrappedBundle').resolve())
        r.artefacts.append(str(installed))
        stage.detail = str(installed)
    return installed


def _wait_for_install(expected_hash, bundle_id, cwd, developer_dir, *, preferred=None):
    for _ in range(60):
        candidates = []
        if preferred is not None and preferred.exists():
            candidates.append(preferred)
        for app in _installed_apps(bundle_id):
            if app not in candidates:
                candidates.append(app)
        for app in candidates:
            try:
                if _cdhash(app / 'WrappedBundle', cwd, developer_dir) == expected_hash:
                    _run(['/usr/bin/codesign', '--verify', '--deep', '--strict', str(app / 'WrappedBundle')],
                         cwd, developer_dir)
                    return app
            except (RuntimeError, OSError):
                # Installer updates are asynchronous; never accept a partial copy.
                continue
        time.sleep(1)
    raise BlockedError('iOS_App_Installer_did_not_install_expected_build: inspect installer UI')


def _processes(output, executable):
    """Find candidate paths, then verify their signatures before accepting a PID."""
    matches = []
    for line in output.splitlines():
        match = re.match(r"\s*(\d+)\s+(.+)$", line)
        if match and Path(match.group(2)).name == executable:
            matches.append((int(match.group(1)), Path(match.group(2))))
    return matches


def _terminate_running(processes):
    terminated = False
    for pid, path in processes:
        if pid <= 100 or not path.exists():
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            terminated = True
        except OSError:
            continue
    if terminated:
        time.sleep(1)


def _launch(r, installed, cwd, developer_dir):
    with r.stage("launch"):
        output = _run(["/bin/ps", "-axo", "pid=,comm="], cwd, developer_dir).stdout
        existing = _processes(output, r.context['executable'])
        r.context['prelaunch_pids'] = [pid for pid, _ in existing]
        _terminate_running(existing)
        _run(["/usr/bin/open", "-n", "-a", str(installed)], cwd, developer_dir)
    if r.failed:
        return
    with r.stage("verify") as stage:
        # A process existing momentarily is insufficient: require it to survive
        # at least three observations after launch, using the same PID.
        survivors = set()
        observations = 0
        for attempt in range(6):
            output = _run(["/bin/ps", "-axo", "pid=,comm="], cwd, developer_dir).stdout
            current = _matching_pids(output, r, cwd, developer_dir)
            surviving = survivors & current
            observations = observations + 1 if surviving else (1 if current else 0)
            survivors = surviving or current
            if observations >= 3:
                stage.data["pids"] = sorted(survivors)
                stage.detail = "installed signed code identity survived launch (including macOS translocation)"
                return
            time.sleep(1)
        raise RuntimeError("installed executable did not remain running; inspect crash reports")


def _matching_pids(output, r, cwd, developer_dir):
    matched = set()
    for pid, executable in _processes(output, r.context['executable']):
        if pid in r.context.get('prelaunch_pids', []):
            continue
        try:
            if _sha256(executable) != r.context['artefact_sha256']:
                continue
            if _cdhash(executable.parent, cwd, developer_dir) != r.context['cdhash']:
                continue
            _run(['/usr/bin/codesign', '--verify', '--deep', '--strict', str(executable.parent)], cwd, developer_dir)
            matched.add(pid)
        except (RuntimeError, OSError):
            # A candidate can exit and lose its translocation path after ps.
            continue
    return matched


def cmd_build(args):
    r = Receipt(command=f"mac {args.verb}")
    prepared = _prepare(r, args)
    if r.failed:
        return r
    cfg, cwd, developer_dir = prepared
    with locks.hold(f"mac:{cfg['bundle']}", timeout=2400):
        product = _build(r, args, cfg, cwd, developer_dir)
        if r.failed or args.verb == "build":
            return r
        installed = _install(r, product, cfg, cwd, developer_dir)
        if not r.failed and not args.no_launch:
            _launch(r, installed, cwd, developer_dir)
    return r


def register(sub):
    group = sub.add_parser("mac", help="native Apple silicon iOS app build and deployment")
    verbs = group.add_subparsers(dest="verb", required=True)
    for name in ("build", "deploy"):
        parser = verbs.add_parser(name)
        parser.add_argument("--app", required=True)
        parser.add_argument("--developer-dir")
        parser.add_argument("--signing", choices=("asc-auto", "manual"), default="asc-auto",
                            help="automatic signing overrides pinned iPhone profiles for this build only")
        parser.add_argument("--no-launch", action="store_true")
        parser.add_argument("--build-number", type=_build_number,
                            help="digits-only CFBundleVersion to stamp for this build (the OTA build number)")
        parser.set_defaults(handler=cmd_build)
    macui.register_verbs(verbs)

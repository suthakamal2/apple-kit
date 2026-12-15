"""Evidence receipts: every verb reports per-stage status, context and artefacts."""

from __future__ import annotations

import json
import tempfile
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

EVIDENCE_ROOT = Path("~/Library/Logs/apple-kit").expanduser()


class BlockedError(Exception):
    """An environmental precondition is unmet (locked phone, no GUI session, missing Xcode, low disk)."""


@dataclass
class Stage:
    name: str
    status: str  # passed | failed | blocked | skipped
    detail: str = ""
    duration_s: float = 0.0
    log_path: str | None = None
    data: dict = field(default_factory=dict)


@dataclass
class Receipt:
    command: str
    stages: list[Stage] = field(default_factory=list)
    context: dict = field(default_factory=dict)
    artefacts: list[str] = field(default_factory=list)
    _evidence: Path | None = field(default=None, repr=False)

    @property
    def ok(self) -> bool:
        return bool(self.stages) and all(s.status in ("passed", "skipped") for s in self.stages) and any(
            s.status == "passed" for s in self.stages
        )

    @property
    def exit_code(self) -> int:
        if self.ok:
            return 0
        return 2 if any(s.status == "blocked" for s in self.stages) and not any(
            s.status == "failed" for s in self.stages
        ) else 1

    def add(self, name: str, status: str, detail: str = "", **data) -> Stage:
        st = Stage(name=name, status=status, detail=detail, data=data)
        self.stages.append(st)
        return st

    @contextmanager
    def stage(self, name: str, detail: str = ""):
        """Time a stage. Exceptions mark it failed (BlockedError → blocked) and are swallowed so the
        receipt always prints; later stages should check ``receipt.ok`` / ``failed`` before running."""
        st = Stage(name=name, status="passed", detail=detail)
        self.stages.append(st)
        t0 = time.monotonic()
        try:
            yield st
        except BlockedError as e:
            st.status, st.detail = "blocked", str(e)
        except Exception as e:  # noqa: BLE001 — receipts must capture every failure
            st.status, st.detail = "failed", f"{type(e).__name__}: {e}"
        finally:
            st.duration_s = round(time.monotonic() - t0, 3)

    @property
    def failed(self) -> bool:
        return any(s.status in ("failed", "blocked") for s in self.stages)

    def evidence_dir(self) -> Path:
        if self._evidence is None:
            slug = self.command.replace(" ", "-").replace("/", "_")
            path = EVIDENCE_ROOT / f"{datetime.now():%Y%m%d-%H%M%S}-{slug}"
            try:
                path.mkdir(mode=0o700, parents=True)
            except FileExistsError:
                # Parallel workers must never share screenshots, logs or receipt.json.
                path = Path(tempfile.mkdtemp(prefix=f"{path.name}-", dir=EVIDENCE_ROOT))
            self._evidence = path
        return self._evidence

    def to_dict(self) -> dict:
        d = {
            "command": self.command,
            "ok": self.ok,
            "exit_code": self.exit_code,
            "stages": [asdict(s) for s in self.stages],
            "context": self.context,
            "artefacts": self.artefacts,
        }
        if self._evidence is not None:
            d["evidence_dir"] = str(self._evidence)
        return d

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, default=str)

    def summary(self) -> str:
        mark = {"passed": "✓", "failed": "✗", "blocked": "⊘", "skipped": "·"}
        lines = [f"{'OK' if self.ok else 'FAIL'}  {self.command}"]
        for s in self.stages:
            lines.append(f"  {mark.get(s.status, '?')} {s.name:<14} {s.duration_s:>7.1f}s  {s.detail}")
        for a in self.artefacts:
            lines.append(f"  → {a}")
        return "\n".join(lines)

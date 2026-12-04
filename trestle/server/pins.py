"""Pin store — $TRESTLE_HOME/pins.json (R-ART-14)."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from trestle.common.fsutil import atomic_write_json


@dataclass
class PinStore:
    home: Path
    pins: set[str] = field(default_factory=set)

    @classmethod
    def open(cls, home: Path) -> PinStore:
        path = home / "pins.json"
        if not path.exists():
            return cls(home=home, pins=set())
        data = json.loads(path.read_text(encoding="utf-8"))
        raw = data.get("pins", [])
        return cls(home=home, pins=set(str(item) for item in raw))

    def save(self) -> None:
        atomic_write_json(self.home / "pins.json", {"pins": sorted(self.pins)})

    def pin(self, target: str) -> bool:
        """Pin a run id or an artifact id; False when no such run or artifact exists. The check
        runs under `pins.lock`, which GC holds while it detaches a run or artifact (purge design
        section 4), so a pin either lands before the detach and wins, or is refused."""
        with self.locked():
            if not self._exists(target):
                return False
            before = len(self.pins)
            self.pins.add(target)
            if len(self.pins) != before:
                self.save()
        return True

    def unpin(self, target: str) -> bool:
        with self.locked():
            if target in self.pins:
                self.pins.remove(target)
                self.save()
        return True

    def _exists(self, target: str) -> bool:
        from trestle.server.ledger import is_hidden
        from trestle.server.recovery import find_run_dir

        if not target or "/" in target or target.startswith("."):
            return False
        if find_run_dir(self.home, target) is not None:
            return True
        runs_root = self.home / "runs"
        if not runs_root.is_dir():
            return False
        for month_dir in runs_root.iterdir():
            if not month_dir.is_dir() or is_hidden(month_dir):
                continue
            for run_dir in month_dir.iterdir():
                if is_hidden(run_dir):
                    continue
                if (run_dir / "evidence" / "artifacts" / target).exists():
                    return True
        return False

    @contextlib.contextmanager
    def locked(self) -> Iterator[PinStore]:
        """v0.3.1: pins.json is changed only under `locks/pins.lock`, re-read inside it, so two
        servers' pins never overwrite each other."""
        from trestle.server.home import PINS_LOCK, file_lock, locks_dir

        with file_lock(locks_dir(self.home) / PINS_LOCK):
            self.pins = PinStore.open(self.home).pins
            yield self

    def is_pinned(self, target: str) -> bool:
        return target in self.pins

"""Opt-in capture of recognition failures: the frame (PNG) + a JSON sidecar with diagnostics, for later analysis.

Off by default; the flag is persisted in <data dir>/vision_debug.json so it survives restarts. Files go to
<data dir>/vision_debug/<YYYYmmdd-HHMMSS-fff>_<endpoint>_<kind>.{png,json} (UTC time). A ring buffer keeps the newest
MAX_PAIRS pairs within MAX_BYTES. Auto-tracking sends a frame about every second, so the same endpoint+kind is saved
at most once per MIN_INTERVAL_S (KIND_INTERVALS for noisy kinds), and a read whose problems equal the last saved ones
is skipped for PROBLEMS_DEDUP_S. Every failure is logged and swallowed: debug capture must never break recognition.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

FLAG_FILE = "vision_debug.json"
DIR_NAME = "vision_debug"
MAX_PAIRS = 200
MAX_BYTES = 300 * 1024 * 1024
MIN_INTERVAL_S = 2.0
KIND_INTERVALS: Mapping[str, float] = {"calibration_error": 60.0}  # a backstop: probe calibrations are not saved
PROBLEMS_DEDUP_S = 10.0
_UNSAFE = re.compile(r"[^A-Za-z0-9_]+")
_NAME = re.compile(r"^\d{8}-\d{6}-\d{3}_[A-Za-z0-9_-]+$")  # stems this recorder writes; nothing else is touched
_SUFFIXES = (".png", ".json")


def _safe(name: str) -> str:
    return _UNSAFE.sub("-", name).strip("-")[:40] or "x"


def _ours(p: Path) -> bool:
    return p.suffix in _SUFFIXES and _NAME.match(p.stem) is not None


class DebugRecorder:
    def __init__(
        self,
        data_dir: Path,
        max_pairs: int = MAX_PAIRS,
        min_interval_s: float = MIN_INTERVAL_S,
        clock: Callable[[], float] = time.monotonic,
        kind_intervals: Mapping[str, float] = KIND_INTERVALS,
        max_bytes: int = MAX_BYTES,
        problems_dedup_s: float = PROBLEMS_DEDUP_S,
    ) -> None:
        self.dir = data_dir / DIR_NAME
        self._flag_path = data_dir / FLAG_FILE
        self._max_pairs = max_pairs
        self._max_bytes = max_bytes
        self._min_interval_s = min_interval_s
        self._kind_intervals = dict(kind_intervals)
        self._problems_dedup_s = problems_dedup_s
        self._clock = clock
        self._lock = threading.Lock()
        self._last: dict[str, float] = {}
        self._last_problems: dict[str, tuple[Any, float]] = {}  # key -> (problems, time) of the last saved read
        self._last_name_time = datetime.min.replace(tzinfo=UTC)
        self.enabled = self._load_flag()

    def _load_flag(self) -> bool:
        try:
            raw = self._flag_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return False
        except OSError as e:
            log.warning("vision debug flag unreadable, capture off", extra={"error": str(e)})
            return False
        try:
            return json.loads(raw).get("enabled") is True
        except (ValueError, AttributeError) as e:
            log.warning("vision debug flag corrupt, capture off", extra={"error": str(e)})
            return False

    def set_enabled(self, enabled: bool) -> None:
        """Applies at once; a failure to persist is logged (the setting then only lasts until restart)."""
        with self._lock:
            self.enabled = enabled
            tmp = self._flag_path.with_suffix(".tmp")
            try:
                self._flag_path.parent.mkdir(parents=True, exist_ok=True)
                tmp.write_text(json.dumps({"enabled": enabled}), encoding="utf-8")
                os.replace(tmp, self._flag_path)
            except OSError as e:
                log.warning("vision debug flag not saved", extra={"error": str(e)})
        log.info("vision debug capture", extra={"enabled": enabled, "dir": str(self.dir)})

    def save(self, endpoint: str, png: bytes, info: dict[str, Any]) -> Path | None:
        """Write the frame + JSON sidecar. Returns the PNG path, or None (disabled, rate-limited, duplicate or failed)."""
        if not self.enabled:
            return None
        kind = str(info.get("kind") or "unknown")
        key = f"{endpoint}:{kind}"
        with self._lock:
            now = self._clock()
            last = self._last.get(key)
            if last is not None and now - last < self._kind_intervals.get(kind, self._min_interval_s):
                return None
            problems = info.get("problems")
            if kind == "problems":
                seen = self._last_problems.get(key)
                if seen is not None and seen[0] == problems and now - seen[1] < self._problems_dedup_s:
                    return None  # the same misread frame after frame: one capture is enough
                self._last_problems[key] = (problems, now)
            self._last[key] = now
            try:
                self.dir.mkdir(parents=True, exist_ok=True)
                # Names sort chronologically (the ring buffer relies on it): never reuse or go back a millisecond.
                t = max(datetime.now(UTC), self._last_name_time + timedelta(milliseconds=1))
                self._last_name_time = t.replace(microsecond=t.microsecond // 1000 * 1000)
                stem = f"{t:%Y%m%d-%H%M%S}-{t.microsecond // 1000:03d}_{_safe(endpoint)}_{_safe(kind)}"
                png_path = self.dir / f"{stem}.png"
                png_path.write_bytes(png)
                (self.dir / f"{stem}.json").write_text(
                    json.dumps(info, ensure_ascii=False, indent=1, default=str), encoding="utf-8"
                )
                self._prune()
            except Exception as e:  # never let capture break recognition
                log.warning("vision debug capture failed", extra={"error": str(e), "kind": kind, "endpoint": endpoint})
                return None
        log.info("vision debug frame saved", extra={"file": png_path.name, "kind": kind, "endpoint": endpoint})
        return png_path

    def _stems(self) -> list[str]:
        """Saved pairs, oldest first (the timestamp prefix sorts chronologically)."""
        return sorted({p.stem for p in self.dir.iterdir() if _ours(p)})

    def _prune(self) -> None:
        """Delete the oldest pairs beyond max_pairs or max_bytes (the newest pair always stays)."""
        stems = self._stems()
        sizes = []
        for stem in stems:
            size = 0
            for suffix in _SUFFIXES:
                try:
                    size += (self.dir / f"{stem}{suffix}").stat().st_size
                except FileNotFoundError:
                    pass
            sizes.append(size)
        count, total = len(stems), sum(sizes)
        for stem, size in zip(stems[:-1], sizes[:-1], strict=True):
            if count <= self._max_pairs and total <= self._max_bytes:
                break
            for suffix in _SUFFIXES:
                (self.dir / f"{stem}{suffix}").unlink(missing_ok=True)
            count, total = count - 1, total - size

    def status(self) -> dict[str, Any]:
        count = size = 0
        try:
            if self.dir.is_dir():
                for p in self.dir.iterdir():
                    if not _ours(p):
                        continue
                    try:
                        size += p.stat().st_size
                    except FileNotFoundError:
                        continue  # pruned or cleared meanwhile
                    count += p.suffix == ".png"
        except OSError as e:
            log.warning("vision debug dir unreadable", extra={"error": str(e)})
        return {"enabled": self.enabled, "dir": str(self.dir), "count": count, "bytes": size}

    def clear(self) -> None:
        """Delete every saved frame and sidecar (the directory and any other file in it stay)."""
        with self._lock:
            try:
                if not self.dir.is_dir():
                    return
                for p in self.dir.iterdir():
                    if _ours(p):
                        try:
                            p.unlink(missing_ok=True)
                        except OSError as e:
                            log.warning("vision debug file not deleted", extra={"file": p.name, "error": str(e)})
            except OSError as e:
                log.warning("vision debug dir unreadable", extra={"error": str(e)})
            self._last.clear()
            self._last_problems.clear()

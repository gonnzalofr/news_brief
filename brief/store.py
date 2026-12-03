"""Briefs on disk: DATA_DIR/briefs/<YYYY-MM-DD>.json, one a day, state.json for the last run,
pending.json between `fetch` and `ingest`, and a rebuildable SQLite index beside them."""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
from bisect import bisect_left
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Iterator

try:
    import fcntl
except ImportError:  # Windows: fall back to in-process threading locks
    fcntl = None  # type: ignore[assignment]

from .model import Brief

if TYPE_CHECKING:
    from .index import BriefIndex

log = logging.getLogger(__name__)

_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[Path, threading.Lock] = {}


def _thread_lock_for(path: Path) -> threading.Lock:
    key = path.resolve()
    with _LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


@contextmanager
def file_lock(lock_path: Path) -> Iterator[None]:
    """Advisory exclusive lock: threading.Lock everywhere, plus fcntl.flock on POSIX."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with _thread_lock_for(lock_path):
        if fcntl is None:
            yield
            return
        with open(lock_path, "a+b") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _write(path: Path, text: str) -> None:
    """Whole or not at all: a reader never sees half a file."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def load_brief_file(path: Path) -> Brief | None:
    """Read and parse one brief JSON file; log a warning and return None if missing or corrupt."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise TypeError(f"expected JSON object, got {type(raw).__name__}")
        return Brief.from_dict(raw)
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError, AttributeError) as exc:
        log.warning("Skipping corrupt brief %s: %s", path, exc)
        return None


class Store:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.briefs = self.root / "briefs"
        self.briefs.mkdir(parents=True, exist_ok=True)
        self._index: BriefIndex | None = None

    @property
    def index(self) -> BriefIndex:
        if self._index is None:
            from .index import BriefIndex

            self._index = BriefIndex(self.root)
        return self._index

    def save(self, brief: Brief) -> None:
        if not _DATE.match(brief.date):
            raise ValueError(f"invalid brief date: {brief.date!r}")
        path = self.briefs / f"{brief.date}.json"
        with file_lock(self.root / ".briefs.lock"):
            _write(path, json.dumps(brief.to_dict(), ensure_ascii=False, indent=1))
        try:
            self.index.upsert_brief(brief, path)
        except Exception as exc:
            log.warning("Failed to update search index for %s: %s", brief.date, exc)

    def dates(self) -> list[str]:
        """Every day with a brief file on disk, oldest first."""
        out: list[str] = []
        try:
            with os.scandir(self.briefs) as it:
                for entry in it:
                    name = entry.name
                    if name.endswith(".json") and len(name) == 15:
                        stem = name[:-5]
                        if _DATE.match(stem):
                            out.append(stem)
        except FileNotFoundError:
            return []
        out.sort()
        return out

    def load(self, day: str) -> Brief | None:
        if not _DATE.match(day):
            return None
        return load_brief_file(self.briefs / f"{day}.json")

    def latest(self) -> Brief | None:
        for d in reversed(self.dates()):
            brief = self.load(d)
            if brief is not None:
                return brief
        return None

    def latest_before(self, day: str) -> Brief | None:
        for d in reversed(self.dates()):
            if d < day:
                brief = self.load(d)
                if brief is not None:
                    return brief
        return None

    def neighbours(self, day: str, dates: list[str] | None = None) -> tuple[str | None, str | None]:
        """Previous and next brief dates around `day`. Pass `dates` when already known to avoid rescanning."""
        ds = self.dates() if dates is None else dates
        i = bisect_left(ds, day)
        prev_day = ds[i - 1] if i > 0 else None
        nxt_i = i + 1 if i < len(ds) and ds[i] == day else i
        next_day = ds[nxt_i] if nxt_i < len(ds) else None
        return prev_day, next_day

    def archive_entries(self) -> list[tuple[str, str, int]]:
        """(date, lead headline, story count) newest first, backed by the sidecar index."""
        try:
            return self.index.archive_entries()
        except Exception as exc:
            log.warning("Index unavailable for archive listing, scanning disk: %s", exc)
            out: list[tuple[str, str, int]] = []
            for d in reversed(self.dates()):
                brief = self.load(d)
                if brief is not None:
                    out.append((d, brief.stories[0].headline if brief.stories else "Nothing new", len(brief.stories)))
            return out

    def _read_state(self) -> dict:
        path = self.root / "state.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (FileNotFoundError, json.JSONDecodeError, OSError, UnicodeDecodeError):
            return {}

    def state(self) -> dict:
        with file_lock(self.root / ".state.lock"):
            return self._read_state()

    def set_state(self, **values: object) -> None:
        with file_lock(self.root / ".state.lock"):
            state = self._read_state() | values
            _write(self.root / "state.json", json.dumps(state, ensure_ascii=False, indent=1))

    @property
    def pending_path(self) -> Path:
        return self.root / "pending.json"

    def save_pending(self, pending: dict) -> None:
        with file_lock(self.root / ".pending.lock"):
            _write(self.pending_path, json.dumps(pending, ensure_ascii=False, indent=1))

    def load_pending(self) -> dict | None:
        with file_lock(self.root / ".pending.lock"):
            try:
                data = json.loads(self.pending_path.read_text(encoding="utf-8"))
                return data if isinstance(data, dict) else None
            except FileNotFoundError:
                return None
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                log.warning("Skipping corrupt %s: %s", self.pending_path, exc)
                return None

    def clear_pending(self) -> None:
        with file_lock(self.root / ".pending.lock"):
            self.pending_path.unlink(missing_ok=True)

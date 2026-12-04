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
from datetime import date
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

_DATE = re.compile(r"\A\d{4}-\d{2}-\d{2}\Z")


def valid_date(day: str) -> bool:
    """True iff `day` is a strict YYYY-MM-DD string naming a real calendar date."""
    if not isinstance(day, str) or not _DATE.match(day):
        return False
    try:
        date.fromisoformat(day)
    except ValueError:
        return False
    return True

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


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Durably write bytes to `path`: write to a sibling temp file, flush + fsync, then os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            Path(tmp).unlink(missing_ok=True)
        except OSError:
            pass
        raise


def atomic_write_text(path: Path, text: str) -> None:
    """Durably write UTF-8 text to `path`: write to a sibling temp file, flush + fsync, then os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            Path(tmp).unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _write(path: Path, text: str) -> None:
    """Whole or not at all: a reader never sees half a file."""
    atomic_write_text(path, text)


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
        if not valid_date(brief.date):
            raise ValueError(f"invalid brief date: {brief.date!r}")
        path = self.briefs / f"{brief.date}.json"
        with file_lock(self.root / ".briefs.lock"):
            atomic_write_text(path, json.dumps(brief.to_dict(), ensure_ascii=False, indent=1))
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
                        if valid_date(stem):
                            out.append(stem)
        except FileNotFoundError:
            return []
        out.sort()
        return out

    def load(self, day: str) -> Brief | None:
        if not valid_date(day):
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

    def _read_state(self, *, strict_io: bool = False, quarantine: bool = False) -> dict:
        path = self.root / "state.json"
        try:
            raw_text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except UnicodeDecodeError as exc:
            log.warning("Corrupt state file %s: %s", path, exc)
            if quarantine:
                self._quarantine(path)
            return {}
        except OSError as exc:
            if strict_io:
                raise
            log.warning("Could not read state file %s: %s", path, exc)
            return {}
        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            log.warning("Corrupt state file %s: %s", path, exc)
            if quarantine:
                self._quarantine(path)
            return {}
        if not isinstance(data, dict):
            log.warning("Corrupt state file %s: expected JSON object, got %s", path, type(data).__name__)
            if quarantine:
                self._quarantine(path)
            return {}
        return data

    def _quarantine(self, path: Path) -> None:
        backup = path.with_name(f"{path.name}.corrupt")
        try:
            os.replace(path, backup)
        except OSError as exc:
            log.warning("Could not quarantine corrupt %s: %s", path, exc)

    def state(self) -> dict:
        with file_lock(self.root / ".state.lock"):
            return self._read_state()

    def set_state(self, **values: object) -> None:
        with file_lock(self.root / ".state.lock"):
            state = self._read_state(strict_io=True, quarantine=True) | values
            atomic_write_text(self.root / "state.json", json.dumps(state, ensure_ascii=False, indent=1))

    @property
    def pending_path(self) -> Path:
        return self.root / "pending.json"

    def save_pending(self, pending: dict) -> None:
        with file_lock(self.root / ".pending.lock"):
            atomic_write_text(self.pending_path, json.dumps(pending, ensure_ascii=False, indent=1))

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

    def clear_pending(self, expected_fetch_id: str = "") -> None:
        with file_lock(self.root / ".pending.lock"):
            if expected_fetch_id:
                try:
                    data = json.loads(self.pending_path.read_text(encoding="utf-8"))
                except FileNotFoundError:
                    return
                except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                    log.warning("Not clearing %s: could not verify fetch_id (%s)", self.pending_path, exc)
                    return
                if _pending_fetch_id(data) != expected_fetch_id:
                    return
            self.pending_path.unlink(missing_ok=True)


def _pending_fetch_id(data: object) -> str:
    if not isinstance(data, dict):
        return ""
    for container_key in ("meta", "brief"):
        sub = data.get(container_key)
        if isinstance(sub, dict):
            fid = sub.get("fetch_id")
            if isinstance(fid, str) and fid:
                return fid
    top = data.get("fetch_id")
    return top if isinstance(top, str) else ""

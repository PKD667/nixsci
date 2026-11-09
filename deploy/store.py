"""The provider store: the one owner of ~/.config/nixsci/providers.json.

Every read and write of that file goes through here. The operations are `add`,
`delete`, `names`, `get` and `prune`. `names` and `get` return a provider only while it
is live, meaning its `expires` is at least MARGIN seconds away. An expired entry is
therefore not returned by any path, however old it is on disk. An entry without
`expires` never expires; that is what a machine-wide file written by Nix means by a
provider.

Writes take `providers.lock`, which is created exclusively, holds the writer's pid, and
is removed when the write ends. So the lock file exists only while a write is in
progress. A lock whose pid is no longer running is broken. The data file is replaced by
rename, so a reader sees the old file or the new one, never half of one, and reads
take no lock.

Boundary: the store is per user, on local disk. It does not see writers on other
machines. A lock whose pid was reused by an unrelated live process is not broken, and
the writer times out with StoreError; it does not corrupt anything. A file that is not
valid JSON is an error on every operation, and is never overwritten.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Mapping

#: Seconds before `expires` at which a provider already counts as expired.
MARGIN = 60.0
#: Seconds a writer waits for the lock before it gives up with StoreError.
LOCK_TIMEOUT = 10.0
#: A lock with no readable pid is broken after this many seconds.
STALE_AFTER = 5.0


class StoreError(Exception):
    """The store cannot be read or written as asked. Never silently ignored."""


class Missing(KeyError):
    """No provider of that name in this file."""


class Expired(StoreError):
    """The provider exists but its `expires` has passed (or is within MARGIN)."""


def default_path() -> Path:
    """`$NIXSCI_PROVIDERS` if set (tests use it), else the per-user file."""
    return Path(os.environ.get("NIXSCI_PROVIDERS") or "~/.config/nixsci/providers.json").expanduser()


def _lock_path(path: Path) -> Path:
    return path.parent / "providers.lock"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class _Lock:
    """Exclusive create of providers.lock; removed on exit, whatever happened inside."""

    def __init__(self, path: Path, timeout: float | None = None):
        self.path = _lock_path(path)
        self.timeout = LOCK_TIMEOUT if timeout is None else timeout

    def _stale(self) -> bool:
        """True if the lock was removed, or its holder is gone, and it was removed now."""
        try:
            text = self.path.read_text().strip()
        except FileNotFoundError:
            return True
        try:
            pid = int(text)
        except ValueError:
            # Created but not yet written, or garbage. Only old garbage is broken.
            try:
                if time.time() - self.path.stat().st_mtime < STALE_AFTER:
                    return False
            except FileNotFoundError:
                return True
        else:
            if _pid_alive(pid):
                return False
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
        return True

    def __enter__(self) -> "_Lock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                if self._stale():
                    continue
                if time.monotonic() >= deadline:
                    raise StoreError(
                        f"{self.path} is held by pid {self._holder()}; "
                        "another write is in progress, or the lock is stale and its pid was reused"
                    ) from None
                time.sleep(0.02)
                continue
            with os.fdopen(fd, "w") as f:
                f.write(f"{os.getpid()}\n")
            return self

    def _holder(self) -> str:
        try:
            return self.path.read_text().strip() or "unknown"
        except FileNotFoundError:
            return "none (it just finished)"

    def __exit__(self, *exc: object) -> None:
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


def _check(name: str, entry: Any) -> dict[str, Any]:
    if not isinstance(entry, dict):
        raise StoreError(f"provider {name!r} is not an object")
    exp = entry.get("expires")
    if exp is not None and (isinstance(exp, bool) or not isinstance(exp, (int, float))):
        raise StoreError(f"provider {name!r}: expires must be a number of epoch seconds, got {exp!r}")
    return entry


def _live(entry: Mapping[str, Any], now: float) -> bool:
    exp = entry.get("expires")
    return exp is None or now < float(exp) - MARGIN


def _load(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text()
    except FileNotFoundError:
        return {"providers": {}}
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise StoreError(f"{path} is not valid JSON ({e}); fix or remove it, nothing was written") from e
    if not isinstance(data, dict) or not isinstance(data.get("providers", {}), dict):
        raise StoreError(f"{path} has no `providers` object")
    data.setdefault("providers", {})
    return data


def _save(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def add(
    name: str,
    entry: Mapping[str, Any],
    *,
    expires: float,
    path: Path | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Store `entry` under `name`, live until `expires` (epoch seconds). Replaces an old entry."""
    path = path or default_path()
    now = time.time() if now is None else now
    if not name or not all(c.isalnum() or c in "-_." for c in name):
        raise ValueError(f"invalid provider name {name!r}")
    if "expires" in entry:
        raise ValueError("pass the expiry as `expires=`, not inside the entry")
    if expires is None:
        raise ValueError("a stored provider needs an expiry; a machine-wide one goes in /etc")
    if not _live({"expires": expires}, now):
        raise ValueError(f"expiry {expires} is less than {MARGIN:.0f}s away (now is {now:.0f})")
    record = {**entry, "expires": float(expires)}
    with _Lock(path):
        data = _load(path)
        data["providers"][name] = _check(name, record)
        _save(path, data)
    return record


def delete(name: str, *, path: Path | None = None) -> None:
    """Remove `name`. Missing is an error: a release that removed nothing should say so."""
    path = path or default_path()
    with _Lock(path):
        data = _load(path)
        if name not in data["providers"]:
            raise Missing(name)
        del data["providers"][name]
        _save(path, data)


def prune(*, path: Path | None = None, now: float | None = None) -> list[str]:
    """Remove every expired entry from the file; return their names."""
    path = path or default_path()
    now = time.time() if now is None else now
    with _Lock(path):
        data = _load(path)
        dead = [n for n, e in data["providers"].items() if not _live(_check(n, e), now)]
        if dead:
            for n in dead:
                del data["providers"][n]
            _save(path, data)
    return dead


def names(*, path: Path | None = None, now: float | None = None) -> list[str]:
    """Names of live providers, sorted."""
    path = path or default_path()
    now = time.time() if now is None else now
    providers = _load(path)["providers"]
    return sorted(n for n, e in providers.items() if _live(_check(n, e), now))


def get(name: str, *, path: Path | None = None, now: float | None = None) -> dict[str, Any]:
    """The entry for `name`. Raises Missing if absent, Expired if it is not live."""
    path = path or default_path()
    now = time.time() if now is None else now
    providers = _load(path)["providers"]
    if name not in providers:
        raise Missing(name)
    entry = _check(name, providers[name])
    if not _live(entry, now):
        raise Expired(f"provider {name!r} expired at {entry['expires']} (now {now:.0f})")
    return dict(entry)

"""Leases that outlive one process: acquire once, use from many commands, release when done.

nixsci deploy lease acquire cluster warm --hosts 4 --walltime 240
nixsci deploy --lease warm run . serve run1
nixsci deploy lease release warm
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Mapping

from . import providers, store

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_REQUIRED = ("provider", "targets", "hosts", "state")

#: Why a lease's provider cannot be used. Shown to the user, so each is true of both cases it covers.
GONE = "its provider is no longer in the store (deleted, or expired and pruned)"
EXPIRED = "its provider has expired"


class LeaseError(Exception):
    """A lease command cannot do what it was asked. The CLI prints the message and exits 1."""


class NoLease(LeaseError):
    """There is no record of that name."""


class CorruptLease(LeaseError):
    """The record is there, but it is not a lease record. It is kept, never guessed at."""


class Unavailable(LeaseError):
    """The lease's provider is gone from the store or has expired, so the hosts cannot be reached through it."""


def root() -> Path:
    return (
        Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
        / "nix-deploy"
        / "leases"
    )


def _path(name: str) -> Path:
    if name is None or name == "":
        raise LeaseError("give a lease name")
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise LeaseError(f"invalid lease name {name!r}")
    return root() / f"{name}.json"


def acquire(
    name: str,
    provider: str,
    resources: Mapping[str, Any] | None = None,
    opts: Mapping[str, Any] | None = None,
) -> providers.Lease:
    path = _path(name)
    if path.exists():
        raise FileExistsError(f"lease {name!r} already exists; release it first")
    lease = providers.acquire(provider, resources, opts)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "provider": provider,
            "targets": lease.targets,
            "hosts": lease.hosts,
            "state": lease.state,
            "expires": lease.expires,
        }
        path.write_text(json.dumps(record, indent=1) + "\n")
        path.chmod(0o600)
    except BaseException:
        lease.release()
        raise
    return lease


def _record(name: str) -> dict[str, Any]:
    path = _path(name)
    if not path.exists():
        raise NoLease(f"no lease named {name!r}")
    try:
        record = json.loads(path.read_text())
    except json.JSONDecodeError as e:
        raise CorruptLease(f"lease {name}: its record is not valid JSON ({e.msg}); fix or remove {path}") from e
    if not isinstance(record, dict) or any(key not in record for key in _REQUIRED):
        raise CorruptLease(f"lease {name}: its record is not a lease record; fix or remove {path}")
    return record


def _provider(record: Mapping[str, Any]) -> tuple[providers.Provider | None, str | None]:
    """The lease's provider, or None and why it is not there: gone from the store, or expired.

    Any other failure (a store that cannot be read, a present entry with an unknown `use`) is not caught here."""
    try:
        provider, _ = providers.get(record["provider"])
    except providers.Unknown:
        return None, GONE
    except store.Expired:
        return None, EXPIRED
    return provider, None


def load(name: str) -> providers.Lease:
    """A live lease, for a command that needs its provider. Raises `Unavailable` if the provider is not live."""
    record = _record(name)
    provider, why = _provider(record)
    if why is not None:
        raise Unavailable(
            f"lease {name}: {why}; the record is kept; `nixsci deploy lease release {name}` drops it"
        )
    return providers.Lease(
        record["targets"],
        record["hosts"],
        record["state"],
        lambda: provider.release(record["state"]),
        record.get("expires"),
    )


def show(name: str) -> tuple[list[dict[str, Any]], str | None]:
    """The lease's targets, and why its provider is gone or expired (None if it is live)."""
    record = _record(name)
    return record["targets"], _provider(record)[1]


def release(name: str) -> str | None:
    """Release the lease and drop its record. Returns why nothing was released remotely, or None.

    With its provider gone or expired there is nothing left to release on a host, so only the record goes.
    A failing remote release raises, and the record is kept.
    """
    record = _record(name)
    provider, why = _provider(record)
    if provider is not None:
        provider.release(record["state"])
    _path(name).unlink()
    return why


def names() -> list[str]:
    return sorted(p.stem for p in root().glob("*.json")) if root().is_dir() else []

"""Providers turn "I need N hosts" into backends, and give them back afterwards.

A provider never runs experiments; it only acquires and releases machines. What
a provider name means is decided per machine, so callers (nerve, nixsci.lab) only
ever say `provider = "cluster"`:

    # ~/.config/nixsci/providers.json, built by Nix (`builtins.toJSON`)
    { "providers": { "lab": {
        "use": "static",       # hosts you reserved yourself, reached over ssh
        "jump": "me@gateway", "user": "me" } } }
    # or, on a server with a shared-credential helper:
    #   "use": "site-helper"   any provider installed under `nixsci.deploy.providers`
"""

from __future__ import annotations

import json
import os
import platform
import time
from dataclasses import dataclass, field
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol

from . import store


@dataclass
class Lease:
    """What `acquire` returns. `targets` are `factory.backend` configs, one per host."""

    targets: list[dict[str, Any]]
    hosts: list[str] = field(default_factory=list)
    #: JSON-able facts the provider needs to release this lease from any process.
    state: dict[str, Any] = field(default_factory=dict)
    _release: Callable[[], None] = lambda: None
    #: Epoch seconds after which the hosts are not ours any more (None = unknown).
    expires: float | None = None

    def release(self) -> None:
        self._release()


@dataclass(frozen=True)
class Resources:
    """What every provider understands. Anything else is a provider option."""

    hosts: int = 1
    gpus: int = 0
    walltime: int | None = None  # minutes; None = no limit known
    system: str = "x86_64-linux"

    @classmethod
    def of(cls, raw: Mapping[str, Any]) -> "Resources":
        unknown = set(raw) - {f for f in cls.__dataclass_fields__} - {"provider", "opts"}
        if unknown:
            raise ValueError(
                f"unknown resources {sorted(unknown)}; provider-specific settings go in [resources.opts]"
            )
        return cls(**{k: v for k, v in raw.items() if k in cls.__dataclass_fields__})


def check_opts(
    name: str, opts: Mapping[str, Any], required: set[str], optional: set[str]
) -> dict[str, Any]:
    missing, unknown = required - set(opts), set(opts) - required - optional
    if missing or unknown:
        raise ValueError(
            f"provider {name!r} options: missing {sorted(missing)}, unknown {sorted(unknown)}"
        )
    return dict(opts)


class Unknown(KeyError):
    """A providers file was read, and none of them, nor a built-in or installed provider, has this name."""


class Provider(Protocol):
    def acquire(self, resources: Resources, opts: Mapping[str, Any]) -> Lease: ...
    def release(self, state: Mapping[str, Any]) -> None: ...


def system() -> str:
    return {"x86_64": "x86_64-linux", "aarch64": "aarch64-linux"}.get(
        platform.machine(), "x86_64-linux"
    )


class Local:
    """This machine with its own private Nix store; no privileges, no ssh."""

    def release(self, state):
        pass

    def acquire(self, resources, opts):
        check_opts("local", opts, set(), set())
        state = (
            Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
            / "nix-deploy"
            / "runs"
        )
        return Lease(
            [
                {
                    "backend": "native",
                    "system": system(),
                    "store": str(state / f"slot{i}-store"),
                    "run_root": str(state / f"slot{i}"),
                    "rootless": True,
                }
                for i in range(resources.hosts)
            ]
        )


class Static:
    """Hosts you already have. Reservations and boots are somebody else's job.

    Either name targets from a targets file:      targets = ["box1", "box2"], config = "path.json"
    or list ssh hosts sharing one template:       hosts = ["a", "b"] (or "a,b"), and optionally user,
        workdir, jump, ssh_command, scp_command, ssh_options, rsh, ready_timeout, bootstrap, stage, driver.
        `driver` ("nvidia") says the hosts have the GPU driver libraries an experiment with `resources.driver` needs.
        `stage` ("direct" or "fanout") is how a multi-host job copies its closure; see deploy/README.md.
        `workdir` (default /tmp/<user>-nix-deploy) is an absolute path on the hosts that holds the
        rootless store, the run directories and the shipped Nix; every listed host is used. The
        shipped Nix is the static, namespace-patched binary embedded in the Nix-built nixsci package;
        an explicit `bootstrap` (a path with `bootstrap_sha256`, or a flake reference) replaces it.
    """

    def release(self, state):
        pass

    def acquire(self, resources, opts):
        if "hosts" in opts:
            return self._hosts(resources, opts)
        o = check_opts("static", opts, {"targets"}, {"config"})
        config = Path(o.get("config", "~/.config/nixsci/targets.json")).expanduser()
        table = load_json(config)["targets"]
        names = list(o["targets"])
        if len(names) < resources.hosts:
            raise ValueError(
                f"asked for {resources.hosts} hosts, static provider lists {len(names)}"
            )
        names = names[: resources.hosts]
        missing = [n for n in names if n not in table]
        if missing:
            raise KeyError(f"targets not in {config}: {missing}")
        return Lease([dict(table[n]) for n in names], list(names))

    def _hosts(self, resources, opts):
        o = check_opts(
            "static",
            opts,
            {"hosts"},
            {
                "workdir",
                "bootstrap",
                "bootstrap_sha256",
                "user",
                "jump",
                "ssh_command",
                "scp_command",
                "ssh_options",
                "rsh",
                "ready_timeout",
                "stage",
                "driver",
            },
        )
        hosts = o["hosts"].split(",") if isinstance(o["hosts"], str) else list(o["hosts"])
        hosts = [h.strip() for h in hosts if h.strip()]
        if len(hosts) < resources.hosts:
            raise ValueError(f"asked for {resources.hosts} hosts, {len(hosts)} listed")
        # `hosts` is a generic resource: lease what was asked for, not everything that was listed.
        hosts = hosts[: resources.hosts]
        workdir = o.get("workdir") or (f"/tmp/{o['user']}-nix-deploy" if "user" in o else None)
        if not workdir:
            raise ValueError(
                "static hosts need `workdir` (or `user`, giving /tmp/<user>-nix-deploy)"
            )
        workdir = workdir.rstrip("/")
        if not workdir.startswith("/"):
            raise ValueError("workdir must be an absolute path on the hosts")
        base = {
            "backend": "ssh",
            "system": resources.system,
            "store": f"{workdir}/store",
            "run_root": f"{workdir}/runs",
            "rootless": True,
            "remote_bootstrap": f"{workdir}/bin/nix",
        }
        for key in (
            "bootstrap",
            "bootstrap_sha256",
            "jump",
            "ssh_command",
            "scp_command",
            "ssh_options",
            "rsh",
            "ready_timeout",
            "stage",
            "driver",
        ):
            if key in o:
                base[key] = o[key]
        user = f"{o['user']}@" if "user" in o else ""
        expires = time.time() + resources.walltime * 60 if resources.walltime else None
        return Lease([{**base, "host": f"{user}{h}"} for h in hosts], hosts, expires=expires)


def load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text())


_BUILTIN: dict[str, Callable[[], Provider]] = {"local": Local, "static": Static}


#: The machine-wide files, read after the per-user one (`store.default_path()`, which
#: NIXSCI_PROVIDERS replaces). Per-user settings win; machine-wide ones fill in the rest.
CONFIG_FILES = ("/etc/nixsci/providers.json",)


def get(name: str, config_path: str | Path | None = None) -> tuple[Provider, dict[str, Any]]:
    """Resolve a logical provider name on this machine -> (provider, its default options).

    An entry that is in the store but expired raises `store.Expired`; it does not fall
    through to the machine-wide file, which would hand out a different machine.

    Errors, for a name that is not a built-in or installed provider:
    - an entry names it, and that entry's `use` is not a provider: KeyError;
    - some providers file was read, and none has the name: `Unknown`;
    - no providers file was read at all: `store.StoreError`, so nothing reads as gone."""
    options: dict[str, Any] = {}
    hit = read = False  # hit: a file has the name; read: a file was read, with or without it
    candidates = [config_path] if config_path else [store.default_path(), *CONFIG_FILES]
    for candidate in candidates:
        path = Path(candidate).expanduser()
        if not path.exists():
            continue
        try:
            options = dict(store.get(name, path=path))
            hit = read = True
            break
        except store.Missing:
            read = True
            continue
    use = options.pop("use", name)
    if use in _BUILTIN:
        return _BUILTIN[use](), options
    for ep in entry_points(group="nixsci.deploy.providers"):
        if ep.name == use:
            return ep.load()(), options
    available = sorted({*_BUILTIN, *(e.name for e in entry_points(group="nixsci.deploy.providers"))})
    message = f"provider {use!r} (for {name!r}) not found; available: {available}"
    if hit:
        raise KeyError(message)
    if read:
        raise Unknown(message)
    raise store.StoreError(f"provider {name!r} is not built in, and no providers file exists: {[str(Path(c).expanduser()) for c in candidates]}")


def acquire(
    name: str,
    resources: Mapping[str, Any] | None = None,
    opts: Mapping[str, Any] | None = None,
    **kw: Any,
) -> Lease:
    """`resources` is generic; `opts` is for the provider alone (machine defaults fill gaps)."""
    provider, defaults = get(name, **kw)
    # `expires` is the store's, not the provider's: it caps the lease, it is not an option.
    store_expires = defaults.pop("expires", None)
    lease = provider.acquire(Resources.of(resources or {}), {**defaults, **(opts or {})})
    if store_expires is not None:
        lease.expires = store_expires if lease.expires is None else min(lease.expires, float(store_expires))
    return lease


__all__ = ["Lease", "Provider", "Resources", "acquire", "get", "Local", "Static"]

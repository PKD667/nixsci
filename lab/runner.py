"""Resolve once, fan jobs out over leased hosts, collect records.

The record side of nixsci.lab (`from nixsci import lab`, loading and querying runs) imports none of this.
"""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import hashlib

from nixsci.lab.run import seal

from . import store
from .publish import publish
from .spec import Spec


def _utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _deploy():
    from nixsci.deploy import factory, providers

    return factory, providers


def run(
    spec: Spec,
    closures: dict[str, Any],
    out_root: Path,
    *,
    project: Path | None = None,
    poll: float = 1.0,
    timeout: float = 24 * 3600,
    again: bool = False,
    log: Callable[[str], None] = print,
) -> list[dict[str, Any]]:
    """Run what is missing and return the manifests of the new runs.

    A run is identified by its inputs (store.input_id); inputs that already have
    `spec.replicates` finished runs are skipped, `again=True` adds one more replicate.
    """
    factory, providers = _deploy()
    lease = providers.acquire(spec.provider, spec.resources, spec.resources.get("opts", {}))
    try:
        configs = {f"t{i}": c for i, c in enumerate(lease.targets)}
        names = list(configs)
        missing = {c["system"] for c in configs.values() if "system" in c} - set(closures)
        if missing:
            raise SystemExit(f"no closure for {sorted(missing)}: list them in the experiment's `systems`")

        def assign(job):
            name = names[job.index % len(names)]
            return name, closures[configs[name]["system"]].path

        todo, satisfied = store.plan(spec, out_root, assign, again=again)
        if satisfied:
            log(f"{satisfied} input(s) already have {spec.replicates} finished run(s): skipped")
        if not todo:
            return []

        def one(item) -> dict[str, Any]:
            job, name, ident, replicate = item
            closure = closures[configs[name]["system"]]
            return _run_job(
                spec,
                job,
                name,
                ident,
                replicate,
                closure,
                configs,
                factory,
                out_root,
                project,
                poll,
                timeout,
                log,
                lease.expires,
            )

        with ThreadPoolExecutor(max_workers=len(names)) as pool:
            return list(pool.map(one, todo))
    finally:
        lease.release()


def _run_job(
    spec,
    job,
    name,
    ident,
    replicate,
    closure,
    configs,
    factory,
    out_root,
    project,
    poll,
    timeout,
    log,
    deadline=None,
):
    be = factory.backend(name, configs)
    job_run = start(spec, job, ident, replicate, closure, be, deadline=deadline)
    if deadline:
        timeout = min(timeout, max(0.0, deadline - time.time()))
    log(f"[{job_run['run']}] launched on {name}")
    give_up = time.monotonic() + timeout
    while be.alive(job_run["handle"]):
        if time.monotonic() > give_up:
            be.stop(job_run["handle"])
            break
        time.sleep(poll)
    return collect(spec, job_run, be, out_root, project=project, log=log)


# -- the steps of one job, for launchers that do more than wait (a server following a run live) ---------------


def run_id(spec: Spec, ident: str, replicate: int) -> str:
    return f"{spec.name}-{ident[:12]}-r{replicate}"


def job_env(spec: Spec, job, rid: str) -> dict[str, str]:
    """The record environment of one job (SPEC.md): where its records go is set by the wrapper."""
    env = {"NIX_LAB_RUN": rid, "NIX_LAB_PARAMS": json.dumps(job.params, sort_keys=True)}
    if job.seed is not None:
        env["NIX_LAB_SEED"] = str(job.seed)
    if spec.data:
        env["NIX_LAB_SCHEMA"] = json.dumps(spec.data, sort_keys=True)
    if spec.keys:
        env["NIX_LAB_KEYS"] = json.dumps(spec.keys, sort_keys=True)
    return env


def start(
    spec: Spec,
    job,
    ident: str,
    replicate: int,
    closure,
    backend,
    *,
    target: str = "",
    env: dict[str, str] | None = None,
    inputs: dict[str, Any] | None = None,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Stage and launch one job; returns what `records` and `collect` need (JSON-able, so a
    launcher can persist it and collect after a restart). `env` adds to the record environment,
    `inputs` are private files staged beside the job (a token, say), never on its command line."""
    rid = run_id(spec, ident, replicate)
    values = {**(env or {}), **job_env(spec, job, rid)}
    if deadline:
        values["NIX_DEPLOY_DEADLINE"] = str(int(deadline))
    started = _utc()
    backend.stage(closure)
    handle = backend.launch(closure, run_id=rid, env=values, inputs=inputs or {})
    return {
        "run": rid,
        "handle": handle,
        "started": started,
        "target": target,
        "seed": job.seed,
        "params": job.params,
        "input_id": ident,
        "replicate": replicate,
        "closure": closure.path,
        "source": closure.source,
    }


RECORDS = "lab/records.jsonl"


def records(backend, handle, offset: int = 0) -> tuple[list[dict[str, Any]], int]:
    """The job's records written since byte `offset`, complete lines only, and the new offset.
    Line `n` of records.jsonl is the same record forever (the file is append-only), so a
    reader that restarts from a saved offset neither misses nor repeats one."""
    chunk = backend.read_tail(handle, RECORDS, offset) or b""
    end = chunk.rfind(b"\n") + 1
    rows = []
    for line in chunk[:end].splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            rows.append({"name": "_corrupt", "kind": "value", "data": None, "tags": {}})   # keeps line numbers
    return rows, offset + end


def collect(
    spec: Spec,
    job_run: dict[str, Any],
    backend,
    out_root: Path,
    *,
    project: Path | None = None,
    remove: bool = True,
    extra: dict[str, Any] | None = None,
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Fetch a finished job's records, seal them into `<out_root>/<app>/<run>`, and add an ok run to
    the Nix store (and `project`'s lab.lock when given). `remove=False` keeps the job's workdir on
    the host (a training run's checkpoints live there); `extra` adds fields to the manifest."""
    rid, handle = job_run["run"], job_run["handle"]
    dest = out_root / spec.name / rid
    dest.mkdir(parents=True, exist_ok=True)
    if backend.exists(handle, "lab"):
        backend.fetch(handle, "lab", dest / "lab")
    status = json.loads(backend.read_file(handle, "lab/status.json") or "null")
    state = "incomplete" if status is None else ("ok" if status["exit_code"] == 0 else "failed")
    manifest = {
        "app": spec.name,
        "schema": spec.data,
        "keys": spec.keys,
        "run": rid,
        "state": state,
        "seed": job_run["seed"],
        "params": job_run["params"],
        "status": status,
        "target": job_run.get("target", ""),
        "started": job_run["started"],
        "ended": _utc(),
        "source": job_run.get("source"),
        "closure": job_run["closure"],
        "input_id": job_run["input_id"],
        "replicate": job_run["replicate"],
        "tolerance": spec.tolerance,
        **(extra or {}),
    }
    spec_bytes = spec.json_bytes()
    (dest / "spec.json").write_bytes(spec_bytes)
    manifest["spec_sha256"] = hashlib.sha256(spec_bytes).hexdigest()
    seal(dest, manifest, local=False)
    (dest / "manifest.json").write_text(
        json.dumps(manifest, sort_keys=True, indent=1, default=str) + "\n"
    )
    if state == "ok":
        if remove:
            backend.remove(handle)
        if project is not None:
            entry = publish(dest, project)
            manifest["store_path"] = entry["path"]
            log(f"[{rid}] in the store: {entry['path']}")
    log(f"[{rid}] {state} -> {dest}")
    return manifest


def snapshot(flake: str) -> tuple[dict[str, Any], str]:
    """Fix a flake once -> (its source identity, the store snapshot every later build reads), so a
    launcher that builds an experiment's spec and then its closure cannot mix two revisions."""
    from nixsci.deploy import nix as nixcli

    return nixcli.capture_source("nix", flake)


def build_spec(snap: str, name: str, system: str) -> Spec:
    """The spec of lab experiment `name` (`lab.<system>.experiments.<name>`) in a snapshot."""
    from nixsci.deploy import nix as nixcli

    from .spec import read

    return read(nixcli.build("nix", snap, f"lab.{system}.experiments.{name}.specFile", system))


def build_closure(snap: str, source: dict[str, Any], name: str, system: str):
    """The verified closure that lab experiment `name` runs on `system`."""
    from nixsci.deploy import nix as nixcli, resolver

    root = nixcli.build("nix", snap, f"lab.{system}.experiments.{name}.closures.{system}", system)
    return resolver.from_path(root, system, source)

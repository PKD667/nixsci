"""One execution contract for every compute provider.

nixsci deploy lease acquire <provider> <name> [--hosts N] [--walltime MIN] [--opt KEY=VALUE]...
nixsci deploy lease ls | show <name> | release <name>
nixsci deploy (--lease NAME | --config FILE --target T) run <flake> <deployment> <run_id> --handle FILE
nixsci deploy (--lease NAME | --config FILE --target T) status|stop|fetch ...
nixsci deploy (--lease NAME | --config FILE --target T) shell <flake> <experiment> [-- CMD ...]
"""

import argparse
import atexit
import contextlib
import io
import json
import sys
import time
import warnings
from pathlib import Path

from . import factory, group, leases, progress, store
from .handles import read, write
from .resolver import resolve


def _lease_command(args) -> int:
    if args.action == "acquire":
        resources = {"hosts": args.hosts, "walltime": args.walltime}
        opts = dict(item.split("=", 1) for item in args.opt)
        with progress.step(f"lease {args.name}: {args.provider} x{args.hosts}"):
            lease = leases.acquire(args.name, args.provider, resources, opts)
        print(
            json.dumps(
                {
                    "name": args.name,
                    "expires": lease.expires,
                    "hosts": lease.hosts or [c.get("host", "local") for c in lease.targets],
                }
            )
        )
    elif args.action == "ls":
        print("\n".join(leases.names()))
    elif args.action == "show":
        targets, why = leases.show(args.name)
        print(json.dumps(targets, indent=1))
        if why:
            print(
                f"lease {args.name}: {why}; the record is kept and these hosts may no longer be yours",
                file=sys.stderr,
            )
    else:
        why = leases.release(args.name)
        if why:
            print(
                f"lease {args.name}: record dropped; {why}; nothing was released on a host",
                file=sys.stderr,
            )
    return 0


def _providers_command(args) -> int:
    try:
        if args.action == "add":
            if not args.name:
                raise ValueError("providers add needs a NAME")
            if args.expires is not None:
                expires = args.expires
            elif args.minutes is not None:
                expires = time.time() + args.minutes * 60
            else:
                raise ValueError("providers add needs --expires or --minutes")
            entry = {"use": args.use, "hosts": args.hosts}
            if args.user:
                entry["user"] = args.user
            if args.jump:
                entry["jump"] = args.jump
            entry.update(item.split("=", 1) for item in args.opt)
            record = store.add(args.name, entry, expires=expires)
            print(json.dumps({"name": args.name, "expires": record["expires"]}))
        elif args.action == "list":
            print("\n".join(store.names()))
        elif args.action == "get":
            if not args.name:
                raise ValueError("providers get needs a NAME")
            print(json.dumps(store.get(args.name), indent=1))
        elif args.action == "del":
            if not args.name:
                raise ValueError("providers del needs a NAME")
            store.delete(args.name)
        else:
            for name in store.prune():
                print(f"removed expired provider {name!r}")
    except (store.StoreError, KeyError, ValueError) as e:
        print(f"nixsci providers: {e.args[0] if isinstance(e, KeyError) else e}", file=sys.stderr)
        return 1
    return 0


def main(argv=None):
    """Every lease condition that a command cannot act on comes out here: one line on stderr, exit 1."""
    try:
        return _main(argv)
    except (leases.LeaseError, store.StoreError) as e:
        print(e, file=sys.stderr)
        return 1


def _verbose_parent() -> argparse.ArgumentParser:
    # SUPPRESS: a -v given before the subcommand is not reset by the subcommand's own default.
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("-v", "--verbose", action="store_true", default=argparse.SUPPRESS,
                   help="show each phase as it runs (on stderr; stdout is unchanged)")
    return p


def _main(argv=None):
    parser = argparse.ArgumentParser(prog="nixsci deploy", parents=[_verbose_parent()])
    parser.add_argument("--config")
    parser.add_argument("--target")
    parser.add_argument("--lease")
    commands = parser.add_subparsers(dest="command", required=True)
    verbose = [_verbose_parent()]
    lease = commands.add_parser("lease", parents=verbose)
    lease.add_argument("action", choices=["acquire", "ls", "show", "release"])
    lease.add_argument("provider", nargs="?")
    lease.add_argument("name", nargs="?")
    lease.add_argument("--hosts", type=int, default=1)
    lease.add_argument("--walltime", type=int, default=None, help="minutes the hosts are ours")
    lease.add_argument("--opt", action="append", default=[], help="provider option KEY=VALUE")
    providers_cmd = commands.add_parser("providers", help="the provider store, ~/.config/nixsci/providers.json")
    providers_cmd.add_argument("action", choices=["add", "list", "get", "del", "prune"])
    providers_cmd.add_argument("name", nargs="?")
    providers_cmd.add_argument("--use", default="static", help="static, local, or an installed provider")
    providers_cmd.add_argument("--hosts", default="", help="comma-separated hosts (static)")
    providers_cmd.add_argument("--user", default="")
    providers_cmd.add_argument("--jump", default="")
    providers_cmd.add_argument("--opt", action="append", default=[], help="provider option KEY=VALUE")
    when = providers_cmd.add_mutually_exclusive_group()
    when.add_argument("--expires", type=float, default=None, help="absolute expiry, epoch seconds")
    when.add_argument("--minutes", type=float, default=None, help="expiry this many minutes from now")
    run = commands.add_parser("run", parents=verbose)
    run.add_argument("flake")
    run.add_argument("deployment")
    run.add_argument("run_id")
    run.add_argument("--program", default="run")
    run.add_argument("--arg", action="append", default=[])
    run.add_argument("--env", action="append", default=[])
    run.add_argument("--input", action="append", default=[])
    run.add_argument("--handle", required=True)
    shell = commands.add_parser("shell", help="an interactive shell in a run's environment", parents=verbose)
    shell.add_argument("flake")
    shell.add_argument("experiment")
    shell.add_argument("--program", default="run")
    shell.add_argument("--env", action="append", default=[])
    shell.add_argument("--input", action="append", default=[])
    shell.add_argument("--run-id", default=None)
    shell.add_argument("--show", action="store_true", help="print the environment, start nothing")
    shell.add_argument("--keep", action="store_true", help="leave the workdir behind")
    for name in ("status", "stop"):
        commands.add_parser(name, parents=verbose).add_argument("handle")
    fetch = commands.add_parser("fetch", parents=verbose)
    fetch.add_argument("handle")
    fetch.add_argument("path")
    fetch.add_argument("destination")
    raw = list(argv) if argv is not None else sys.argv[1:]
    cut = raw.index("--") if "--" in raw else len(raw)
    args = None
    if "shell" in raw[:cut]:  # `shell ... -- CMD ...`: what follows `--` is the command, not ours
        with contextlib.redirect_stderr(io.StringIO()):  # a real usage error shows on the re-parse
            try:
                args = parser.parse_args(raw[:cut])
            except SystemExit:
                pass
    if args is None or args.command != "shell":
        args, cut = parser.parse_args(raw), len(raw)
    args.cmd = raw[cut + 1 :]
    if getattr(args, "verbose", False):
        progress.enable()
        atexit.register(progress.disable)

    if args.command == "lease":
        if args.action == "acquire" and not (args.provider and args.name):
            parser.error("lease acquire needs <provider> <name>")
        if args.action in ("show", "release"):
            args.name = args.name or args.provider
        return _lease_command(args)

    if args.command == "providers":
        return _providers_command(args)

    if args.lease:
        held = leases.load(args.lease)
        configs = {f"t{i}": c for i, c in enumerate(held.targets)}
        hosts = held.hosts or list(configs)
        expires = held.expires
    elif args.config and args.target:
        configs = {args.target: factory.load_targets(args.config)[args.target]}
        hosts = [args.target]
        expires = None
    else:
        parser.error("give --lease NAME, or --config FILE with --target T")
    names = list(configs)
    backends = [factory.backend(n, configs) for n in names]
    transport = backends[0]
    if args.command == "shell":
        from .shell import main as shell_main

        return shell_main(args, names, configs, backends, expires)
    if args.command == "run":
        with progress.step(f"resolve {args.flake}#{args.deployment}"):
            closure = resolve(args.flake, args.deployment, configs[names[0]]["system"])
        walltime = closure.metadata.get("walltime")
        if expires and walltime is not None and walltime * 60 > expires - time.time():
            raise SystemExit("deployment walltime exceeds the lease's remaining time")
        if expires and walltime is None:
            warnings.warn("persistent deployment on a bounded lease: the lease may end first", RuntimeWarning)
        env = dict(item.split("=", 1) for item in args.env)
        if expires:
            if time.time() >= expires:
                raise SystemExit(f"lease {args.lease!r} has expired; acquire the hosts again")
            env["NIX_DEPLOY_DEADLINE"] = str(int(expires))
        kwargs = dict(
            run_id=args.run_id,
            argv=tuple(args.arg),
            program=args.program,
            env=env,
            inputs=dict(item.split("=", 1) for item in args.input),
        )
        if len(backends) > 1:
            handle = group.launch(backends, hosts, closure, **kwargs)
        else:
            with progress.step(f"stage {hosts[0]}"):
                transport.stage(closure)
            with progress.step(f"launch {args.run_id or 'run'} on {hosts[0]}"):
                handle = transport.launch(closure, **kwargs)
        write(args.handle, {"target": names[0], **handle})
        print(json.dumps(handle, sort_keys=True))
        return 0
    handle = read(args.handle)
    if handle["target"] != names[0]:
        raise ValueError("handle belongs to a different deployment target")
    if args.command == "status":
        result = {"id": handle["id"], "alive": transport.alive(handle)}
        attempts = transport.read_file(handle, "attempts.jsonl")
        if attempts:
            result["attempts"] = [json.loads(line) for line in attempts.splitlines() if line]
        print(json.dumps(result))
    elif args.command == "stop":
        transport.stop(handle)
    else:
        transport.fetch(handle, args.path, Path(args.destination))
    return 0

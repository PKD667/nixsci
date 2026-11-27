# deploy

Run an immutable Nix deployment on any machine, with one contract everywhere.

You give it a flake reference and a deployment name. It builds
`deployments.<system>.<name>`, verifies the whole closure by NAR hash, copies it
to a target, runs it there, and gives you a handle to watch it, read its files,
tunnel to its ports and stop it. Where the machines come from (your laptop, ssh
hosts you already have, a site-specific broker) is a separate, pluggable question:
a *provider*. nixsci.deploy contains **no scheduler code**: reserving machines
(a batch scheduler, a cloud API...) is somebody else's job, done by hand, by a project's
own script, or by a provider plugin. nixsci.deploy starts at "here are hosts I can ssh to".

It is meant to be the only way experiments are deployed. If a project has its
own artifact builder, ssh launcher or reservation script, the goal is to delete
it, not to keep it beside this.

Python 3.11+, standard library only. Needs `nix` on the machine that runs the
controller and, for non-Nix hosts, an ssh client.

## Concepts

| term | meaning |
|---|---|
| **deployment** | an executable store directory built from the flake, containing `deployment.json` |
| **experiment** | lab-only work and its recorded measurements; it is not the deploy contract |
| **closure** | the deployment plus everything it needs, identified by path to NAR hash |
| **backend** | something that can stage and run a closure: `native` (this machine), `ssh` (a remote host) |
| **provider** | gives you hosts and takes them back: `local`, `static`, or a plugin |
| **lease** | the hosts a provider gave you, plus what is needed to release them |
| **handle** | JSON describing one running job (id, workdir, pid, closure, inputs) |

The resolving machine (the *controller*) does the `nix build`. Targets never
evaluate or build anything: they only receive the verified closure. Heavy builds
therefore belong on a machine meant for it, not on a laptop. SSH staging queries
registered target NAR identities, exports only missing paths in Nix's native
export format, and imports them against references already on the target. A
partial file binary cache is not valid for this job: it requires its references
in the cache too. OpenSSH compresses the transfer. Temporary archives are private
and target staging lives under the declared disk-backed `run_root`, not `/tmp`.
The complete target closure is still byte-verified and its entire NAR identity
map compared after every transfer, including cache hits.

## The deployment contract (format 2.0)

A flake exposes `deployments.<system>.<name>`, a derivation with
`deployment.json` and `bin/run`. Resolution prefers this output; when absent it
tries `experiments.<system>.<name>` and warns, and a closure without
`deployment.json` is read from legacy `experiment.json`. Unversioned legacy
manifests remain readable; unknown format versions are rejected.

```json
{
  "format": "2.0", "name": "worker",
  "program": "/nix/store/...-thing/bin/worker", "args": [],
  "runtime": [], "env": {}, "resources": {}, "commands": {},
  "walltime": null,
  "restart": {"policy": "no", "max": null, "delay": 5},
  "metadata": {}
}
```

`walltime` is finite, positive minutes or `null` (persistent); it caps the
whole restart loop. Restart policy is `no`, `on-failure`, or `always`; `max`
counts additional attempts (`null` is unlimited), and `delay` is finite,
nonnegative seconds (default 5). `program` names the closure's `bin/run`
policy wrapper; the original program and fixed arguments are retained as
metadata, while manifest `args` is empty so the backend cannot pass them twice. `program` and commands must be files inside the closure.

`hardware` is an optional pin: any subset of `cpu`, `arch`, and `cores` may be
requested. The target checks exact `/proc/cpuinfo` model name, `uname -m`, and
`nproc` output before starting the program; a mismatch prints an error and exits
78. Unknown keys and wrong types are rejected while evaluating the Nix
constructor. It is empty by default and does not affect recorded lab statistics.
The target wrapper records one JSON line per attempt in
`$NIX_DEPLOY_WORKDIR/attempts.jsonl`; TERM stops the child and prevents another
attempt. Restart is only while the target process lives: there is no reboot
persistence promise. Deployment policy is not a recorded measurement.
`nixsci.lib.mkDeployment { inherit pkgs; }` constructs this format.

A flake is only accepted when it is a clean, committed git checkout (or a
remote ref). A dirty tree is refused rather than copied.

## What a job sees

Only the environment you declare, plus `PATH` set to the host's standard tool
directories (the closure should bring everything else). nixsci.deploy adds:

| variable | meaning |
|---|---|
| `NIX_DEPLOY_WORKDIR` | the job's private working directory |
| `NIX_DEPLOY_INPUT_<name>` | path of each private input you passed |
| `NIX_DEPLOY_HOSTFILE` | multi-host only: file listing hosts, one per line, first is this host |
| `NIX_DEPLOY_RSH` | multi-host only: command that opens a shell on another host (default `ssh`) |
| `NIX_DEPLOY_ENTER` | prefix that runs a command inside the same store view on whichever host it runs on |
| `NIX_DEPLOY_DEADLINE` | epoch seconds when the lease ends, when it has a walltime: checkpoint and exit before |

stdout and stderr go to `process.log` in the workdir. The program stays
foreground in its own process group; `stop` sends SIGTERM to that group.

## Debugging an environment: `shell`

`nixsci deploy shell` opens an interactive shell in exactly the environment a bare
`run` of the same experiment would give its program: same closure checks, same
declared env, inputs, `NIX_DEPLOY_*`, `PATH`, `HOME`, same `nix shell --offline` store
view, under `env -i`. It is built by the method `run` uses (`Backend.job_env`), so the
two cannot drift. The program is **not** started; it is available as `$NIX_DEPLOY_PROGRAM`
(the one variable a job does not get).

```sh
nixsci deploy [--lease L | --config F --target T] shell FLAKE EXPERIMENT \
    [--program NAME] [--env K=V]... [--input N=P]... [--run-id ID] [--show] [--keep] [-- CMD ...]
```

| flag | meaning |
|---|---|
| `--program NAME` | which program `$NIX_DEPLOY_PROGRAM` names (`run` or a `commands` entry) |
| `--env`, `--input` | as for `run` |
| `--run-id ID` | workdir name under `run_root` (default `shell-<time>-<pid>`); refused if it exists |
| `--show` | print the environment (`NAME=VALUE`, sorted, secrets included) and the resolved program and argv as JSON; start nothing |
| `--keep` | do not remove the workdir on exit |
| `-- CMD ...` | run this instead of `bash --noprofile --norc -i` (found on the closure's `PATH`, then the host's) |

A line on stderr names the target, closure and workdir. The exit status is the shell's;
the workdir is removed unless `--keep`. The ssh backend runs it with `ssh -t` (a real
pty; resizes and the exit status are ssh's), with the target's own ssh options. A flake
that `run` would refuse as dirty is refused. A lease or target with several hosts is
refused: a multi-host `run` also sets `NIX_DEPLOY_HOSTFILE`. On ssh, `HOME` is the remote
user's and is not in `--show`'s `env` (listed under `env_from_target`). A backend whose hosts are
reached some other way (allocations, gateways, no direct login) may define
`shell(self, closure, *, run_id, program, env, inputs, cmd, show, keep) -> int`, returning the
exit status; `nixsci deploy shell` calls it instead of the built-in path (after the same
one-line header). The base `Backend` does not define it.

```sh
$ nixsci deploy --config targets.json --target box shell . my-experiment --env SEED=3
nixsci deploy shell: target=box closure=/nix/store/...-my-experiment workdir=/tmp/me-runs/shell-1760-4242
bash-5.2$ echo $NIX_DEPLOY_WORKDIR; "$NIX_DEPLOY_PROGRAM" --dry-run; exit
```

What it does not prove: `deploy/tests/test_shell.py` uses a fake `nix` and a fake `ssh`
(which runs the remote command with `sh -c` here), so it shows the command lines and
environment are right and the exit status travels, not that a real sshd allocates the pty
or that real `nix shell` puts the closure on `PATH`. It reproduces the environment `launch` builds, not the process around it
(process group, log redirection, the walltime).

## Machine configuration

What a provider *name* means is configured per machine, in
`~/.config/nixsci/providers.json`, a file Nix builds with `builtins.toJSON`. Callers say `provider = "lab"` and never
care how:

```nix
pkgs.writeText "providers.json" (builtins.toJSON { providers.lab = {
  use = "static";                  # hosts you reserved yourself, reached over ssh
  user = "me";
  jump = "me@gateway";             # ProxyJump chain, optional
  # workdir defaults to /tmp/<user>-nix-deploy: private store, runs and shipped nix live there
  # the patched static Nix helper is embedded in the Nix-built nixsci package
  ssh_options = [ "-o" "StrictHostKeyChecking=accept-new" ];
  ready_timeout = 180;             # hosts that just booted may refuse ssh for a while
  # ssh_command = [ "sitessh" ];  # a site's own ssh wrapper; scp_command, rsh likewise
}; })
```

The hosts themselves come with each lease (`--opt hosts=a,b` or `hosts = [...]` in
the spec's `[resources.opts]`), so one entry serves every reservation. On a server
with a shared-credential broker, the same name can instead say
`use = "<installed plugin>"`. Code above the provider layer does not change.

A machine-wide file, `/etc/nixsci/providers.json`, has the same format and
fills in names the user's own file does not set; the user's file wins.

**Leased providers go through the store.** A reservation you make yourself is an entry with an
absolute expiry, written by `nixsci deploy providers`, never by hand:

```sh
nixsci deploy providers add cluster --use static --hosts a,b --user me --jump me@gateway --minutes 240
nixsci deploy providers list          # live names only; an expired one is not listed
nixsci deploy providers get cluster   # raises if expired
nixsci deploy providers del cluster   # release the entry
nixsci deploy providers prune         # drop every expired entry
```

`list` and `get` never return an entry whose `expires` is within 60 s; `acquire` refuses it, and a lease
takes the earlier of its walltime and the entry's expiry. The store is `deploy/store.py`, the only code that
writes the file. Writes hold `providers.lock` (next to `providers.json`), which exists only while a write is
running and is broken if its pid is gone. Boundary: the store sees only writers on this machine. An entry
with no `expires` never expires, which is what a Nix-built file gives you.

**The shipped Nix belongs to nixsci.** Hosts that have no Nix get the static Nix 2.34.8
binary embedded in the Nix-built `nixsci` package. It is the Nix project's own static build (the `nix` input,
fixed by `flake.lock`, independent of your nixpkgs), plus the namespace-root patch in
`deploy/nix-namespace-root.patch`. cache.nixos.org holds everything but the patched `nix-cli`, so a clean store
fetches about 200 MiB and compiles one derivation; the first build on a new machine takes minutes, not an hour.
The controller hashes that binary before shipping it. A target that names its own `bootstrap` (a path with
`bootstrap_sha256`, or a flake reference built on the controller) ships that Nix instead; the hash must match.
Without the embedded binary (a source checkout, not the Nix package) a rootless target without `bootstrap` is
refused with a message saying so: nothing is built silently.

**The ssh layer is configuration, not code.** Per target (or per provider default):
`ssh_command` and `scp_command` (default `ssh` and `scp -q`; a word list, or one string split like a shell would, e.g. `"env OAR_JOB_ID=7 oarsh"`), `ssh_options` (extra
`-o ...`), `jump` (ProxyJump chain), `rsh` (what jobs use to reach their peers,
becomes `NIX_DEPLOY_RSH`) and `ready_timeout`. That is how a cluster (a gateway
plus a login wrapper or plain ssh), a cloud VM or a laptop on the LAN are all
different values.

**Staging a multi-host job.** `stage = "direct"` (default) copies the closure from the controller to every host. `stage = "fanout"`, set on the first target of a job, copies it to that host only; the other hosts copy the missing paths from the first host through `rsh` (`nix-store --export | rsh peer 'nix-store --import'`), and each host verifies its own NAR hashes. The first host's link to its peers must work: the controller's `jump` and `ssh_options` do not apply to that hop. See `SSH.receive` in `deploy/ssh.py`. Set it with `resources.opts.stage` on `static` hosts, or as `stage` in a targets file entry.

**Walltime.** `walltime` (minutes) is a generic resource. When given, the lease
records when it ends: `nixsci deploy run` refuses an expired lease, jobs get
`NIX_DEPLOY_DEADLINE`, and the lab executor stops waiting for jobs at the deadline.

Generic resources are the same for every provider: `hosts`, `gpus`, `walltime`
(minutes), `system`. **Everything provider-specific goes in `opts`**, and each
provider rejects options it does not know. Putting `site` among the generic
resources is an error.

## Command line

```sh
nixsci deploy lease acquire lab warm --walltime 240 --opt hosts=n1,n2,n3,n4   # hosts you reserved
nixsci deploy lease ls
nixsci deploy lease show warm
nixsci deploy --lease warm run . my-deployment run1 --handle run1.json --arg 8 --env SEED=3
nixsci deploy --lease warm status run1.json
nixsci deploy --lease warm fetch run1.json out/ ./results
nixsci deploy --lease warm stop run1.json
nixsci deploy lease release warm
```

A lease outlives the process that acquired it (state is under
`~/.local/state/nix-deploy/leases/`), so a warm allocation can be used by many
later commands. `--config FILE --target NAME` addresses one static target from
a JSON file instead of a lease.

If a lease's provider is unknown to the store or has expired: `lease release` drops the record and writes one line to stderr, exit 0, since nothing is released on a host; `lease show` prints the hosts and writes one line to stderr, exit 0, and keeps the record; `run`, `status`, `stop`, `fetch` and `shell` write one line to stderr, exit 1, and keep the record. A missing or invalid lease name (empty, or not starting with a letter or digit, or with characters other than letters, digits, `_`, `.` and `-`), a lease with no record, a corrupt record, or a store that cannot be read gives one line on stderr and exit 1 in every lease command, and nothing is changed.

The file is `builtins.toJSON` of a value like this one:

```nix
{ targets.box = {
  backend = "ssh";
  host = "user@host";
  system = "x86_64-linux";
  store = "/tmp/user/store";         # private store root on the host
  run_root = "/tmp/user/runs";
  rootless = true;                    # required; false is rejected
  remote_bootstrap = "/tmp/user/bin/nix";
  ssh_options = [ "-o" "ProxyJump=user@jump" ];
}; }
```

`backend = "native"` also uses a private store. The `local` provider places it
beside the run directories under the user's state directory; `/nix/store` is never
a compute-target store.

## Python API

```python
from nixsci.deploy import providers, factory, resolver, group, leases

lease = providers.acquire("lab", {"walltime": 240}, {"hosts": "n1,n2"})   # or leases.load("warm")
configs = {f"t{i}": c for i, c in enumerate(lease.targets)}
backends = [factory.backend(name, configs) for name in configs]

closure = resolver.resolve(FLAKE, "my-deployment", lease.targets[0]["system"])
handle = group.launch(backends, lease.hosts, closure, run_id="s1", argv=("a", "b"))
#   one host? backends[0].stage(closure); backends[0].launch(closure, run_id=..., ...)

b = backends[0]
b.alive(handle)                         # bool
b.read_file(handle, "process.log")      # text or None
b.read_tail(handle, "lab/records.jsonl", offset)   # bytes of a job file from offset (follow a log)
b.exists(handle, "relative/path"); b.fetch(handle, "relative/path", dest)
b.put(handle, "name", path_or_bytes)    # hash-verified file into the running job's workdir
port, close = b.tunnel(handle, REMOTE_PORT, host=NODE)   # local TCP forward; host defaults to the backend host
b.stop(handle); b.remove(handle)
lease.release()
```

`group.launch` stages the closure on every host and starts the program once, on
the first, with the hostfile in its environment. A program that starts MPI (or
any multi-host service) uses `NIX_DEPLOY_RSH` for the transport and
`NIX_DEPLOY_ENTER` as the launch-agent prefix so remote ranks run inside the same
store view.

## Writing a provider or backend

Both are plain classes found through Python entry points, so site-specific code
lives in its own package and nixsci.deploy never names it:

```toml
[project.entry-points."nixsci.deploy.providers"]
my-site = "my_site.provider:Provider"
[project.entry-points."nixsci.deploy.backends"]
my-backend = "my_site.backend:Backend"
```

A provider has `acquire(resources, opts) -> Lease` and `release(state)`; the
`Lease` carries `targets` (backend configs, one per host), `hosts` (names
reachable from inside the allocation) and a JSON-able `state` that `release`
needs, so a lease can be released from another process. A backend takes its
config dict and implements the methods above. See `nixsci.deploy/providers.py`
(`Local`, `Static`) and `nixsci.deploy/ssh.py`.

## Testing

```sh
PYTHONPATH=. python3 tests/e2e.py local 1       # resolve, stage, run, read the log
PYTHONPATH=. python3 tests/e2e.py lab --opt hosts=n1,n2   # same on hosts you reserved yourself
```

The flake's `experiments.<system>.hello` prints where it ran, which hosts it
saw, and its `NIX_DEPLOY_ENTER`. The tree must be committed first.

## Status

Verified end to end:

- `local` provider and `native` backend, on a laptop and on a server.
- The refactored design (no scheduler code, flake-reference bootstrap `nixpkgs#nixStatic`, since replaced by the embedded binary; `static`
  provider with a gateway `jump`) end to end on 2 hand-reserved nodes of a remote cluster: group
  launch, node-to-node ssh through `NIX_DEPLOY_RSH`, command in the peer's store view through
  `NIX_DEPLOY_ENTER`, job released afterwards.
- The `ssh` backend on a remote cluster (1 and 2 nodes, reserved by hand, reached
  through a gateway): ship a static Nix, ship and verify the closure by NAR hash
  under a rootless store, run it inside that store view, read its log, fetch results.
- Multi-host: `group.launch` stages the closure on both nodes and starts the program on
  the first; from there the program reached the second node with `$NIX_DEPLOY_RSH` and ran
  a command inside that node's store view with `$NIX_DEPLOY_ENTER`. The hostfile reached
  the job through the ssh backend's `put` path.
- Persistent leases through the CLI, option validation, walltime expiry, `put`.

Not verified on real machines: `tunnel(handle, port, host=NODE)` to a second host (it is
a plain `ssh -L`), and the ssh-layer settings `ssh_command`/`scp_command`/`jump` against a
real site wrapper (unit-tested for command assembly).

Learned on real nodes: a scheduler may report a job `Running` before every node accepts
the user's key, hence `ready_timeout`; and inside a rootless store the program runs in a
user namespace where root-owned `/etc` files look owned by `nobody`, so ssh refuses the
system config, which is why the default `NIX_DEPLOY_RSH` is `ssh -F /dev/null ...`.

Limits to know: the ssh backend needs unprivileged user namespaces on the target
(`nix --store` with a local root; present on the cluster nodes tried); a bare static Nix has no
config, so every invocation passes `--extra-experimental-features nix-command` itself;
`x86_64-linux` and `aarch64-linux` only; GPU toolchains are the experiment's business,
not nixsci.deploy's.
Not established on this branch: the namespace-root and nested-user-namespace contract. The namespace proof is `deployments.<system>.namespace-proof` (`deploy/tests/rootless-proof.py`); a pass needs the NAR map, namespace evidence, denial checks and teardown, not only a zero exit. Host results from the experiment are in `.tmp/rootless-experiments/REPORT.md` on that branch.

---
title: slurm-remote
description: "Sync a project to a cluster over ssh, submit a job, follow it and fetch the results."
---

`slurm-remote` is for testing local code on a cluster: it syncs the project with
`rsync`, submits a batch script with `sbatch`, follows the job and fetches
results back. Everything runs through SLURM, never on the login node.

```bash
slurm-remote --host mycluster run job.sh --fetch out
slurm-remote --host mycluster run job.sh -- pytest -x tests/
slurm-remote --host mycluster run --sbatch '--nodes 1 --time 00:10:00' -- pytest -x
```

---

## Configuration

The host and remote directory come from, in order of precedence, the flags
`--host` and `--remote-dir`, the environment variables `SLURM_REMOTE_HOST` and
`SLURM_REMOTE_DIR`, and a `slurm-remote.json` in the project directory:

```json
{
  "host": "mycluster",
  "remote_dir": "~/scratch",
  "excludes": [".git", ".venv", "__pycache__"],
  "use_gitignore": true,
  "setup": ["module load python-waterboa", "source ~/venvs/dev/bin/activate"],
  "poll_interval": 30
}
```

The project lands in `<remote_dir>/<local directory name>`, so separate
worktrees do not overwrite each other. `setup` lines are put before a command
given to `run`.

---

## Commands

| Command | What it does |
|---------|--------------|
| `sync [--delete]` | Rsync the project to the cluster. `.git`, `.venv`, caches and build output are excluded by default, and so is everything your `.gitignore` files ignore (`"use_gitignore": false` turns that off). |
| `submit SCRIPT` | Sync, `sbatch` the script and print the job id. |
| `status JOB_ID` | Print the job state, from `squeue` or else `sacct`. |
| `logs JOB_ID [-f] [-n N]` | Show, or follow, the job's stdout file. |
| `fetch PATH...` | Copy files from the remote project directory back, keeping their layout. |
| `cancel JOB_ID` | Cancel a job with `scancel`. |
| `run [SCRIPT] [--sbatch OPTIONS] [--fetch PATH...] [-- COMMAND]` | Sync, submit, wait, show the log tail and fetch. Exits non-zero unless the job completed. |

`run` needs a script, `--sbatch` options or a command. `--sbatch` takes any
`generate-slurm-script` options in one quoted string and adds them to the
pragmas of `SCRIPT`, or builds the whole script if there is none. With
`-- COMMAND`, `run` keeps the pragmas but runs your command (after the `setup`
lines) instead of the script body. The script is sent to `sbatch` through
standard input, so no file is created in your project or on the cluster. The
command is quoted as separate arguments: use `-- bash -c '...'` for shell
syntax such as `$(...)` or pipes.

Ctrl-C while `run` is waiting cancels the job, so no forgotten job keeps
running; give `--no-cancel` to leave it running.

---

## Testing a project on the cluster

For developing locally and running the tests on the cluster, describe the
cluster side once in `slurm-remote.json`:

```json
{
  "host": "mycluster",
  "env": {
    "modules": ["python-waterboa", "openmpi"],
    "install": "pip install -e '.[test]'",
    "sbatch": "--partition dbg --ntasks 1 --time 00:30:00"
  },
  "default_profile": "cpu",
  "profiles": {
    "cpu":  {"sbatch": "--partition dbg --cpus-per-task 32 --time 00:30:00",
             "command": "pytest -n 32", "fetch": ["junit.xml"]},
    "mpi4": {"sbatch": "--ntasks 4 --time 00:20:00", "command": "mpirun -n 4 pytest"},
    "full": {"sbatch": "--time 01:00:00", "command": "pytest", "shards": 8}
  }
}
```

```bash
slurm-remote doctor                       # check the setup
slurm-remote env                          # build the environment (only if stale)
slurm-remote test                         # default profile
slurm-remote test -p mpi4 -- -k collisions
slurm-remote watch -- -x                  # re-run on every local change
```

### Environment

`env` builds a virtual environment in `<remote project>/.venv` in a batch job,
not on the login node. A stamp holds a hash of the lock files (`uv.lock`,
`poetry.lock`, `requirements.txt`, `pyproject.toml`, or the `lock_files` you
list) and of the `env` section, so it is rebuilt only when they change. `run`
and `test` check the stamp (one cheap ssh call), rebuild if needed and activate
the environment, after the `module load` lines. `slurm-remote env --rebuild`
starts from scratch. Keys: `modules`, `install` (default `pip install -e .`),
`create` (default `python3 -m venv <path>`), `path`, `sbatch`.

### Profiles and sharding

A profile holds `sbatch` options (as for `--sbatch`), the `command`, paths to
`fetch` afterwards and optionally `shards`. Arguments after `--` are appended
to the command, `--sbatch` adds or overrides resources and `--fetch` adds paths.
The command is run through the shell, so `mpirun -n 4 pytest` works.

With `shards: N` or `--shards N` the tests are split over a job array: task
*i* runs every N-th test (a small pytest plugin is injected through
`PYTEST_ADDOPTS`, so your command must be pytest). The log tail of every shard
is shown, and the exit code is zero only if every shard passed.

### Held session

```bash
slurm-remote session start --sbatch '--partition dbg --time 01:00:00'
slurm-remote test            # runs inside the allocation: no queue wait
slurm-remote session status  # state and time left
slurm-remote session stop
```

`session start` submits a job that only sleeps and waits until it runs. While it
does, `run` and `test` execute through `srun --jobid` in that allocation, and
the output streams directly. The session has a time limit (two hours by
default), so a forgotten session ends by itself. Use `--no-session` to submit a
normal batch job anyway; sharded runs always use batch jobs. `srun_options` in
the configuration (default `["--overlap", "--whole"]`) sets the step options.

### Watch

`watch` runs the tests once and again whenever a local file changes (files
ignored by git are skipped). Together with a held session this gives a
sub-second loop of save, sync and test.

### Other commands

- `doctor` checks local `rsync`, the ssh connection, the SLURM tools, the
  remote directory, the modules, the partitions in your profiles, the
  environment stamp and the session, one line each.
- `clean [--env] [--yes]` removes the remote project directory, or only the
  environment.
- `--dry-run` (before the command) prints the ssh and rsync commands instead of
  running them.
- `shebang` in the configuration sets the first line of generated scripts, e.g.
  `"#!/bin/bash -l"` where `module` only exists in login shells.

While a batch job runs, its log is streamed with one `tail -F` over the
multiplexed connection, which costs the scheduler nothing; the state is still
polled at most every 15 s.

---

## Good cluster citizenship

- SSH connections are multiplexed (`ControlMaster`, 4 h), so you authenticate
  once, also with 2FA. Turn it off with `--no-multiplex` if your site forbids it.
- Status polling is limited to at most one check per 15 s, whatever
  `poll_interval` says (15 s is the default).
- Compute only happens in submitted jobs. Do not use `sync` to push large
  environments; build them on the cluster.

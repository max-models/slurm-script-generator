"""Run a test suite on the cluster from named profiles.

Profiles live in ``slurm-remote.json``:

.. code-block:: json

    {
      "default_profile": "cpu",
      "profiles": {
        "cpu": {
          "sbatch": "--partition dcgp_fua_dbg --nodes 1 --cpus-per-task 32 --time 00:30:00",
          "command": "pytest -n 32",
          "fetch": ["junit.xml"]
        },
        "mpi4": {"sbatch": "--ntasks 4 --time 00:20:00", "command": "mpirun -n 4 pytest"},
        "full": {"sbatch": "--time 01:00:00", "command": "pytest", "shards": 8}
      }
    }

``slurm-remote test --profile cpu -- -k collisions`` runs the profile's command
with the extra arguments appended. With ``shards`` (or ``--shards N``) the
suite is split over a job array, one slice of the tests per task, and the exit
code is zero only if every slice passed. ``watch`` runs the tests again
whenever a local file changes.
"""

import os
import shlex
import subprocess
import time

from slurm_script_generator import remote as core

# A pytest plugin that keeps every N-th test, selected by the array task id.
SHARD_PLUGIN = """\
import os


def pytest_collection_modifyitems(config, items):
    count = int(os.environ["SLURM_REMOTE_SHARDS"])
    index = int(os.environ["SLURM_ARRAY_TASK_ID"])
    keep = [item for number, item in enumerate(items) if number % count == index]
    drop = [item for number, item in enumerate(items) if number % count != index]
    config.hook.pytest_deselected(items=drop)
    items[:] = keep
"""

SHARD_LOG = "slurm-remote-%A_%a.out"


def resolve_profile(config: core.RemoteConfig, name: str | None) -> tuple[str, dict]:
    """Pick a test profile.

    Args:
        config: The remote configuration with its profiles.
        name: The profile asked for, or None for the default or the only one.

    Returns:
        The profile name and its settings.

    Raises:
        ValueError: If there is no such profile or none can be chosen.
    """
    profiles = config.profiles
    name = name or config.default_profile
    if name is None and len(profiles) == 1:
        name = next(iter(profiles))
    if name is None:
        if profiles:
            raise ValueError(
                "Choose a profile with --profile: " + ", ".join(sorted(profiles))
            )
        return "default", {}
    if name not in profiles:
        raise ValueError(
            f"Unknown profile {name!r}. Available: {', '.join(sorted(profiles)) or 'none'}"
        )
    return name, profiles[name]


def build_test_script(
    config: core.RemoteConfig,
    project_dir: str,
    profile: dict,
    sbatch: str | None,
    extra: list[str],
    shards: int = 0,
) -> str:
    """Build the batch script of a test run.

    Args:
        config: The remote configuration.
        project_dir: Local project directory.
        profile: The profile settings.
        sbatch: Extra ``generate-slurm-script`` options, after the profile's.
        extra: Arguments appended to the profile's command.
        shards: Number of array tasks to split the tests over, or 0.

    Returns:
        The text of the batch script.
    """
    options = " ".join(filter(None, [profile.get("sbatch"), sbatch]))
    if shards > 1:
        options += f" --array 0-{shards - 1} --output {SHARD_LOG}"
    command = " ".join([profile.get("command", "pytest"), shlex.join(extra)]).strip()
    if shards > 1:
        command = "\n".join(
            [
                "_shard_dir=$(mktemp -d)",
                (
                    "cat > $_shard_dir/slurm_remote_shard.py <<'SHARD_PLUGIN_EOF'\n"
                    f"{SHARD_PLUGIN}SHARD_PLUGIN_EOF"
                ),
                "export PYTHONPATH=$_shard_dir${PYTHONPATH:+:$PYTHONPATH}",
                'export PYTEST_ADDOPTS="${PYTEST_ADDOPTS} -p slurm_remote_shard"',
                f"export SLURM_REMOTE_SHARDS={shards}",
                command,
            ]
        )
    pragmas = core.build_pragmas(options)
    return core.make_command_script(
        pragmas, command, core.setup_lines(config, project_dir), config.shebang
    )


def array_states(config: core.RemoteConfig, job_id: int) -> list[str]:
    """Return the states of the tasks of a job array.

    Raises:
        RuntimeError: If the scheduler knows no task of the job.
    """
    result = core.remote_run(config, f"sacct -n -X -P -j {job_id} -o JobID,State")
    states = []
    for line in result.stdout.splitlines():
        if "|" in line:
            states.append(line.split("|", 1)[1].split()[0].rstrip("+"))
    if result.returncode != 0 or not states:
        raise RuntimeError(f"No state found for job array {job_id}.")
    return states


def wait_array(
    config: core.RemoteConfig, job_id: int, sleep=None, report=None
) -> list[str]:
    """Poll a job array until all its tasks reached a final state.

    Args:
        config: The remote configuration.
        job_id: The array job id.
        sleep: Function used to wait, replaceable in tests.
        report: Function used to print progress.

    Returns:
        The final states of the tasks.
    """
    sleep = sleep or time.sleep
    report = report or (lambda message: print(message, flush=True))
    last = None
    while True:
        states = array_states(config, job_id)
        summary = ", ".join(
            f"{states.count(name)} {name.lower()}" for name in sorted(set(states))
        )
        if summary != last:
            report(f"Job {job_id}: {summary}")
            last = summary
        if all(state in core.FINAL_STATES for state in states):
            return states
        sleep(config.poll_interval)


def run_sharded(
    config: core.RemoteConfig,
    project_dir: str,
    text: str,
    shards: int,
    *,
    delete: bool = False,
    keep: bool = False,
    lines: int = 15,
    fetch_paths: list[str] | None = None,
) -> int:
    """Run a script as a job array and report every task.

    Returns:
        0 if every task completed, 130 if interrupted, else 1.
    """
    from slurm_script_generator import remote_env

    if core.sync(config, project_dir, delete=delete) != 0:
        raise RuntimeError("rsync failed.")
    remote_env.ensure_env(config, project_dir)
    job_id = core.submit(config, project_dir, script_text=text, do_sync=False)
    print(f"Submitted job array {job_id} with {shards} tasks", flush=True)
    if core.DRY_RUN:
        return 0
    try:
        states = wait_array(config, job_id)
    except KeyboardInterrupt:
        return core.interrupt(config, job_id, keep)
    target = core.project_path(config, project_dir)
    for task in range(shards):
        log = core.remote_quote(f"{target}/slurm-remote-{job_id}_{task}.out")
        print(f"\n=== shard {task} ===", flush=True)
        core.run(core.ssh_command(config, f"tail -n {lines} {log}"))
    if fetch_paths:
        core.fetch(config, project_dir, fetch_paths)
    failed = [state for state in states if state != "COMPLETED"]
    print(f"\n{len(states) - len(failed)} of {len(states)} shards passed.")
    return 0 if not failed else 1


def run_test(args, config) -> int:
    """Run the tests of the chosen profile once."""
    _name, profile = resolve_profile(config, args.profile)
    shards = args.shards if args.shards is not None else profile.get("shards", 0)
    text = build_test_script(
        config, args.project, profile, args.sbatch, args.command, shards
    )
    fetch_paths = [*profile.get("fetch", []), *args.fetch]
    if shards > 1:
        return run_sharded(
            config,
            args.project,
            text,
            shards,
            delete=args.delete,
            keep=args.no_cancel,
            lines=min(args.lines, 15),
            fetch_paths=fetch_paths,
        )
    return core.run_job(
        config,
        args.project,
        text=text,
        delete=args.delete,
        follow=not args.no_follow,
        keep=args.no_cancel,
        lines=args.lines,
        fetch_paths=fetch_paths,
        use_session=not args.no_session,
    )


def cmd_test(args, config) -> int:
    """Handle ``slurm-remote test``."""
    return run_test(args, config)


def snapshot(project_dir: str, excludes: list[str]) -> dict[str, int]:
    """Return the modification times of the local project files.

    Uses ``git ls-files`` in a git repository, so ignored files do not count;
    otherwise walks the directory, skipping the excluded names.
    """
    try:
        result = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=project_dir,
            capture_output=True,
            text=True,
            check=False,
        )
        names = result.stdout.split("\0") if result.returncode == 0 else None
    except OSError:
        names = None
    if names is None:
        names = []
        for root, dirs, files in os.walk(project_dir):
            dirs[:] = [name for name in dirs if name not in excludes]
            names += [
                os.path.relpath(os.path.join(root, name), project_dir)
                for name in files
                if name not in excludes
            ]
    times = {}
    for name in filter(None, names):
        try:
            times[name] = os.stat(os.path.join(project_dir, name)).st_mtime_ns
        except OSError:
            continue
    return times


def watch_loop(
    action,
    project_dir: str,
    excludes: list[str],
    interval: float = 1.0,
    sleep=time.sleep,
    max_runs: int | None = None,
) -> int:
    """Run *action* now and again whenever a project file changes.

    Args:
        action: Function run on every change; its exit code is only reported.
        project_dir: Local project directory.
        excludes: Names to skip when no git repository is available.
        interval: Seconds between looks at the files.
        sleep: Function used to wait, replaceable in tests.
        max_runs: Stop after this many runs (for tests); None for no limit.

    Returns:
        0 after Ctrl-C or the last run.
    """
    runs = 0
    seen = snapshot(project_dir, excludes)
    try:
        while True:
            code = action()
            runs += 1
            print(f"\n[watch] exit code {code}; waiting for changes ...", flush=True)
            if max_runs is not None and runs >= max_runs:
                return 0
            while True:
                sleep(interval)
                current = snapshot(project_dir, excludes)
                if current != seen:
                    # let a burst of saves settle before running
                    sleep(interval)
                    seen = snapshot(project_dir, excludes)
                    break
    except KeyboardInterrupt:
        print("\n[watch] stopped.")
        return 0


def cmd_watch(args, config) -> int:
    """Handle ``slurm-remote watch``: run the tests on every local change."""
    return watch_loop(
        lambda: run_test(args, config),
        args.project,
        config.excludes,
        interval=args.interval,
    )


def add_test_options(p) -> None:
    """Add the options shared by ``test`` and ``watch``."""
    p.add_argument("-p", "--profile", help="Profile from the configuration.")
    p.add_argument("--sbatch", metavar="OPTIONS", help="Extra resources.")
    p.add_argument(
        "--shards", type=int, default=None, help="Split the tests over a job array."
    )
    core.add_job_options(p)

"""Test local code on a cluster over ssh.

``slurm-remote`` syncs the current project to a cluster with ``rsync``, submits
a batch script there with ``sbatch``, follows the job and fetches results back.
All compute goes through SLURM, never the login node, and status polling has a
minimum interval so that the scheduler is not hammered.

The host and remote directory come from flags, the ``SLURM_REMOTE_HOST`` and
``SLURM_REMOTE_DIR`` environment variables, or a ``slurm-remote.json`` file in
the project directory, in that order of precedence. SSH connections are
multiplexed (``ControlMaster``) so that you authenticate once, also with 2FA.

On top of this core, :mod:`slurm_script_generator.remote_env` builds a virtual
environment on the cluster, :mod:`slurm_script_generator.remote_session` holds
an allocation for fast repeated runs, :mod:`slurm_script_generator.remote_test`
runs a test suite from named profiles (also sharded, or on file changes) and
:mod:`slurm_script_generator.remote_doctor` checks the setup.
"""

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass, field

CONFIG_FILE = "slurm-remote.json"
DEFAULT_REMOTE_DIR = "~/slurm-remote"

# Never push these: environments and VCS data are large and cluster-specific.
DEFAULT_EXCLUDES = (
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    "*.pyc",
    "node_modules",
    "build",
    "*.egg-info",
    ".slurm-remote-session",
)

# Polling faster than this loads the SLURM controller; many sites forbid it.
MIN_POLL_INTERVAL = 15

# Seconds to let the last log lines arrive before streaming stops.
FOLLOW_GRACE = 2

# Job states in which the job will not change any more.
FINAL_STATES = frozenset(
    {
        "BOOT_FAIL",
        "CANCELLED",
        "COMPLETED",
        "DEADLINE",
        "FAILED",
        "NODE_FAIL",
        "OUT_OF_MEMORY",
        "PREEMPTED",
        "REVOKED",
        "TIMEOUT",
    }
)


@dataclass
class RemoteConfig:
    """Where and how to run on the cluster.

    Attributes:
        host: ssh destination, e.g. a ``Host`` alias from ``~/.ssh/config``.
        remote_dir: Directory on the cluster that holds one folder per project.
        excludes: rsync exclude patterns for the sync.
        setup: Shell lines (``module load ...``) put before a command given to
            ``run``.
        use_gitignore: Whether the sync also skips what ``.gitignore`` ignores.
        multiplex: Whether to reuse one ssh connection for all calls.
        poll_interval: Seconds between status checks while waiting.
        shebang: First line of generated batch scripts; use ``#!/bin/bash -l``
            where ``module`` is only available in login shells.
        env: Environment to build on the cluster (see
            :mod:`slurm_script_generator.remote_env`); empty for none.
        profiles: Named test profiles (see
            :mod:`slurm_script_generator.remote_test`).
        default_profile: Profile used by ``test`` without ``--profile``.
        srun_options: Options of the ``srun`` that runs a command inside a
            held session allocation.
    """

    host: str
    remote_dir: str = DEFAULT_REMOTE_DIR
    excludes: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDES))
    setup: list[str] = field(default_factory=list)
    use_gitignore: bool = True
    multiplex: bool = True
    poll_interval: int = MIN_POLL_INTERVAL
    shebang: str = "#!/bin/bash"
    env: dict = field(default_factory=dict)
    profiles: dict = field(default_factory=dict)
    default_profile: str | None = None
    srun_options: list[str] = field(default_factory=lambda: ["--overlap", "--whole"])

    def __post_init__(self) -> None:
        """Enforce the minimum polling interval."""
        self.poll_interval = max(int(self.poll_interval), MIN_POLL_INTERVAL)


def load_config(
    project_dir: str,
    host: str | None = None,
    remote_dir: str | None = None,
    config_path: str | None = None,
) -> RemoteConfig:
    """Resolve the configuration from flags, environment and config file.

    Args:
        project_dir: The local project directory, where the config file lives.
        host: ssh destination given on the command line.
        remote_dir: Remote base directory given on the command line.
        config_path: Alternative path of the JSON config file.

    Returns:
        The resolved configuration.

    Raises:
        ValueError: If no host is configured anywhere.
    """
    data = {}
    path = config_path or os.path.join(project_dir, CONFIG_FILE)
    if os.path.isfile(path):
        with open(path) as handle:
            data = json.load(handle)
    elif config_path:
        raise ValueError(f"No such config file: {config_path}")

    host = host or os.environ.get("SLURM_REMOTE_HOST") or data.pop("host", None)
    data.pop("host", None)
    remote_dir = (
        remote_dir
        or os.environ.get("SLURM_REMOTE_DIR")
        or data.pop("remote_dir", None)
        or DEFAULT_REMOTE_DIR
    )
    data.pop("remote_dir", None)
    if not host:
        raise ValueError(
            f"No host: use --host, SLURM_REMOTE_HOST or a 'host' key in {CONFIG_FILE}."
        )
    return RemoteConfig(host=host, remote_dir=remote_dir, **data)


def ssh_options(config: RemoteConfig) -> list[str]:
    """Return the ssh options shared by ssh and rsync calls."""
    if not config.multiplex:
        return []
    return [
        "-o",
        "ControlMaster=auto",
        "-o",
        "ControlPath=~/.ssh/slurm-remote-%C",
        "-o",
        "ControlPersist=4h",
    ]


def project_path(config: RemoteConfig, project_dir: str) -> str:
    """Return the project's directory on the cluster.

    One folder per local directory name, so separate worktrees do not
    overwrite each other.
    """
    name = os.path.basename(os.path.abspath(project_dir))
    return f"{config.remote_dir.rstrip('/')}/{name}"


def remote_quote(path: str) -> str:
    """Quote a remote path but keep a leading ``~`` expandable."""
    if path == "~" or path.startswith("~/"):
        return "~/" + shlex.quote(path[2:]) if len(path) > 2 else "~"
    return shlex.quote(path)


def ssh_command(
    config: RemoteConfig, remote_command: str, tty: bool = False
) -> list[str]:
    """Build the ssh command that runs *remote_command* on the cluster."""
    return [
        "ssh",
        *(["-t"] if tty else []),
        *ssh_options(config),
        config.host,
        remote_command,
    ]


def rsync_command(
    config: RemoteConfig,
    source: str,
    destination: str,
    excludes: list[str],
    delete: bool = False,
    files: list[str] | None = None,
    gitignore: bool = False,
) -> list[str]:
    """Build an rsync command that uses the shared ssh options."""
    command = [
        "rsync",
        "-az",
        "-e",
        shlex.join(["ssh", *ssh_options(config)]),
    ]
    if delete:
        command.append("--delete")
    for pattern in excludes:
        command += ["--exclude", pattern]
    if gitignore:
        # Per-directory merge of .gitignore files, like git itself.
        command += ["--filter", ":- .gitignore"]
    if files:
        command.append("--relative")
    command += [source, destination]
    return command


# With --dry-run the commands are printed instead of run.
DRY_RUN = False


def run(
    command: list[str], capture: bool = False, input_text: str | None = None
) -> subprocess.CompletedProcess:
    """Run a command, optionally capturing text output.

    With ``--dry-run`` the command is printed, not run, and a job id of 0 is
    reported as its output.

    Raises:
        RuntimeError: If the executable (ssh or rsync) is not installed.
    """
    if DRY_RUN:
        note = f"  # stdin: {len(input_text)} bytes" if input_text else ""
        print(f"+ {shlex.join(command)}{note}", flush=True)
        return subprocess.CompletedProcess(command, 0, stdout="0\n", stderr="")
    try:
        return subprocess.run(
            command, text=True, capture_output=capture, check=False, input=input_text
        )
    except FileNotFoundError as error:
        raise RuntimeError(f"{command[0]} not found on this machine.") from error


def remote_run(
    config: RemoteConfig, remote_command: str, input_text: str | None = None
) -> subprocess.CompletedProcess:
    """Run a command over ssh and capture its output.

    Args:
        config: The remote configuration.
        remote_command: The shell command to run on the cluster.
        input_text: Text to send to the command's standard input.
    """
    return run(ssh_command(config, remote_command), capture=True, input_text=input_text)


def sync(config: RemoteConfig, project_dir: str, delete: bool = False) -> int:
    """Rsync the project to the cluster.

    Returns:
        The exit code of rsync.
    """
    target = project_path(config, project_dir)
    made = remote_run(config, f"mkdir -p {remote_quote(target)}")
    if made.returncode != 0:
        print(made.stderr, file=sys.stderr, end="")
        return made.returncode
    source = os.path.abspath(project_dir).rstrip("/") + "/"
    command = rsync_command(
        config,
        source,
        f"{config.host}:{target}/",
        config.excludes,
        delete=delete,
        gitignore=config.use_gitignore,
    )
    return run(command).returncode


def parse_job_id(output: str) -> int:
    """Extract the job id from ``sbatch --parsable`` output.

    Raises:
        ValueError: If the output holds no job id.
    """
    match = re.match(r"\s*(\d+)", output)
    if not match:
        raise ValueError(f"Could not read a job id from sbatch output: {output!r}")
    return int(match.group(1))


def make_command_script(
    script_text: str,
    command: str,
    setup: list[str],
    shebang: str = "#!/bin/bash",
) -> str:
    """Build a batch script that runs *command* with the pragmas of a script.

    Args:
        script_text: Text of the batch script whose ``#SBATCH`` lines to keep.
        command: The shell command to run instead of the script's body.
        setup: Lines to put before the command.
        shebang: The first line of the script.

    Returns:
        The text of the new batch script.
    """
    pragmas = [
        line for line in script_text.splitlines() if line.strip().startswith("#SBATCH")
    ]
    lines = [shebang, *pragmas, "set -e", *setup, command]
    return "\n".join(lines) + "\n"


def submit(
    config: RemoteConfig,
    project_dir: str,
    script: str | None = None,
    delete: bool = False,
    script_text: str | None = None,
    do_sync: bool = True,
) -> int:
    """Sync the project and submit a batch script there.

    Args:
        config: The remote configuration.
        project_dir: Local project directory.
        script: Path of the batch script, relative to *project_dir*.
        delete: Remove remote files that no longer exist locally.
        script_text: The text of a batch script to submit through standard
            input instead of *script*, so that no file is created anywhere.
        do_sync: Whether to sync the project first; false if already done.

    Returns:
        The job id.

    Raises:
        RuntimeError: If syncing or submitting fails.
    """
    if do_sync and sync(config, project_dir, delete=delete) != 0:
        raise RuntimeError("rsync failed.")
    target = project_path(config, project_dir)
    if script_text is None:
        if script is None:
            raise ValueError("Give a script path or the text of a script.")
        sbatch = f"sbatch --parsable {shlex.quote(script)}"
    else:
        sbatch = "sbatch --parsable"
    result = remote_run(
        config, f"cd {remote_quote(target)} && {sbatch}", input_text=script_text
    )
    if result.returncode != 0:
        raise RuntimeError(f"sbatch failed: {result.stderr.strip()}")
    return parse_job_id(result.stdout)


def cancel(config: RemoteConfig, job_id: int) -> int:
    """Cancel a job on the cluster.

    Returns:
        The exit code of scancel.
    """
    result = remote_run(config, f"scancel {job_id}")
    if result.returncode != 0:
        print(result.stderr.strip(), file=sys.stderr)
    return result.returncode


def job_state(config: RemoteConfig, job_id: int) -> str:
    """Return the state of a job, from squeue or else sacct.

    Raises:
        RuntimeError: If neither command knows the job.
    """
    result = remote_run(config, f"squeue -h -j {job_id} -o %T")
    state = result.stdout.strip().splitlines()
    if result.returncode == 0 and state:
        return state[0].strip()
    result = remote_run(config, f"sacct -n -X -j {job_id} -o State%20")
    states = result.stdout.split()
    if result.returncode != 0 or not states:
        raise RuntimeError(f"No state found for job {job_id}.")
    return states[0].rstrip("+")


def job_log_path(config: RemoteConfig, project_dir: str, job_id: int) -> str:
    """Return the stdout file of a job on the cluster."""
    result = remote_run(config, f"scontrol show job -o {job_id}")
    match = re.search(r"StdOut=(\S+)", result.stdout)
    if match:
        return match.group(1)
    return f"{project_path(config, project_dir)}/slurm-{job_id}.out"


def wait(
    config: RemoteConfig,
    job_id: int,
    sleep=None,
    report=None,
    on_state=None,
    stop_at: frozenset[str] = frozenset(),
) -> str:
    """Poll a job until it reaches a final state.

    Args:
        config: The remote configuration, with the polling interval.
        job_id: The job to follow.
        sleep: Function used to wait, replaceable in tests.
        report: Function used to print state changes.
        on_state: Function called with the state whenever it changes.
        stop_at: Extra states at which to return, e.g. ``{"RUNNING"}``.

    Returns:
        The final state, or the state in *stop_at* that was reached.
    """
    sleep = sleep or time.sleep
    report = report or (lambda message: print(message, flush=True))
    last = None
    while True:
        state = job_state(config, job_id)
        if state != last:
            report(f"Job {job_id}: {state}")
            last = state
            if on_state:
                on_state(state)
        if state.split()[0] in FINAL_STATES or state in stop_at:
            return state
        sleep(config.poll_interval)


def fetch(
    config: RemoteConfig,
    project_dir: str,
    paths: list[str],
    remote_absolute: bool = False,
) -> int:
    """Copy files from the cluster project directory back, keeping layout.

    Args:
        config: The remote configuration.
        project_dir: Local project directory.
        paths: Paths relative to the remote project directory, or absolute
            remote paths when *remote_absolute* is set.
        remote_absolute: Treat *paths* as absolute remote paths and copy them
            into the project directory by file name.

    Returns:
        The exit code of the last rsync.
    """
    target = project_path(config, project_dir)
    local = os.path.abspath(project_dir).rstrip("/") + "/"
    code = 0
    for path in paths:
        if remote_absolute:
            source = f"{config.host}:{path}"
        else:
            source = f"{config.host}:{target}/./{path}"
        command = rsync_command(
            config, source, local, [], files=None if remote_absolute else [path]
        )
        code = run(command).returncode or code
    return code


def cmd_sync(args, config) -> int:
    """Handle ``slurm-remote sync``."""
    return sync(config, args.project, delete=args.delete)


def cmd_submit(args, config) -> int:
    """Handle ``slurm-remote submit``."""
    job_id = submit(config, args.project, args.script, delete=args.delete)
    print(job_id)
    return 0


def cmd_status(args, config) -> int:
    """Handle ``slurm-remote status``."""
    print(job_state(config, args.job_id))
    return 0


def cmd_logs(args, config) -> int:
    """Handle ``slurm-remote logs``."""
    path = job_log_path(config, args.project, args.job_id)
    if args.follow:
        command = f"tail -n {args.lines} -F {remote_quote(path)}"
    else:
        command = f"tail -n {args.lines} {remote_quote(path)}"
    return run(ssh_command(config, command)).returncode


def cmd_fetch(args, config) -> int:
    """Handle ``slurm-remote fetch``."""
    return fetch(config, args.project, args.paths)


def build_pragmas(
    sbatch: str | list[str] | None, script_path: str | None = None
) -> str:
    """Build the text of a batch script from ``generate-slurm-script`` options.

    Args:
        sbatch: The options, as one string or a list of arguments.
        script_path: A batch script whose pragmas and body to start from.

    Returns:
        The script text, without header comment.
    """
    from slurm_script_generator.main import add_args_to_script
    from slurm_script_generator.main import build_parser as build_pragma_parser
    from slurm_script_generator.slurm_script import SlurmScript

    arguments = shlex.split(sbatch) if isinstance(sbatch, str) else list(sbatch or [])
    script = SlurmScript.read_script(path=script_path) if script_path else SlurmScript()
    add_args_to_script(script, build_pragma_parser().parse_args(arguments))
    return script.to_string(include_header=False)


def setup_lines(config: RemoteConfig, project_dir: str) -> list[str]:
    """Return the lines that prepare a job: the environment, then ``setup``."""
    from slurm_script_generator import remote_env

    return [*remote_env.activation_lines(config, project_dir), *config.setup]


def build_run_script(args, config) -> tuple[str | None, str | None]:
    """Decide what ``run`` submits.

    Args:
        args: The parsed ``run`` arguments.
        config: The remote configuration, for its ``setup`` lines.

    Returns:
        A pair ``(script path, script text)`` of which exactly one is set: the
        path of an unchanged script in the project, or the text of a script
        built from the pragmas of the script (if given), the ``--sbatch``
        options and the command after ``--``.

    Raises:
        ValueError: If neither a script, options nor a command is given.
    """
    if not args.command and not args.sbatch:
        if not args.script:
            raise ValueError("Give a script, --sbatch options or a command after --.")
        return args.script, None

    path = os.path.join(args.project, args.script) if args.script else None
    text = build_pragmas(args.sbatch, path)
    if args.command:
        text = make_command_script(
            text,
            shlex.join(args.command),
            setup_lines(config, args.project),
            config.shebang,
        )
    return None, text


class LogFollower:
    """Stream the stdout file of a running job to the terminal.

    One ``tail -F`` over the multiplexed ssh connection, so following costs no
    extra polling of the scheduler.
    """

    def __init__(self, config: RemoteConfig, project_dir: str, job_id: int):
        """Remember which job log to follow."""
        self.config = config
        self.project_dir = project_dir
        self.job_id = job_id
        self.process: subprocess.Popen | None = None

    @property
    def started(self) -> bool:
        """Whether streaming has begun."""
        return self.process is not None

    def start(self) -> None:
        """Start streaming the log from its beginning, once."""
        if self.started or DRY_RUN:
            return
        path = job_log_path(self.config, self.project_dir, self.job_id)
        command = ssh_command(self.config, f"tail -n +1 -F {remote_quote(path)}")
        self.process = subprocess.Popen(command, text=True)

    def stop(self, sleep=time.sleep) -> None:
        """Stop streaming after letting the last lines arrive."""
        if self.process is None:
            return
        sleep(FOLLOW_GRACE)
        self.process.terminate()
        self.process.wait()


def finish_job(
    config: RemoteConfig,
    project_dir: str,
    job_id: int,
    state: str,
    follower: LogFollower | None,
    lines: int,
    fetch_paths: list[str],
) -> int:
    """Show the log (if not streamed), fetch results and return an exit code."""
    if follower is not None and follower.started:
        follower.stop()
    else:
        log = job_log_path(config, project_dir, job_id)
        run(ssh_command(config, f"tail -n {lines} {remote_quote(log)}"))
    if fetch_paths:
        fetch(config, project_dir, fetch_paths)
    return 0 if state.split()[0] == "COMPLETED" else 1


def interrupt(config: RemoteConfig, job_id: int, keep: bool) -> int:
    """Handle Ctrl-C while waiting for a job: cancel it unless *keep*."""
    if keep:
        print(f"\nInterrupted: job {job_id} keeps running.", flush=True)
    else:
        print(f"\nInterrupted: cancelling job {job_id}.", flush=True)
        cancel(config, job_id)
    return 130


def run_job(
    config: RemoteConfig,
    project_dir: str,
    script: str | None = None,
    text: str | None = None,
    *,
    delete: bool = False,
    follow: bool = True,
    keep: bool = False,
    lines: int = 50,
    fetch_paths: list[str] | None = None,
    use_session: bool = True,
) -> int:
    """Sync, prepare the environment, run a script and wait for it.

    The script runs in a held session allocation if there is one (and *text*
    is given), otherwise as a batch job whose log is streamed while it runs.

    Args:
        config: The remote configuration.
        project_dir: Local project directory.
        script: Path of a batch script in the project.
        text: Text of a batch script, sent through stdin.
        delete: Remove remote files that no longer exist locally.
        follow: Stream the log while the job runs.
        keep: Keep the job running on Ctrl-C.
        lines: Log lines to show when the log was not streamed.
        fetch_paths: Paths to fetch afterwards.
        use_session: Whether to use a held session allocation if there is one.

    Returns:
        0 if the job completed, 130 if interrupted, else 1.

    Raises:
        RuntimeError: If syncing or building the environment fails.
    """
    from slurm_script_generator import remote_env, remote_session

    fetch_paths = fetch_paths or []
    if sync(config, project_dir, delete=delete) != 0:
        raise RuntimeError("rsync failed.")
    remote_env.ensure_env(config, project_dir)

    session = None
    if use_session and text is not None:
        session = remote_session.active_session(config, project_dir)
    if session is not None:
        print(f"Running in session {session}", flush=True)
        code = remote_session.run_in_session(config, project_dir, session, text)
        if fetch_paths:
            fetch(config, project_dir, fetch_paths)
        return code

    job_id = submit(config, project_dir, script, script_text=text, do_sync=False)
    print(f"Submitted job {job_id}", flush=True)
    if DRY_RUN:
        return 0
    follower = LogFollower(config, project_dir, job_id) if follow else None
    try:
        state = wait(
            config,
            job_id,
            on_state=lambda state: (
                follower.start() if follower and state == "RUNNING" else None
            ),
        )
        if follower is not None and state in FINAL_STATES:
            follower.start()  # a job that ended between two polls
    except KeyboardInterrupt:
        if follower is not None:
            follower.stop(sleep=lambda _: None)
        return interrupt(config, job_id, keep)
    return finish_job(config, project_dir, job_id, state, follower, lines, fetch_paths)


def cmd_cancel(args, config) -> int:
    """Handle ``slurm-remote cancel``."""
    return cancel(config, args.job_id)


def cmd_run(args, config) -> int:
    """Handle ``slurm-remote run``: sync, submit, wait, show the log, fetch.

    Ctrl-C while waiting cancels the job, unless ``--no-cancel`` is given.
    """
    script, text = build_run_script(args, config)
    return run_job(
        config,
        args.project,
        script,
        text,
        delete=args.delete,
        follow=not args.no_follow,
        keep=args.no_cancel,
        lines=args.lines,
        fetch_paths=args.fetch,
        use_session=not args.no_session,
    )


def cmd_clean(args, config) -> int:
    """Handle ``slurm-remote clean``: remove the remote project directory."""
    target = project_path(config, args.project)
    if args.env:
        target = f"{target}/{config.env.get('path', '.venv')}"
    name = target.rstrip("/").rsplit("/", 1)[-1]
    if name in ("", "~", ".", "..") or target in ("/", "~", "~/"):
        raise ValueError(f"Refusing to remove {target!r}.")
    if not args.yes and not DRY_RUN:
        answer = input(f"Remove {config.host}:{target}? [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("Aborted.")
            return 1
    result = remote_run(config, f"rm -rf {remote_quote(target)}")
    if result.returncode != 0:
        print(result.stderr.strip(), file=sys.stderr)
    return result.returncode


def add_job_options(p: argparse.ArgumentParser) -> None:
    """Add the options shared by every command that runs a job."""
    p.add_argument("--no-cancel", action="store_true", help="Keep the job on Ctrl-C.")
    p.add_argument("--no-follow", action="store_true", help="Do not stream the log.")
    p.add_argument(
        "--no-session", action="store_true", help="Ignore a held session allocation."
    )
    p.add_argument("--delete", action="store_true", help="Delete remote extras.")
    p.add_argument("--fetch", nargs="+", default=[], help="Paths to fetch afterwards.")
    p.add_argument("-n", "--lines", type=int, default=50, help="Log lines to show.")


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser of ``slurm-remote``."""
    from slurm_script_generator import (
        remote_doctor,
        remote_env,
        remote_session,
        remote_test,
    )

    parser = argparse.ArgumentParser(
        prog="slurm-remote",
        description="Sync a project to a cluster, submit jobs and follow them over ssh.",
    )
    parser.add_argument("--host", help="ssh destination (or SLURM_REMOTE_HOST).")
    parser.add_argument(
        "--remote-dir", help="Remote base directory (or SLURM_REMOTE_DIR)."
    )
    parser.add_argument("--config", help=f"Config file (default: ./{CONFIG_FILE}).")
    parser.add_argument(
        "--project", default=".", help="Local project directory (default: .)."
    )
    parser.add_argument(
        "--no-multiplex", action="store_true", help="Do not reuse one ssh connection."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the ssh and rsync commands instead of running them.",
    )
    sub = parser.add_subparsers(dest="action", required=True)

    p = sub.add_parser("sync", help="Rsync the project to the cluster.")
    p.add_argument("--delete", action="store_true", help="Delete remote extras.")
    p.set_defaults(func=cmd_sync)

    p = sub.add_parser("submit", help="Sync and sbatch a script; print the job id.")
    p.add_argument("script", help="Batch script, relative to the project.")
    p.add_argument("--delete", action="store_true", help="Delete remote extras.")
    p.set_defaults(func=cmd_submit)

    p = sub.add_parser("status", help="Print the state of a job.")
    p.add_argument("job_id", type=int)
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("logs", help="Show the stdout of a job.")
    p.add_argument("job_id", type=int)
    p.add_argument("-f", "--follow", action="store_true", help="Follow the log.")
    p.add_argument("-n", "--lines", type=int, default=50)
    p.set_defaults(func=cmd_logs)

    p = sub.add_parser("cancel", help="Cancel a job.")
    p.add_argument("job_id", type=int)
    p.set_defaults(func=cmd_cancel)

    p = sub.add_parser("fetch", help="Fetch files from the remote project.")
    p.add_argument("paths", nargs="+", help="Paths relative to the project.")
    p.set_defaults(func=cmd_fetch)

    p = sub.add_parser(
        "run",
        help="Sync, submit, wait for the job, show its log and fetch results.",
        description=(
            "Submit SCRIPT and wait for it. Give a command after '--' to run "
            "it with the script's #SBATCH pragmas (and --sbatch options) "
            "instead of the script body. Ctrl-C cancels the job."
        ),
    )
    p.add_argument("script", nargs="?", help="Batch script, relative to the project.")
    p.add_argument(
        "--sbatch",
        metavar="OPTIONS",
        help=(
            "Resources as generate-slurm-script options in one quoted string, "
            "e.g. --sbatch '--nodes 1 --time 00:10:00 --partition dbg'; added "
            "to the pragmas of SCRIPT, if given."
        ),
    )
    add_job_options(p)
    p.set_defaults(func=cmd_run)

    p = sub.add_parser(
        "env", help="Build the virtual environment on the cluster if it is stale."
    )
    p.add_argument("--rebuild", action="store_true", help="Build from scratch.")
    p.set_defaults(func=remote_env.cmd_env)

    p = sub.add_parser(
        "test",
        help="Run the tests of a profile on the cluster.",
        description="Arguments after '--' are appended to the profile's command.",
    )
    remote_test.add_test_options(p)
    p.set_defaults(func=remote_test.cmd_test)

    p = sub.add_parser("watch", help="Run the tests again whenever a file changes.")
    remote_test.add_test_options(p)
    p.add_argument(
        "--interval", type=float, default=1.0, help="Seconds between file checks."
    )
    p.set_defaults(func=remote_test.cmd_watch)

    p = sub.add_parser("session", help="Hold an allocation for fast repeated runs.")
    p.add_argument("session_action", choices=["start", "stop", "status"])
    p.add_argument("--sbatch", metavar="OPTIONS", help="Resources of the allocation.")
    p.add_argument("-p", "--profile", help="Take the resources from a profile.")
    p.set_defaults(func=remote_session.cmd_session)

    p = sub.add_parser("doctor", help="Check the setup.")
    p.set_defaults(func=remote_doctor.cmd_doctor)

    p = sub.add_parser("clean", help="Remove the project directory on the cluster.")
    p.add_argument("--env", action="store_true", help="Remove only the environment.")
    p.add_argument("-y", "--yes", action="store_true", help="Do not ask.")
    p.set_defaults(func=cmd_clean)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Entry point for the ``slurm-remote`` command-line tool.

    Args:
        argv: Arguments to parse, defaulting to the process arguments.

    Returns:
        The exit code.
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    # Split off the command ourselves: argparse.REMAINDER would swallow
    # options that follow the script path.
    command: list[str] = []
    if "--" in argv:
        separator = argv.index("--")
        argv, command = argv[:separator], argv[separator + 1 :]
    parser = build_parser()
    args = parser.parse_args(argv)
    args.command = command
    try:
        global DRY_RUN
        DRY_RUN = args.dry_run
        config = load_config(args.project, args.host, args.remote_dir, args.config)
        if args.no_multiplex:
            config.multiplex = False
        return args.func(args, config)
    except (ValueError, RuntimeError) as error:
        print(f"slurm-remote: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    # Import the module under its real name: run as __main__, the other
    # remote_* modules would see a second copy with its own DRY_RUN.
    from slurm_script_generator.remote import main as _main

    sys.exit(_main())

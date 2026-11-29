"""Hold an allocation on the cluster for fast repeated runs.

``slurm-remote session start`` submits a batch job that only sleeps, and waits
until it runs. While it does, ``run`` and ``test`` execute their commands with
``srun --jobid`` inside that allocation: no queue wait, and the output streams
directly. ``session stop`` releases the allocation.

The job has a time limit (two hours unless ``--time`` says otherwise), so a
forgotten session ends by itself. Its id is kept in ``.slurm-remote-session``
in the remote project directory.
"""

import re
import shlex
import sys

from slurm_script_generator import remote as core

SESSION_FILE = ".slurm-remote-session"
DEFAULT_TIME = "02:00:00"


def session_file(config: core.RemoteConfig, project_dir: str) -> str:
    """Return the path of the session file on the cluster."""
    return f"{core.project_path(config, project_dir)}/{SESSION_FILE}"


def read_session(config: core.RemoteConfig, project_dir: str) -> int | None:
    """Return the id stored in the session file, or None."""
    path = core.remote_quote(session_file(config, project_dir))
    result = core.remote_run(config, f"cat {path} 2>/dev/null")
    match = re.match(r"\s*(\d+)", result.stdout) if result.returncode == 0 else None
    return int(match.group(1)) if match else None


def active_session(config: core.RemoteConfig, project_dir: str) -> int | None:
    """Return the id of a running session, or None.

    A session file that points to a job that no longer runs is reported and
    ignored.
    """
    if core.DRY_RUN:
        return None
    job_id = read_session(config, project_dir)
    if job_id is None:
        return None
    try:
        state = core.job_state(config, job_id)
    except RuntimeError:
        state = "UNKNOWN"
    if state == "RUNNING":
        return job_id
    print(f"Session {job_id} is {state}: using a batch job.", flush=True)
    return None


def run_in_session(
    config: core.RemoteConfig, project_dir: str, job_id: int, text: str
) -> int:
    """Run a script inside the allocation of a session.

    Args:
        config: The remote configuration.
        project_dir: Local project directory.
        job_id: The session's job id.
        text: The text of the script, sent through standard input.

    Returns:
        The exit code of the script.
    """
    target = core.remote_quote(core.project_path(config, project_dir))
    # bash -s ignores the script's shebang, so pass its interpreter and options
    # (e.g. "/bin/bash -l", where `module` needs a login shell) explicitly.
    interpreter = config.shebang.removeprefix("#!").strip() or "/bin/bash"
    srun = " ".join(
        ["srun", f"--jobid={job_id}", *config.srun_options, f"{interpreter} -s"]
    )
    command = core.ssh_command(config, f"cd {target} && {srun}")
    return core.run(command, input_text=text).returncode


def session_text(config: core.RemoteConfig, sbatch: str | None) -> str:
    """Build the batch script that holds the allocation."""
    arguments = shlex.split(sbatch or "")
    if "--time" not in " ".join(arguments) and "-t" not in arguments:
        arguments += ["--time", DEFAULT_TIME]
    pragmas = core.build_pragmas(arguments)
    return (
        f"{config.shebang}\n"
        + "\n".join(line for line in pragmas.splitlines() if line.startswith("#SBATCH"))
        + "\nsleep infinity\n"
    )


def start(config: core.RemoteConfig, project_dir: str, sbatch: str | None) -> int:
    """Start a session and wait until it runs.

    Returns:
        The job id.

    Raises:
        RuntimeError: If a session is already running or the job fails.
    """
    existing = active_session(config, project_dir)
    if existing is not None:
        raise RuntimeError(f"Session {existing} is already running.")
    if core.sync(config, project_dir) != 0:
        raise RuntimeError("rsync failed.")
    text = session_text(config, sbatch)
    job_id = core.submit(config, project_dir, script_text=text, do_sync=False)
    print(f"Submitted session job {job_id}", flush=True)
    if core.DRY_RUN:
        return job_id
    try:
        state = core.wait(config, job_id, stop_at=frozenset({"RUNNING"}))
    except KeyboardInterrupt:
        core.cancel(config, job_id)
        raise
    if state != "RUNNING":
        raise RuntimeError(f"Session job {job_id} ended: {state}.")
    path = core.remote_quote(session_file(config, project_dir))
    core.remote_run(config, f"echo {job_id} > {path}")
    return job_id


def stop(config: core.RemoteConfig, project_dir: str) -> int:
    """Cancel the session job and remove the session file.

    Returns:
        0 if a session was stopped, 1 if there was none.
    """
    job_id = read_session(config, project_dir)
    if job_id is None:
        print("No session.", file=sys.stderr)
        return 1
    core.cancel(config, job_id)
    path = core.remote_quote(session_file(config, project_dir))
    core.remote_run(config, f"rm -f {path}")
    print(f"Stopped session {job_id}.")
    return 0


def cmd_session(args, config) -> int:
    """Handle ``slurm-remote session start|stop|status``."""
    if args.session_action == "start":
        sbatch = args.sbatch
        if args.profile:
            profile = config.profiles.get(args.profile)
            if profile is None:
                raise ValueError(f"Unknown profile {args.profile!r}.")
            sbatch = " ".join(filter(None, [profile.get("sbatch"), sbatch]))
        job_id = start(config, args.project, sbatch)
        print(f"Session {job_id} is running; run and test now use it.")
        return 0
    if args.session_action == "stop":
        return stop(config, args.project)
    job_id = read_session(config, args.project)
    if job_id is None:
        print("No session.")
        return 1
    state = core.job_state(config, job_id)
    left = core.remote_run(config, f"squeue -h -j {job_id} -o %L").stdout.strip()
    print(f"Session {job_id}: {state}" + (f", {left} left" if left else ""))
    return 0 if state == "RUNNING" else 1

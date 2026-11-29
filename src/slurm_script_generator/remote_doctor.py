"""Check that the setup for running on a cluster works.

``slurm-remote doctor`` reports one line per check: the ssh connection, local
``rsync``, the SLURM tools and the remote directory on the cluster, the modules
and partitions named in the configuration, and the state of the environment
and of a held session.
"""

import re
import shutil

from slurm_script_generator import remote as core

REMOTE_TOOLS = ("sbatch", "srun", "scancel", "squeue", "sacct")


def partitions_of(config: core.RemoteConfig) -> dict[str, str]:
    """Return the partitions named in the profiles and the ``env`` section.

    Returns:
        A map from partition name to where it was named.
    """
    found = {}
    sources = {
        f"profile {name}": p.get("sbatch", "") for name, p in config.profiles.items()
    }
    sources["env"] = config.env.get("sbatch", "")
    for source, options in sources.items():
        for match in re.finditer(r"(?:--partition[= ]|-p )(\S+)", options or ""):
            found.setdefault(match.group(1), source)
    return found


def check(config: core.RemoteConfig, project_dir: str) -> list[tuple[str, str, str]]:
    """Run all checks.

    Args:
        config: The remote configuration.
        project_dir: Local project directory.

    Returns:
        A list of ``(status, name, detail)`` with status ``ok``, ``warn`` or
        ``FAIL``.
    """
    from slurm_script_generator import remote_env, remote_session

    results = []

    def add(status: str, name: str, detail: str = "") -> None:
        results.append((status, name, detail))

    add(
        "ok" if shutil.which("rsync") else "FAIL",
        "local rsync",
        "" if shutil.which("rsync") else "rsync is not installed on this machine",
    )

    reach = core.remote_run(config, "true")
    if reach.returncode != 0:
        add("FAIL", f"ssh {config.host}", reach.stderr.strip())
        return results
    add("ok", f"ssh {config.host}")

    tools = core.remote_run(
        config,
        "for t in "
        + " ".join(REMOTE_TOOLS)
        + "; do command -v $t >/dev/null || echo $t; done",
    )
    missing = tools.stdout.split()
    add(
        "FAIL" if missing else "ok",
        "SLURM tools",
        "missing: " + " ".join(missing) if missing else "",
    )

    target = core.remote_quote(core.project_path(config, project_dir))
    writable = core.remote_run(config, f"mkdir -p {target} && test -w {target}")
    add("ok" if writable.returncode == 0 else "FAIL", "remote directory", target)

    for module in config.env.get("modules", []):
        loaded = core.remote_run(
            config, f"bash -lc 'module load {module}' >/dev/null 2>&1"
        )
        add("ok" if loaded.returncode == 0 else "FAIL", f"module {module}")

    for partition, source in sorted(partitions_of(config).items()):
        info = core.remote_run(config, f"sinfo -h -p {partition}")
        known = info.returncode == 0 and info.stdout.strip()
        add("ok" if known else "FAIL", f"partition {partition}", f"named in {source}")

    if config.env:
        built = remote_env.remote_stamp(config, project_dir)
        if built == remote_env.env_hash(config, project_dir):
            add("ok", "environment", "up to date")
        else:
            add("warn", "environment", "missing or stale; run 'slurm-remote env'")

    session = remote_session.active_session(config, project_dir)
    add("ok", "session", f"job {session} running" if session else "none")
    return results


def cmd_doctor(args, config) -> int:
    """Handle ``slurm-remote doctor``."""
    results = check(config, args.project)
    for status, name, detail in results:
        print(f"{status:>4}  {name}" + (f"  ({detail})" if detail else ""))
    return 1 if any(status == "FAIL" for status, _, _ in results) else 0

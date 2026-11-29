"""Build and use a virtual environment on the cluster.

Configure it with an ``env`` section in ``slurm-remote.json``:

.. code-block:: json

    {
      "env": {
        "modules": ["python-waterboa", "openmpi"],
        "install": "pip install -e '.[test]'",
        "sbatch": "--partition dcgp_fua_dbg --ntasks 1 --time 00:30:00"
      }
    }

The environment lives in ``<remote project>/.venv`` (``path`` changes that) and
is built in a batch job, not on the login node. A stamp file holds a hash of
the lock files (``uv.lock``, ``requirements.txt``, ``pyproject.toml`` ...) and
of the ``env`` section, so it is rebuilt only when dependencies change. Every
``run`` and ``test`` checks the stamp and activates the environment.
"""

import hashlib
import json
import os
import sys

from slurm_script_generator import remote as core

LOCK_FILES = ("uv.lock", "poetry.lock", "requirements.txt", "pyproject.toml")
STAMP = ".slurm-remote-hash"
DEFAULT_SBATCH = "--ntasks 1 --time 00:30:00"
DEFAULT_INSTALL = "pip install -e ."


def env_path(config: core.RemoteConfig, project_dir: str) -> str:
    """Return the directory of the environment on the cluster."""
    path = config.env.get("path", ".venv")
    if path.startswith(("/", "~")):
        return path
    return f"{core.project_path(config, project_dir)}/{path}"


def module_lines(config: core.RemoteConfig) -> list[str]:
    """Return the ``module load`` lines of the environment."""
    return [f"module load {module}" for module in config.env.get("modules", [])]


def activation_lines(config: core.RemoteConfig, project_dir: str) -> list[str]:
    """Return the script lines that activate the environment, or none.

    Args:
        config: The remote configuration.
        project_dir: Local project directory.
    """
    if not config.env:
        return []
    activate = core.remote_quote(f"{env_path(config, project_dir)}/bin/activate")
    return [*module_lines(config), f". {activate}"]


def env_hash(config: core.RemoteConfig, project_dir: str) -> str:
    """Hash the lock files and the ``env`` section.

    Args:
        config: The remote configuration.
        project_dir: Local project directory holding the lock files.

    Returns:
        A hex digest that changes when the environment must be rebuilt.
    """
    digest = hashlib.sha256(json.dumps(config.env, sort_keys=True).encode())
    for name in config.env.get("lock_files", LOCK_FILES):
        path = os.path.join(project_dir, name)
        if os.path.isfile(path):
            digest.update(name.encode())
            with open(path, "rb") as handle:
                digest.update(handle.read())
    return digest.hexdigest()


def build_script(
    config: core.RemoteConfig, project_dir: str, digest: str, rebuild: bool
) -> str:
    """Build the batch script that creates the environment.

    Args:
        config: The remote configuration.
        project_dir: Local project directory.
        digest: The hash to store in the stamp file.
        rebuild: Remove the environment first.

    Returns:
        The text of the batch script.
    """
    target = core.remote_quote(core.project_path(config, project_dir))
    path = core.remote_quote(env_path(config, project_dir))
    pragmas = core.build_pragmas(config.env.get("sbatch", DEFAULT_SBATCH))
    lines = [*module_lines(config), f"cd {target}"]
    if rebuild:
        lines.append(f"rm -rf {path}")
    lines += [
        config.env.get("create", f"python3 -m venv {path}"),
        f". {path}/bin/activate",
        config.env.get("install", DEFAULT_INSTALL),
        f"echo {digest} > {path}/{STAMP}",
    ]
    return core.make_command_script(pragmas, "\n".join(lines), [], config.shebang)


def remote_stamp(config: core.RemoteConfig, project_dir: str) -> str:
    """Return the stamp stored with the environment on the cluster, or ''."""
    path = core.remote_quote(f"{env_path(config, project_dir)}/{STAMP}")
    result = core.remote_run(config, f"cat {path} 2>/dev/null")
    return result.stdout.strip() if result.returncode == 0 else ""


def ensure_env(
    config: core.RemoteConfig, project_dir: str, rebuild: bool = False
) -> bool:
    """Build the environment if it is missing or its dependencies changed.

    The project must already be synced.

    Args:
        config: The remote configuration.
        project_dir: Local project directory.
        rebuild: Build from scratch even if the stamp matches.

    Returns:
        Whether the environment was (re)built.

    Raises:
        RuntimeError: If the build job does not complete.
    """
    if not config.env:
        return False
    if core.DRY_RUN:
        print("Would build the environment if it is stale.", flush=True)
        return False
    digest = env_hash(config, project_dir)
    if not rebuild and remote_stamp(config, project_dir) == digest:
        return False

    print("Building the environment on the cluster ...", flush=True)
    text = build_script(config, project_dir, digest, rebuild)
    job_id = core.submit(config, project_dir, script_text=text, do_sync=False)
    print(f"Submitted environment job {job_id}", flush=True)
    try:
        state = core.wait(config, job_id)
    except KeyboardInterrupt:
        core.cancel(config, job_id)
        raise
    if state.split()[0] != "COMPLETED":
        log = core.job_log_path(config, project_dir, job_id)
        core.run(core.ssh_command(config, f"tail -n 40 {core.remote_quote(log)}"))
        raise RuntimeError(f"Building the environment failed ({state}).")
    return True


def cmd_env(args, config) -> int:
    """Handle ``slurm-remote env``: sync, then build the environment if stale."""
    if not config.env:
        print("No 'env' section in the configuration.", file=sys.stderr)
        return 1
    if core.sync(config, args.project) != 0:
        raise RuntimeError("rsync failed.")
    built = ensure_env(config, args.project, rebuild=args.rebuild)
    if not built and not core.DRY_RUN:
        print("Environment is up to date.")
    return 0

"""Submit a small RunSet to a real SLURM and check what comes back.

Not collected by pytest: it needs ``sbatch``. The workflow ``slurm.yml`` runs
it on a single-node test cluster. Three run directories are submitted as one
job array; the second task fails on its first attempt, so the first
``submit()`` must leave it to be sent again and the second one must finish it.
"""

import sys
import tempfile
import time
from pathlib import Path

from slurm_script_generator import RunSet, SlurmScript


def wait(runs, timeout=300.0):
    """Poll until no run of the set is pending or running."""
    start = time.time()
    while any(run.is_active for run in runs.status()):
        if time.time() - start > timeout:
            sys.exit(f"timed out waiting for the array:\n{runs}")
        time.sleep(3)
    time.sleep(3)  # let the file system and accounting catch up


def main():
    root = Path(tempfile.mkdtemp(dir=Path.cwd())) / "scan"
    directories = [root / name for name in ("first", "second run", "third")]
    for directory in directories:
        directory.mkdir(parents=True)
    script = SlurmScript(
        ntasks=1,
        time="00:05:00",
        custom_commands=[
            # the second task fails once
            'if [ "$SLURM_ARRAY_TASK_ID" = 2 ] && [ ! -f tried ]; then',
            "  touch tried; exit 1",
            "fi",
            "pwd > result.txt",
        ],
    )
    runs = RunSet(
        directories,
        script,
        name="scan",
        is_finished=lambda d: (d / "result.txt").exists(),
    )

    first = runs.submit(throttle=2, verbose=True)
    assert first is not None
    wait(runs)
    print(runs)
    states = runs.status()
    assert [r.is_finished for r in states] == [True, False, True], states
    assert states[1].needs_submit, states[1]
    for directory in (directories[0], directories[2]):
        assert (directory / "result.txt").read_text().strip() == str(directory)
        assert any(directory.glob(f"slurm-{first}_*.out")), list(directory.iterdir())

    second = runs.submit(verbose=True)
    assert second is not None and second != first
    wait(runs)
    print(runs)
    assert all(run.is_finished for run in runs.status())
    assert runs.submit() is None
    print("RunSet on SLURM: ok")


if __name__ == "__main__":
    main()

"""Tests for the run directories submitted as job arrays (runs.py)."""

import json
import os
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from slurm_script_generator import Run, RunSet, SlurmScript
from slurm_script_generator.runs import MARKER, array_spec


def _result(stdout="", returncode=0, stderr=""):
    r = MagicMock()
    r.stdout, r.stderr, r.returncode = stdout, stderr, returncode
    return r


class FakeSlurm:
    """Stand-in for sbatch, sacct, squeue and scancel behind ``subprocess.run``.

    ``sacct`` and ``squeue`` answer with the lines given; ``sbatch`` hands out
    job IDs counting up from 4242 and keeps the scripts it was given.
    """

    def __init__(self, sacct="", squeue="", squeue_returncode=0):
        self.sacct, self.squeue = sacct, squeue
        self.squeue_returncode = squeue_returncode
        self.calls = []
        self.scripts = []
        self.next_job = 4242

    def __call__(self, cmd, **kwargs):
        self.calls.append(cmd)
        if cmd[0] == "sbatch":
            self.scripts.append(Path(cmd[1]).read_text())
            job, self.next_job = self.next_job, self.next_job + 1
            return _result(f"Submitted batch job {job}\n")
        if cmd[0] == "sacct":
            return _result(self.sacct)
        if cmd[0] == "squeue":
            return _result(self.squeue, returncode=self.squeue_returncode)
        if cmd[0] == "scancel":
            return _result()
        raise AssertionError(f"unexpected command {cmd}")

    def programs(self):
        return [c[0] for c in self.calls]


def _patched(fake, available=("sbatch", "sacct", "squeue", "scancel")):
    return (
        patch(
            "shutil.which",
            side_effect=lambda name: f"/usr/bin/{name}" if name in available else None,
        ),
        patch("subprocess.run", side_effect=fake),
    )


@pytest.fixture
def directories(tmp_path):
    dirs = [tmp_path / name for name in ("case_a", "case_b", "case_c", "case_d")]
    for d in dirs:
        d.mkdir()
    return dirs


@pytest.fixture
def script():
    return SlurmScript(
        nodes=1,
        ntasks_per_node=4,
        time="01:00:00",
        custom_commands=["./solver > solver.out"],
    )


def _done(directory):
    return (directory / "done").exists()


# ---------------------------------------------------------------------------
# array_spec
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tasks, throttle, expected",
    [
        ([1], None, "1"),
        ([1, 2, 3], None, "1-3"),
        ([3, 1, 2, 2], None, "1-3"),
        ([1, 2, 3, 7, 9, 10], None, "1-3,7,9-10"),
        ([1, 3, 5], 2, "1,3,5%2"),
        (range(1, 31), 8, "1-30%8"),
    ],
)
def test_array_spec(tasks, throttle, expected):
    assert array_spec(tasks, throttle) == expected


def test_array_spec_rejects_empty_and_bad_throttle():
    with pytest.raises(ValueError):
        array_spec([])
    with pytest.raises(ValueError):
        array_spec([1, 2], throttle=0)


# ---------------------------------------------------------------------------
# construction and the array script
# ---------------------------------------------------------------------------


def test_runset_needs_distinct_directories_and_no_array(directories, script):
    with pytest.raises(ValueError):
        RunSet([], script)
    with pytest.raises(ValueError):
        RunSet([directories[0], directories[0]], script)
    with pytest.raises(ValueError):
        RunSet(directories, SlurmScript(nodes=1, array="1-4"))


def test_runset_defaults(directories, script):
    runs = RunSet(directories, script, name="scan")
    assert len(runs) == 4
    assert runs.root == directories[0].parent
    assert repr(runs) == "RunSet(name='scan', runs=4)"


def test_array_script_adds_array_name_output_and_directories(directories, script):
    runs = RunSet(directories, script, name="scan")
    text = runs.array_script([1, 2, 4], throttle=2).generate_script()
    assert "#SBATCH --array=1-2,4%2" in text
    assert "#SBATCH --job-name=scan" in text
    assert f"#SBATCH --output={directories[0].parent}/scan-%A_%a.out" in text
    for d in directories:  # every directory, so that the task IDs stay fixed
        assert f"  {d}\n" in text
    assert text.index("RUN_DIRECTORIES=(") < text.index("./solver > solver.out")
    assert 'exec > "slurm-${SLURM_ARRAY_JOB_ID}_${SLURM_ARRAY_TASK_ID}.out"' in text
    # the script of the set is not changed
    assert not any(p.arg_varname == "array" for p in script.pragmas)


def test_array_script_keeps_name_and_output_of_the_script(directories):
    script = SlurmScript(nodes=1, job_name="mine", output="logs/%A_%a.out")
    text = RunSet(directories, script, log_to_run_directory=False).array_script()
    text = text.generate_script()
    assert "#SBATCH --job-name=mine" in text
    assert "#SBATCH --output=logs/%A_%a.out" in text
    assert "#SBATCH --array=1-4" in text
    assert "exec >" not in text


def test_array_script_rejects_tasks_out_of_range(directories, script):
    with pytest.raises(ValueError):
        RunSet(directories, script).array_script([0])
    with pytest.raises(ValueError):
        RunSet(directories, script).array_script([5])


def test_array_script_runs_in_the_directory_of_its_task(tmp_path):
    """Execute the generated script with bash, as a task of the array would."""
    dirs = [tmp_path / "plain", tmp_path / "with space"]
    for d in dirs:
        d.mkdir()
    script = SlurmScript(nodes=1, custom_commands=["pwd", "echo ran > result.txt"])
    path = tmp_path / "array.sh"
    RunSet(dirs, script, name="scan").array_script().save(path, include_header=False)
    env = dict(os.environ, SLURM_ARRAY_TASK_ID="2", SLURM_ARRAY_JOB_ID="77")
    subprocess.run(["bash", str(path)], check=True, env=env, cwd=tmp_path)
    assert (dirs[1] / "result.txt").read_text() == "ran\n"
    assert not (dirs[0] / "result.txt").exists()
    assert (dirs[1] / "slurm-77_2.out").read_text().strip() == str(dirs[1])


# ---------------------------------------------------------------------------
# submit
# ---------------------------------------------------------------------------


def test_submit_sends_everything_once(directories, script):
    runs = RunSet(directories, script, name="scan", is_finished=_done)
    fake = FakeSlurm()
    which, run = _patched(fake)
    with which, run:
        assert runs.submit(throttle=2) == 4242
    assert "#SBATCH --array=1-4%2" in fake.scripts[0]
    assert (runs.root / "scan.sh").exists()
    for task, d in enumerate(directories, start=1):
        marker = json.loads((d / MARKER).read_text())
        assert marker["job_id"] == 4242 and marker["task"] == task

    # everything is now in the queue: a second call submits nothing
    fake = FakeSlurm(squeue="4242_[1-4%2]|PENDING\n")
    which, run = _patched(fake)
    with which, run:
        assert runs.submit() is None
    assert "sbatch" not in fake.programs()


def test_submit_resubmits_what_failed_and_only_that(directories, script):
    runs = RunSet(directories, script, name="scan", is_finished=_done)
    which, run = _patched(FakeSlurm())
    with which, run:
        runs.submit()
    (directories[0] / "done").touch()
    fake = FakeSlurm(
        sacct="4242_1|COMPLETED\n4242_2|FAILED\n4242_3|RUNNING\n4242_4|TIMEOUT\n",
        squeue="4242_3|RUNNING\n",
    )
    which, run = _patched(fake)
    with which, run:
        fake.next_job = 5000
        assert runs.submit() == 5000
    assert "--array=2,4 " in fake.scripts[0]
    assert json.loads((directories[1] / MARKER).read_text())["job_id"] == 5000
    assert json.loads((directories[2] / MARKER).read_text())["job_id"] == 4242


def test_submit_without_retry_only_sends_new_runs(directories, script):
    runs = RunSet(directories[:2], script, is_finished=_done)
    which, run = _patched(FakeSlurm())
    with which, run:
        runs.submit()
    more = RunSet(directories, script, is_finished=_done)
    fake = FakeSlurm(sacct="4242_1|FAILED\n4242_2|FAILED\n")
    which, run = _patched(fake)
    with which, run:
        more.submit(retry=False)
    assert "--array=3-4 " in fake.scripts[0]


def test_submit_force_resubmits_finished_but_not_active(directories, script):
    runs = RunSet(directories, script, is_finished=_done)
    which, run = _patched(FakeSlurm())
    with which, run:
        runs.submit()
    (directories[0] / "done").touch()
    fake = FakeSlurm(squeue="4242_2|RUNNING\n4242_[3-4]|PENDING\n")
    which, run = _patched(fake)
    with which, run:
        runs.submit(force=True)
    assert "--array=1 " in fake.scripts[0]


def test_submit_reports_a_failing_sbatch(directories, script):
    runs = RunSet(directories, script)
    with (
        patch("shutil.which", return_value=None),
        patch("subprocess.run", return_value=_result(returncode=1, stderr="no")),
    ):
        with pytest.raises(RuntimeError, match="sbatch failed"):
            runs.submit()
    assert not (directories[0] / MARKER).exists()


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


def test_status_of_a_new_set_asks_nobody(directories, script):
    fake = FakeSlurm()
    which, run = _patched(fake)
    with which, run:
        states = RunSet(directories, script).status()
    assert [r.state for r in states] == ["new"] * 4
    assert [r.task for r in states] == [1, 2, 3, 4]
    assert fake.calls == []


def test_status_combines_callback_accounting_and_queue(directories, script):
    runs = RunSet(directories, script, is_finished=_done)
    which, run = _patched(FakeSlurm())
    with which, run:
        runs.submit()
    (directories[0] / "done").touch()
    fake = FakeSlurm(
        sacct="4242_1|COMPLETED\n4242_2|COMPLETED\n4242_3|OUT_OF_MEMORY\n",
        squeue="4242_4|PENDING\n",
    )
    which, run = _patched(fake)
    with which, run:
        states = runs.status()
        counts = runs.counts()
        table = str(runs)
    # 2 ended as COMPLETED without the run being done: it shows as such
    assert [r.state for r in states] == [
        "finished",
        "COMPLETED",
        "OUT_OF_MEMORY",
        "PENDING",
    ]
    assert [r.needs_submit for r in states] == [False, True, True, False]
    assert states[3].is_active and not states[2].is_active
    assert states[1].job_id == 4242 and states[1].job_task == 2
    assert counts == {"finished": 1, "COMPLETED": 1, "OUT_OF_MEMORY": 1, "PENDING": 1}
    assert "case_c  OUT_OF_MEMORY  4242_3" in table
    assert table.splitlines()[-1].startswith("4 runs: ")


def test_status_without_callback_trusts_completed(directories, script):
    runs = RunSet(directories[:2], script)
    which, run = _patched(FakeSlurm())
    with which, run:
        runs.submit()
    which, run = _patched(FakeSlurm(sacct="4242_1|COMPLETED\n4242_2|FAILED\n"))
    with which, run:
        assert [r.state for r in runs.status()] == ["finished", "FAILED"]


def test_status_ended_when_gone_from_queue_without_accounting(directories, script):
    runs = RunSet(directories[:2], script, is_finished=_done)
    which, run = _patched(FakeSlurm())
    with which, run:
        runs.submit()
    # no sacct on this system; squeue fails because the job is no longer queued
    fake = FakeSlurm(squeue_returncode=1)
    which, run = _patched(fake, available=("sbatch", "squeue"))
    with which, run:
        states = runs.status()
    assert [r.state for r in states] == ["ended", "ended"]
    assert all(r.needs_submit for r in states)


def test_status_unknown_when_slurm_cannot_be_asked(directories, script):
    runs = RunSet(directories[:2], script, is_finished=_done)
    which, run = _patched(FakeSlurm())
    with which, run:
        runs.submit()
    fake = FakeSlurm()
    which, run = _patched(fake, available=())
    with which, run:
        states = runs.status()
        assert runs.submit() is None  # might be queued: not submitted again
    assert [r.state for r in states] == ["unknown", "unknown"]
    assert not any(r.needs_submit for r in states)


def test_status_ignores_a_broken_marker(directories, script):
    (directories[0] / MARKER).write_text("not json")
    (directories[1] / MARKER).write_text('{"job_id": 1}')
    which, run = _patched(FakeSlurm())
    with which, run:
        states = RunSet(directories[:2], script).status()
    assert [r.state for r in states] == ["new", "new"]


def test_run_properties():
    run = Run(directory=Path("x"), task=1)
    assert run.needs_submit and not run.is_active and not run.is_finished
    assert Run(directory=Path("x"), task=1, state="finished").is_finished
    assert not Run(directory=Path("x"), task=1, state="unknown").needs_submit


# ---------------------------------------------------------------------------
# cancel
# ---------------------------------------------------------------------------


def test_cancel_only_touches_active_tasks(directories, script, capsys):
    runs = RunSet(directories, script, is_finished=_done)
    which, run = _patched(FakeSlurm())
    with which, run:
        runs.submit()
    fake = FakeSlurm(
        sacct="4242_1|FAILED\n", squeue="4242_2|RUNNING\n4242_[3-4]|PENDING\n"
    )
    which, run = _patched(fake)
    with which, run:
        assert runs.cancel(verbose=True) == ["4242_2", "4242_3", "4242_4"]
    assert fake.calls[-1] == ["scancel", "4242_2", "4242_3", "4242_4"]
    assert "scancel 4242_2" in capsys.readouterr().out


def test_cancel_with_nothing_active_and_with_a_failing_scancel(directories, script):
    runs = RunSet(directories, script)
    fake = FakeSlurm()
    which, run = _patched(fake)
    with which, run:
        assert runs.cancel() == []
        runs.submit()
    assert "scancel" not in fake.programs()

    def failing(cmd, **kwargs):
        if cmd[0] == "scancel":
            return _result(returncode=1, stderr="denied")
        return _result("4242_[1-4]|PENDING\n")

    with (
        patch("shutil.which", side_effect=lambda name: f"/usr/bin/{name}"),
        patch("subprocess.run", side_effect=failing),
    ):
        with pytest.raises(RuntimeError, match="scancel failed"):
            runs.cancel()

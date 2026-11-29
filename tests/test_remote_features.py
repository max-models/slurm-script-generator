# ruff: noqa: SIM117
"""Tests for the environment, session, test-profile and doctor features."""

import argparse
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from slurm_script_generator import (
    remote,
    remote_doctor,
    remote_env,
    remote_session,
    remote_test,
)
from slurm_script_generator.remote import RemoteConfig


def done(stdout="", returncode=0, stderr=""):
    return SimpleNamespace(stdout=stdout, returncode=returncode, stderr=stderr)


@pytest.fixture(autouse=True)
def no_real_processes(request):
    if request.node.get_closest_marker("real_process"):
        with patch.object(remote, "DRY_RUN", False):
            yield None
        return
    with (
        patch.object(remote.subprocess, "Popen") as popen,
        patch.object(remote, "FOLLOW_GRACE", 0),
        patch.object(remote, "DRY_RUN", False),
    ):
        popen.return_value.wait.return_value = 0
        yield popen


@pytest.fixture
def config():
    return RemoteConfig(
        host="cluster",
        remote_dir="~/work",
        env={"modules": ["py", "mpi"], "install": "pip install -e .[test]"},
        profiles={
            "cpu": {
                "sbatch": "--partition dbg --ntasks 4 --time 00:10:00",
                "command": "pytest -n 4",
                "fetch": ["junit.xml"],
            },
            "mpi": {"sbatch": "--ntasks 2", "command": "mpirun -n 2 pytest"},
        },
        default_profile="cpu",
    )


@pytest.fixture
def project(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n")
    return str(tmp_path)


# ---------------------------------------------------------------------------
# core additions
# ---------------------------------------------------------------------------


def test_shebang_and_pragmas_helpers(config, project):
    text = remote.make_command_script("#SBATCH --nodes=1", "ls", [], "#!/bin/bash -l")
    assert text.startswith("#!/bin/bash -l\n#SBATCH --nodes=1\nset -e\nls")
    pragmas = remote.build_pragmas("--nodes 2 --time 00:05:00")
    assert "#SBATCH --nodes=2" in pragmas and "--time=00:05:00" in pragmas
    assert "--nodes=3" in remote.build_pragmas(["--nodes", "3"])
    lines = remote.setup_lines(config, project)
    assert lines[:2] == ["module load py", "module load mpi"]
    assert lines[2].startswith(". ") and "/.venv/bin/activate" in lines[2]


def test_wait_stop_at(config):
    with patch.object(remote, "job_state", side_effect=["PENDING", "RUNNING"]):
        state = remote.wait(
            config,
            1,
            sleep=lambda _: None,
            report=lambda _: None,
            stop_at=frozenset({"RUNNING"}),
        )
    assert state == "RUNNING"


def test_dry_run_prints_instead_of_running(capsys):
    with patch.object(remote, "DRY_RUN", True):
        result = remote.run(["ssh", "h", "ls"], input_text="abc")
    assert result.stdout == "0\n"
    out = capsys.readouterr().out
    assert "+ ssh h ls" in out and "stdin: 3 bytes" in out


def test_main_dry_run_never_calls_subprocess(tmp_path, capsys):
    argv = ["--dry-run", "--host", "c", "--project", str(tmp_path)]
    with patch.object(remote.subprocess, "run") as run:
        code = remote.main([*argv, "run", "--sbatch", "--nodes 1", "--", "echo", "hi"])
        remote.DRY_RUN = False
    assert code == 0 and not run.called
    assert "rsync" in capsys.readouterr().out


def test_log_follower(config, no_real_processes):
    follower = remote.LogFollower(config, "p", 3)
    assert not follower.started
    with patch.object(remote, "job_log_path", return_value="/l.out"):
        follower.start()
        follower.start()  # only once
    assert no_real_processes.call_count == 1
    assert "tail -n +1 -F /l.out" in no_real_processes.call_args[0][0][-1]
    follower.stop(sleep=lambda _: None)
    no_real_processes.return_value.terminate.assert_called_once()
    remote.LogFollower(config, "p", 3).stop()  # never started: nothing to do


def test_log_follower_dry_run_does_not_start(config, no_real_processes):
    with patch.object(remote, "DRY_RUN", True):
        follower = remote.LogFollower(config, "p", 3)
        follower.start()
    assert not follower.started


def run_job_patches(session=None, state="COMPLETED"):
    return (
        patch.object(remote, "sync", return_value=0),
        patch("slurm_script_generator.remote_env.ensure_env"),
        patch(
            "slurm_script_generator.remote_session.active_session",
            return_value=session,
        ),
        patch.object(remote, "submit", return_value=9),
        patch.object(remote, "job_log_path", return_value="/l.out"),
        patch.object(remote, "run", return_value=done()),
        patch.object(remote, "fetch", return_value=0),
    )


def test_run_job_streams_log_when_running(config, project, no_real_processes):
    states = iter(["PENDING", "RUNNING", "COMPLETED"])
    sync, env, sess, submit, log, run, fetch = run_job_patches()
    with (
        sync,
        env,
        sess,
        submit,
        log,
        run,
        fetch,
        patch.object(remote, "job_state", side_effect=lambda *_: next(states)),
        patch.object(remote.time, "sleep"),
    ):
        code = remote.run_job(config, project, text="#!/bin/bash\n", fetch_paths=["o"])
    assert code == 0
    assert no_real_processes.call_count == 1  # started once, at RUNNING


def test_run_job_without_follow_shows_tail(config, project, no_real_processes):
    sync, env, sess, submit, log, run, fetch = run_job_patches()
    with (
        sync,
        env,
        sess,
        submit,
        log,
        run as run_mock,
        fetch,
        patch.object(remote, "wait", return_value="FAILED"),
    ):
        code = remote.run_job(config, project, "j.sh", follow=False)
    assert code == 1
    assert not no_real_processes.called
    assert "tail -n 50" in run_mock.call_args[0][0][-1]


def test_run_job_catches_fast_job(config, project, no_real_processes):
    sync, env, sess, submit, log, run, fetch = run_job_patches()
    with (
        sync,
        env,
        sess,
        submit,
        log,
        run,
        fetch,
        patch.object(remote, "wait", return_value="COMPLETED"),
    ):
        assert remote.run_job(config, project, text="x") == 0
    assert no_real_processes.call_count == 1  # job ended between two polls


def test_run_job_in_session(config, project):
    sync, env, sess, submit, log, run, _fetch = run_job_patches(session=77)
    with (
        sync,
        env,
        sess,
        submit as submit_mock,
        log,
        run,
        patch.object(remote, "fetch", return_value=0) as fetch_mock,
        patch(
            "slurm_script_generator.remote_session.run_in_session", return_value=3
        ) as in_session,
    ):
        code = remote.run_job(config, project, text="x", fetch_paths=["a"])
    assert code == 3 and not submit_mock.called
    in_session.assert_called_once()
    fetch_mock.assert_called_once()


def test_run_job_ignores_session_for_script_files_and_flag(config, project):
    sync, env, sess, submit, log, run, fetch = run_job_patches(session=77)
    with (
        sync,
        env,
        sess as sess_mock,
        submit,
        log,
        run,
        fetch,
        patch.object(remote, "wait", return_value="COMPLETED"),
    ):
        remote.run_job(config, project, "j.sh", follow=False)
        remote.run_job(config, project, text="x", use_session=False, follow=False)
    assert not sess_mock.called


def test_run_job_rsync_failure(config, project):
    with patch.object(remote, "sync", return_value=1):
        with pytest.raises(RuntimeError, match="rsync"):
            remote.run_job(config, project, "j.sh")


def test_run_job_dry_run_returns_after_submit(config, project):
    sync, env, sess, submit, log, run, fetch = run_job_patches()
    with (
        sync,
        env,
        sess,
        submit,
        log,
        run,
        fetch,
        patch.object(remote, "DRY_RUN", True),
        patch.object(remote, "wait") as wait,
    ):
        assert remote.run_job(config, project, "j.sh") == 0
    assert not wait.called


def test_run_job_ctrl_c_stops_follower(config, project, no_real_processes):
    sync, env, sess, submit, log, run, fetch = run_job_patches()
    states = iter(["RUNNING"])

    def interrupted(config, job_id, on_state=None, **kw):
        on_state("RUNNING")
        raise KeyboardInterrupt

    with (
        sync,
        env,
        sess,
        submit,
        log,
        run,
        fetch,
        patch.object(remote, "wait", side_effect=interrupted),
        patch.object(remote, "cancel") as cancel,
    ):
        assert remote.run_job(config, project, "j.sh") == 130
    cancel.assert_called_once()
    no_real_processes.return_value.terminate.assert_called_once()
    del states


def test_clean(config, tmp_path, capsys):
    base = ["--host", "c", "--project", str(tmp_path)]
    with patch.object(remote, "remote_run", return_value=done()) as rrun:
        assert remote.main([*base, "clean", "--yes"]) == 0
        assert f"rm -rf ~/slurm-remote/{tmp_path.name}" in rrun.call_args[0][1]
        remote.main([*base, "clean", "--yes", "--env"])
        assert rrun.call_args[0][1].endswith(f"{tmp_path.name}/.venv")
    with patch("builtins.input", return_value="n"):
        assert remote.main([*base, "clean"]) == 1
    with (
        patch("builtins.input", return_value="y"),
        patch.object(
            remote, "remote_run", return_value=done(returncode=1, stderr="denied")
        ),
    ):
        assert remote.main([*base, "clean"]) == 1
    assert "denied" in capsys.readouterr().err
    with patch.object(remote, "project_path", return_value="~"):
        assert remote.main([*base, "clean", "--yes"]) == 1  # refuses


# ---------------------------------------------------------------------------
# environment
# ---------------------------------------------------------------------------


def test_env_paths_and_activation(config, project):
    assert remote_env.env_path(config, project).endswith("/.venv")
    config.env["path"] = "/abs/venv"
    assert remote_env.env_path(config, project) == "/abs/venv"
    assert remote_env.activation_lines(RemoteConfig(host="h"), project) == []


def test_env_hash_tracks_lockfiles_and_section(config, project, tmp_path):
    first = remote_env.env_hash(config, project)
    (tmp_path / "uv.lock").write_text("a")
    second = remote_env.env_hash(config, project)
    (tmp_path / "uv.lock").write_text("b")
    third = remote_env.env_hash(config, project)
    config.env["install"] = "other"
    fourth = remote_env.env_hash(config, project)
    assert len({first, second, third, fourth}) == 4


def test_build_script(config, project):
    text = remote_env.build_script(config, project, "abc", rebuild=True)
    assert text.startswith("#!/bin/bash\n#SBATCH")
    assert "module load py" in text and "rm -rf" in text
    assert "python3 -m venv" in text and "pip install -e .[test]" in text
    assert "echo abc >" in text and ".slurm-remote-hash" in text
    assert "rm -rf" not in remote_env.build_script(config, project, "abc", False)


def test_remote_stamp(config, project):
    with patch.object(remote, "remote_run", return_value=done("abc\n")):
        assert remote_env.remote_stamp(config, project) == "abc"
    with patch.object(remote, "remote_run", return_value=done("", 1)):
        assert remote_env.remote_stamp(config, project) == ""


def test_ensure_env_paths(config, project):
    assert remote_env.ensure_env(RemoteConfig(host="h"), project) is False
    with patch.object(remote, "DRY_RUN", True):
        assert remote_env.ensure_env(config, project) is False
    digest = remote_env.env_hash(config, project)
    with patch.object(remote_env, "remote_stamp", return_value=digest):
        with patch.object(remote, "submit") as submit:
            assert remote_env.ensure_env(config, project) is False
        assert not submit.called
        with (
            patch.object(remote, "submit", return_value=4) as submit,
            patch.object(remote, "wait", return_value="COMPLETED"),
        ):
            assert remote_env.ensure_env(config, project, rebuild=True) is True
        assert submit.call_args[1]["do_sync"] is False


def test_ensure_env_failure_and_interrupt(config, project):
    with (
        patch.object(remote_env, "remote_stamp", return_value=""),
        patch.object(remote, "submit", return_value=4),
        patch.object(remote, "wait", return_value="FAILED"),
        patch.object(remote, "job_log_path", return_value="/l"),
        patch.object(remote, "run", return_value=done()) as run,
    ):
        with pytest.raises(RuntimeError, match="FAILED"):
            remote_env.ensure_env(config, project)
        assert "tail -n 40" in run.call_args[0][0][-1]
    with (
        patch.object(remote_env, "remote_stamp", return_value=""),
        patch.object(remote, "submit", return_value=4),
        patch.object(remote, "wait", side_effect=KeyboardInterrupt),
        patch.object(remote, "cancel") as cancel,
    ):
        with pytest.raises(KeyboardInterrupt):
            remote_env.ensure_env(config, project)
    cancel.assert_called_once()


def test_cmd_env(config, project, capsys):
    base = ["--host", "c", "--project", project]
    cfg = tmp_config = None
    del cfg, tmp_config
    ns = argparse.Namespace(project=project, rebuild=False)
    with (
        patch.object(remote, "sync", return_value=0),
        patch.object(remote_env, "ensure_env", return_value=False),
    ):
        assert remote_env.cmd_env(ns, config) == 0
    assert "up to date" in capsys.readouterr().out
    assert remote_env.cmd_env(ns, RemoteConfig(host="h")) == 1
    with patch.object(remote, "sync", return_value=1):
        with pytest.raises(RuntimeError):
            remote_env.cmd_env(ns, config)
    del base


# ---------------------------------------------------------------------------
# session
# ---------------------------------------------------------------------------


def test_session_text_has_time_limit(config):
    text = remote_session.session_text(config, "--nodes 1")
    assert "--time=02:00:00" in text and text.rstrip().endswith("sleep infinity")
    assert "--time=00:10:00" in remote_session.session_text(config, "--time 00:10:00")
    assert text.startswith("#!/bin/bash\n#SBATCH")


def test_read_and_active_session(config, project):
    with patch.object(remote, "remote_run", return_value=done("12\n")):
        assert remote_session.read_session(config, project) == 12
    with patch.object(remote, "remote_run", return_value=done("")):
        assert remote_session.read_session(config, project) is None
        assert remote_session.active_session(config, project) is None
    with (
        patch.object(remote_session, "read_session", return_value=12),
        patch.object(remote, "job_state", return_value="RUNNING"),
    ):
        assert remote_session.active_session(config, project) == 12
    with (
        patch.object(remote_session, "read_session", return_value=12),
        patch.object(remote, "job_state", return_value="COMPLETED"),
    ):
        assert remote_session.active_session(config, project) is None
    with (
        patch.object(remote_session, "read_session", return_value=12),
        patch.object(remote, "job_state", side_effect=RuntimeError("gone")),
    ):
        assert remote_session.active_session(config, project) is None
    with patch.object(remote, "DRY_RUN", True):
        assert remote_session.active_session(config, project) is None


def test_run_in_session_uses_srun(config, project):
    with patch.object(remote, "run", return_value=done(returncode=3)) as run:
        assert remote_session.run_in_session(config, project, 12, "echo\n") == 3
    command = run.call_args[0][0]
    assert "srun --jobid=12 --overlap --whole /bin/bash -s" in command[-1]
    config.shebang = "#!/bin/bash -l"
    with patch.object(remote, "run", return_value=done()) as run:
        remote_session.run_in_session(config, project, 12, "echo\n")
    assert run.call_args[0][0][-1].endswith("/bin/bash -l -s")
    assert run.call_args[1]["input_text"] == "echo\n"


def test_session_start_stop_status(config, project, capsys):
    with (
        patch.object(remote_session, "active_session", return_value=None),
        patch.object(remote, "sync", return_value=0),
        patch.object(remote, "submit", return_value=21),
        patch.object(remote, "wait", return_value="RUNNING"),
        patch.object(remote, "remote_run", return_value=done()) as rrun,
    ):
        assert remote_session.start(config, project, "--nodes 1") == 21
    assert "echo 21 >" in rrun.call_args[0][1]

    with patch.object(remote_session, "active_session", return_value=5):
        with pytest.raises(RuntimeError, match="already running"):
            remote_session.start(config, project, None)
    with (
        patch.object(remote_session, "active_session", return_value=None),
        patch.object(remote, "sync", return_value=1),
    ):
        with pytest.raises(RuntimeError, match="rsync"):
            remote_session.start(config, project, None)
    with (
        patch.object(remote_session, "active_session", return_value=None),
        patch.object(remote, "sync", return_value=0),
        patch.object(remote, "submit", return_value=21),
        patch.object(remote, "wait", return_value="FAILED"),
    ):
        with pytest.raises(RuntimeError, match="ended"):
            remote_session.start(config, project, None)
    with (
        patch.object(remote_session, "active_session", return_value=None),
        patch.object(remote, "sync", return_value=0),
        patch.object(remote, "submit", return_value=21),
        patch.object(remote, "wait", side_effect=KeyboardInterrupt),
        patch.object(remote, "cancel") as cancel,
    ):
        with pytest.raises(KeyboardInterrupt):
            remote_session.start(config, project, None)
    cancel.assert_called_once()
    with (
        patch.object(remote_session, "active_session", return_value=None),
        patch.object(remote, "sync", return_value=0),
        patch.object(remote, "submit", return_value=0),
        patch.object(remote, "DRY_RUN", True),
    ):
        assert remote_session.start(config, project, None) == 0

    with (
        patch.object(remote_session, "read_session", return_value=21),
        patch.object(remote, "cancel", return_value=0) as cancel,
        patch.object(remote, "remote_run", return_value=done()),
    ):
        assert remote_session.stop(config, project) == 0
    cancel.assert_called_once()
    with patch.object(remote_session, "read_session", return_value=None):
        assert remote_session.stop(config, project) == 1
    assert "No session" in capsys.readouterr().err


def test_cmd_session(config, project, capsys):
    def ns(action, **kw):
        values = {"session_action": action, "project": project, "sbatch": None}
        values.update(profile=None)
        values.update(kw)
        return argparse.Namespace(**values)

    with patch.object(remote_session, "start", return_value=5) as start:
        assert (
            remote_session.cmd_session(ns("start", profile="cpu", sbatch="--x"), config)
            == 0
        )
    assert "--partition dbg" in start.call_args[0][2]
    with pytest.raises(ValueError, match="Unknown profile"):
        remote_session.cmd_session(ns("start", profile="nope"), config)
    with patch.object(remote_session, "stop", return_value=0):
        assert remote_session.cmd_session(ns("stop"), config) == 0
    with patch.object(remote_session, "read_session", return_value=None):
        assert remote_session.cmd_session(ns("status"), config) == 1
    with (
        patch.object(remote_session, "read_session", return_value=5),
        patch.object(remote, "job_state", return_value="RUNNING"),
        patch.object(remote, "remote_run", return_value=done("1:10:00\n")),
    ):
        assert remote_session.cmd_session(ns("status"), config) == 0
    assert "1:10:00 left" in capsys.readouterr().out
    with (
        patch.object(remote_session, "read_session", return_value=5),
        patch.object(remote, "job_state", return_value="COMPLETED"),
        patch.object(remote, "remote_run", return_value=done("")),
    ):
        assert remote_session.cmd_session(ns("status"), config) == 1


# ---------------------------------------------------------------------------
# test profiles, shards, watch
# ---------------------------------------------------------------------------


def test_resolve_profile(config):
    assert remote_test.resolve_profile(config, None)[0] == "cpu"
    assert remote_test.resolve_profile(config, "mpi")[0] == "mpi"
    with pytest.raises(ValueError, match="Unknown profile"):
        remote_test.resolve_profile(config, "x")
    config.default_profile = None
    with pytest.raises(ValueError, match="Choose a profile"):
        remote_test.resolve_profile(config, None)
    del config.profiles["mpi"]
    assert remote_test.resolve_profile(config, None)[0] == "cpu"
    assert remote_test.resolve_profile(RemoteConfig(host="h"), None) == ("default", {})


def test_build_test_script(config, project):
    text = remote_test.build_test_script(
        config, project, config.profiles["cpu"], "--time 00:20:00", ["-k", "a b"]
    )
    assert "#SBATCH --time=00:20:00" in text  # extra overrides the profile
    assert "#SBATCH --ntasks=4" in text
    assert "module load py" in text
    assert text.rstrip().endswith("pytest -n 4 -k 'a b'")


def test_build_sharded_script(config, project):
    text = remote_test.build_test_script(
        config, project, config.profiles["cpu"], None, [], shards=3
    )
    assert "#SBATCH --array=0-2" in text
    assert "slurm-remote-%A_%a.out" in text
    assert "SLURM_REMOTE_SHARDS=3" in text
    assert "PYTEST_ADDOPTS" in text and "def pytest_collection_modifyitems" in text
    assert text.rstrip().endswith("pytest -n 4")


def test_shard_plugin_splits_items():
    namespace = {}
    exec(remote_test.SHARD_PLUGIN, namespace)  # noqa: S102
    items = list(range(10))
    config = MagicMock()
    with patch.dict(
        "os.environ", {"SLURM_REMOTE_SHARDS": "3", "SLURM_ARRAY_TASK_ID": "1"}
    ):
        namespace["pytest_collection_modifyitems"](config, items)
    assert items == [1, 4, 7]
    config.hook.pytest_deselected.assert_called_once()


def test_array_states_and_wait(config):
    out = "5_0|COMPLETED\n5_1|RUNNING\n5_[2-3]|PENDING\n"
    with patch.object(remote, "remote_run", return_value=done(out)):
        assert remote_test.array_states(config, 5) == [
            "COMPLETED",
            "RUNNING",
            "PENDING",
        ]
    with patch.object(remote, "remote_run", return_value=done("", 1)):
        with pytest.raises(RuntimeError):
            remote_test.array_states(config, 5)
    replies = [["RUNNING", "PENDING"], ["COMPLETED", "FAILED"]]
    seen, sleeps = [], []
    with patch.object(remote_test, "array_states", side_effect=replies):
        states = remote_test.wait_array(
            config, 5, sleep=sleeps.append, report=seen.append
        )
    assert states == ["COMPLETED", "FAILED"] and sleeps == [15]
    assert len(seen) == 2 and "1 pending" in seen[0]


def sharded_patches():
    return (
        patch.object(remote, "sync", return_value=0),
        patch.object(remote_env, "ensure_env"),
        patch.object(remote, "submit", return_value=8),
        patch.object(remote, "run", return_value=done()),
        patch.object(remote, "fetch", return_value=0),
    )


def test_run_sharded(config, project, capsys):
    sync, env, submit, run, fetch = sharded_patches()
    with (
        sync,
        env,
        submit,
        run as run_mock,
        fetch as fetch_mock,
        patch.object(
            remote_test, "wait_array", return_value=["COMPLETED", "COMPLETED"]
        ),
    ):
        code = remote_test.run_sharded(
            config, project, "x", 2, fetch_paths=["junit.xml"]
        )
    assert code == 0
    assert run_mock.call_count == 2
    assert "slurm-remote-8_1.out" in run_mock.call_args[0][0][-1]
    fetch_mock.assert_called_once()
    assert "2 of 2 shards passed" in capsys.readouterr().out
    sync, env, submit, run, fetch = sharded_patches()
    with (
        sync,
        env,
        submit,
        run,
        fetch,
        patch.object(remote_test, "wait_array", return_value=["COMPLETED", "FAILED"]),
    ):
        assert remote_test.run_sharded(config, project, "x", 2) == 1


def test_run_sharded_interrupt_dry_and_rsync(config, project):
    sync, env, submit, run, fetch = sharded_patches()
    with (
        sync,
        env,
        submit,
        run,
        fetch,
        patch.object(remote_test, "wait_array", side_effect=KeyboardInterrupt),
        patch.object(remote, "cancel") as cancel,
    ):
        assert remote_test.run_sharded(config, project, "x", 2) == 130
    cancel.assert_called_once()
    sync, env, submit, run, fetch = sharded_patches()
    with sync, env, submit, run, fetch, patch.object(remote, "DRY_RUN", True):
        assert remote_test.run_sharded(config, project, "x", 2) == 0
    with patch.object(remote, "sync", return_value=1):
        with pytest.raises(RuntimeError):
            remote_test.run_sharded(config, project, "x", 2)


def test_main_test_command(config, project, tmp_path):
    (tmp_path / "slurm-remote.json").write_text(
        json.dumps(
            {
                "host": "c",
                "profiles": {
                    "cpu": {
                        "sbatch": "--ntasks 2",
                        "command": "pytest",
                        "fetch": ["j.xml"],
                    },
                    "big": {"command": "pytest", "shards": 4},
                },
                "default_profile": "cpu",
            }
        )
    )
    with patch.object(remote, "run_job", return_value=0) as run_job:
        code = remote.main(
            ["--project", project, "test", "--fetch", "x", "--", "-k", "foo"]
        )
    assert code == 0
    text = run_job.call_args[1]["text"]
    assert text.rstrip().endswith("pytest -k foo")
    assert run_job.call_args[1]["fetch_paths"] == ["j.xml", "x"]
    with patch.object(remote_test, "run_sharded", return_value=0) as sharded:
        assert remote.main(["--project", project, "test", "-p", "big"]) == 0
    assert sharded.call_args[0][3] == 4
    with patch.object(remote_test, "run_sharded", return_value=0) as sharded:
        remote.main(["--project", project, "test", "--shards", "2"])
    assert sharded.call_args[0][3] == 2


def test_snapshot_git_and_walk(tmp_path):
    (tmp_path / "a.py").write_text("1")
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "x.py").write_text("1")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.py").write_text("1")
    with patch.object(remote_test.subprocess, "run", side_effect=OSError):
        snap = remote_test.snapshot(str(tmp_path), [".venv"])
    assert set(snap) == {"a.py", "sub/b.py"}
    git = done("a.py\0gone.py\0", 0)
    with patch.object(remote_test.subprocess, "run", return_value=git):
        assert set(remote_test.snapshot(str(tmp_path), [])) == {"a.py"}
    with patch.object(remote_test.subprocess, "run", return_value=done("", 128)):
        assert "a.py" in remote_test.snapshot(str(tmp_path), [".venv"])


def test_watch_loop_runs_on_change(tmp_path, capsys):
    (tmp_path / "a.py").write_text("1")
    calls = []
    changed = iter([False, True])

    def sleep(_):
        if not calls:
            return
        if len(calls) == 1 and next(changed, True):
            (tmp_path / "a.py").write_text("22")

    def action():
        calls.append(1)
        return 0

    with patch.object(remote_test.subprocess, "run", side_effect=OSError):
        code = remote_test.watch_loop(
            action, str(tmp_path), [], sleep=sleep, max_runs=2
        )
    assert code == 0 and len(calls) == 2
    assert "waiting for changes" in capsys.readouterr().out


def test_watch_loop_ctrl_c(tmp_path):
    with patch.object(remote_test.subprocess, "run", side_effect=OSError):
        code = remote_test.watch_loop(
            MagicMock(side_effect=KeyboardInterrupt), str(tmp_path), []
        )
    assert code == 0


def test_cmd_watch(config, project):
    args = argparse.Namespace(project=project, interval=0.1)
    with patch.object(remote_test, "watch_loop", return_value=0) as loop:
        assert remote_test.cmd_watch(args, config) == 0
    assert loop.call_args[1]["interval"] == 0.1


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------


def test_partitions_of(config):
    config.env["sbatch"] = "-p other --ntasks 1"
    found = remote_doctor.partitions_of(config)
    assert found == {"dbg": "profile cpu", "other": "env"}


def fake_remote(replies):
    def remote_run(config, command, input_text=None):
        for key, reply in replies.items():
            if key in command:
                return reply
        return done()

    return remote_run


def test_doctor_all_ok(config, project, capsys):
    digest = remote_env.env_hash(config, project)
    replies = {
        "sinfo": done("dbg up\n"),
        "cat": done(f"{digest}\n"),
    }
    with (
        patch.object(remote_doctor.shutil, "which", return_value="/usr/bin/rsync"),
        patch.object(remote, "remote_run", side_effect=fake_remote(replies)),
        patch.object(remote_session, "read_session", return_value=None),
    ):
        results = remote_doctor.check(config, project)
    assert all(status == "ok" for status, _, _ in results)
    names = [name for _, name, _ in results]
    assert "module py" in names and "partition dbg" in names
    ns = argparse.Namespace(project=project)
    with (
        patch.object(remote_doctor.shutil, "which", return_value="/x"),
        patch.object(remote, "remote_run", side_effect=fake_remote(replies)),
        patch.object(remote_session, "read_session", return_value=None),
    ):
        assert remote_doctor.cmd_doctor(ns, config) == 0
    assert "ssh cluster" in capsys.readouterr().out


def test_doctor_failures(config, project):
    with (
        patch.object(remote_doctor.shutil, "which", return_value=None),
        patch.object(
            remote, "remote_run", return_value=done(returncode=255, stderr="refused")
        ),
    ):
        results = remote_doctor.check(config, project)
    assert [s for s, _, _ in results] == ["FAIL", "FAIL"]
    assert results[1][2] == "refused"

    replies = {
        "command -v": done("sbatch\n"),
        "test -w": done(returncode=1),
        "module load": done(returncode=1),
        "sinfo": done(""),
        "cat": done("old\n"),
    }
    with (
        patch.object(remote_doctor.shutil, "which", return_value="/x"),
        patch.object(remote, "remote_run", side_effect=fake_remote(replies)),
        patch.object(remote_session, "read_session", return_value=3),
        patch.object(remote, "job_state", return_value="RUNNING"),
    ):
        results = remote_doctor.check(config, project)
    by_name = {name: status for status, name, _ in results}
    assert by_name["SLURM tools"] == "FAIL"
    assert by_name["remote directory"] == "FAIL"
    assert by_name["module py"] == "FAIL"
    assert by_name["partition dbg"] == "FAIL"
    assert by_name["environment"] == "warn"
    assert by_name["session"] == "ok"


@pytest.mark.real_process
def test_dry_run_holds_when_run_as_module(tmp_path):
    """`python -m` loads remote.py as __main__; --dry-run must still hold."""
    import os
    import subprocess
    import sys

    env = {**os.environ, "PYTHONPATH": os.path.join(os.getcwd(), "src")}
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "slurm_script_generator.remote",
            "--dry-run",
            "--host",
            "no-such-host.invalid",
            "--project",
            str(tmp_path),
            "run",
            "--sbatch",
            "--nodes 1",
            "--",
            "echo",
            "hi",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "+ rsync" in result.stdout and "+ ssh" in result.stdout
    assert "Could not resolve" not in result.stderr

"""Tests for the `slurm-remote` command."""

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from slurm_script_generator import remote
from slurm_script_generator.remote import RemoteConfig


def done(stdout="", returncode=0, stderr=""):
    return SimpleNamespace(stdout=stdout, returncode=returncode, stderr=stderr)


@pytest.fixture(autouse=True)
def no_real_streams():
    """Never start a real ``tail -F`` over ssh in a test."""
    with (
        patch.object(remote.subprocess, "Popen") as popen,
        patch.object(remote, "FOLLOW_GRACE", 0),
    ):
        popen.return_value.wait.return_value = 0
        yield popen


@pytest.fixture
def config():
    return RemoteConfig(host="cluster", remote_dir="~/work")


def test_load_config_precedence(tmp_path, monkeypatch):
    (tmp_path / "slurm-remote.json").write_text(
        json.dumps({"host": "file", "remote_dir": "/f", "setup": ["module load x"]})
    )
    monkeypatch.delenv("SLURM_REMOTE_HOST", raising=False)
    monkeypatch.delenv("SLURM_REMOTE_DIR", raising=False)
    cfg = remote.load_config(str(tmp_path))
    assert (cfg.host, cfg.remote_dir, cfg.setup) == ("file", "/f", ["module load x"])
    monkeypatch.setenv("SLURM_REMOTE_HOST", "env")
    assert remote.load_config(str(tmp_path)).host == "env"
    assert remote.load_config(str(tmp_path), host="flag").host == "flag"


def test_load_config_requires_host(tmp_path, monkeypatch):
    monkeypatch.delenv("SLURM_REMOTE_HOST", raising=False)
    with pytest.raises(ValueError, match="No host"):
        remote.load_config(str(tmp_path))
    with pytest.raises(ValueError, match="No such config"):
        remote.load_config(str(tmp_path), host="h", config_path="nope.json")


def test_poll_interval_has_minimum():
    assert RemoteConfig(host="h", poll_interval=1).poll_interval == 15


def test_ssh_options_multiplex(config):
    assert "ControlMaster=auto" in remote.ssh_options(config)
    config.multiplex = False
    assert remote.ssh_options(config) == []


def test_project_path_and_quote(config, tmp_path):
    assert remote.project_path(config, str(tmp_path / "repo")) == "~/work/repo"
    assert remote.remote_quote("~/a b") == "~/'a b'"
    assert remote.remote_quote("~") == "~"
    assert remote.remote_quote("/a b") == "'/a b'"


def test_rsync_command_excludes(config):
    cmd = remote.rsync_command(config, "src/", "cluster:dst/", [".venv"], delete=True)
    assert cmd[0] == "rsync" and "--delete" in cmd
    assert cmd[cmd.index("--exclude") + 1] == ".venv"
    assert cmd[-2:] == ["src/", "cluster:dst/"]


def test_parse_job_id():
    assert remote.parse_job_id("1234\n") == 1234
    assert remote.parse_job_id("1234;cluster") == 1234
    with pytest.raises(ValueError):
        remote.parse_job_id("error")


def test_make_command_script():
    text = "#!/bin/bash\n#SBATCH --nodes=1\nsrun ./a\n"
    out = remote.make_command_script(text, "pytest -x", ["module load py"])
    assert out == (
        "#!/bin/bash\n#SBATCH --nodes=1\nset -e\nmodule load py\npytest -x\n"
    )


def test_sync_runs_mkdir_then_rsync(config, tmp_path):
    with (
        patch.object(remote, "run", return_value=done()) as run,
        patch.object(remote, "remote_run", return_value=done()) as rrun,
    ):
        assert remote.sync(config, str(tmp_path)) == 0
    assert "mkdir -p" in rrun.call_args[0][1]
    assert run.call_args[0][0][0] == "rsync"


def test_sync_stops_when_mkdir_fails(config, tmp_path):
    with (
        patch.object(remote, "remote_run", return_value=done(returncode=1)),
        patch.object(remote, "run") as run,
    ):
        assert remote.sync(config, str(tmp_path)) == 1
    run.assert_not_called()


def test_submit_returns_job_id(config, tmp_path):
    with (
        patch.object(remote, "sync", return_value=0),
        patch.object(remote, "remote_run", return_value=done("42\n")) as rrun,
    ):
        assert remote.submit(config, str(tmp_path), "job.sh") == 42
    assert "sbatch --parsable job.sh" in rrun.call_args[0][1]


def test_submit_failures(config, tmp_path):
    with (
        patch.object(remote, "sync", return_value=1),
        pytest.raises(RuntimeError, match="rsync"),
    ):
        remote.submit(config, str(tmp_path), "job.sh")
    with (
        patch.object(remote, "sync", return_value=0),
        patch.object(
            remote, "remote_run", return_value=done(returncode=1, stderr="bad")
        ),
        pytest.raises(RuntimeError, match="bad"),
    ):
        remote.submit(config, str(tmp_path), "job.sh")


def test_job_state_falls_back_to_sacct(config):
    replies = [done("", 0), done("COMPLETED+\n")]
    with patch.object(remote, "remote_run", side_effect=replies):
        assert remote.job_state(config, 1) == "COMPLETED"
    with (
        patch.object(remote, "remote_run", side_effect=[done("", 1), done("", 1)]),
        pytest.raises(RuntimeError),
    ):
        remote.job_state(config, 1)


def test_job_log_path(config, tmp_path):
    out = done("JobId=5 StdOut=/home/me/slurm-5.out Foo=1")
    with patch.object(remote, "remote_run", return_value=out):
        assert remote.job_log_path(config, str(tmp_path), 5) == "/home/me/slurm-5.out"
    with patch.object(remote, "remote_run", return_value=done("")):
        path = remote.job_log_path(config, str(tmp_path), 5)
    assert path.endswith("slurm-5.out")


def test_wait_polls_until_final(config):
    sleeps, seen = [], []
    with patch.object(
        remote, "job_state", side_effect=["PENDING", "RUNNING", "RUNNING", "COMPLETED"]
    ):
        state = remote.wait(config, 1, sleep=sleeps.append, report=seen.append)
    assert state == "COMPLETED"
    assert sleeps == [15, 15, 15]
    assert len(seen) == 3


def test_fetch_relative_and_absolute(config, tmp_path):
    with patch.object(remote, "run", return_value=done()) as run:
        assert remote.fetch(config, str(tmp_path), ["out/a.txt"]) == 0
        first = run.call_args[0][0]
        assert "--relative" in first
        assert f"cluster:~/work/{tmp_path.name}/./out/a.txt" in first
        remote.fetch(config, str(tmp_path), ["/abs/x.out"], remote_absolute=True)
        assert "cluster:/abs/x.out" in run.call_args[0][0]


def test_main_sync_and_errors(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("SLURM_REMOTE_HOST", raising=False)
    assert remote.main(["--project", str(tmp_path), "sync"]) == 1
    assert "No host" in capsys.readouterr().err
    with patch.object(remote, "sync", return_value=0) as sync:
        assert remote.main(["--host", "c", "--project", str(tmp_path), "sync"]) == 0
    sync.assert_called_once()


def test_main_submit_prints_job_id(tmp_path, capsys):
    with patch.object(remote, "submit", return_value=7):
        code = remote.main(
            ["--host", "c", "--project", str(tmp_path), "submit", "j.sh"]
        )
    assert code == 0 and capsys.readouterr().out.strip() == "7"


def test_main_status_logs(tmp_path, capsys):
    base = ["--host", "c", "--project", str(tmp_path)]
    with patch.object(remote, "job_state", return_value="RUNNING"):
        assert remote.main([*base, "status", "3"]) == 0
    assert "RUNNING" in capsys.readouterr().out
    with (
        patch.object(remote, "job_log_path", return_value="/l.out"),
        patch.object(remote, "run", return_value=done()) as run,
    ):
        assert remote.main([*base, "logs", "3", "-f"]) == 0
    assert "tail -n 50 -F /l.out" in run.call_args[0][0][-1]


def test_main_fetch(tmp_path):
    with patch.object(remote, "fetch", return_value=0) as fetch:
        code = remote.main(
            ["--host", "c", "--project", str(tmp_path), "fetch", "a", "b"]
        )
    assert code == 0 and fetch.call_args[0][2] == ["a", "b"]


@pytest.mark.parametrize("state,code", [("COMPLETED", 0), ("FAILED", 1)])
def test_main_run_with_command(tmp_path, state, code):
    (tmp_path / "job.sh").write_text("#!/bin/bash\n#SBATCH --nodes=2\nsrun x\n")
    with (
        patch.object(remote, "submit", return_value=9) as submit,
        patch.object(remote, "wait", return_value=state),
        patch.object(remote, "job_log_path", return_value="/l.out"),
        patch.object(remote, "run", return_value=done()),
        patch.object(remote, "fetch", return_value=0) as fetch,
    ):
        result = remote.main(
            [
                "--host",
                "c",
                "--project",
                str(tmp_path),
                "run",
                "job.sh",
                "--fetch",
                "out",
                "--",
                "pytest",
                "-x",
            ]
        )
    assert result == code
    assert submit.call_args[0][2] is None
    text = submit.call_args[1]["script_text"]
    assert "#SBATCH --nodes=2" in text and "pytest -x" in text
    assert "srun x" not in text
    assert not (tmp_path / ".slurm-remote-run.sh").exists()
    fetch.assert_called_once()


def test_run_inline_resources_without_script(tmp_path):
    with (
        patch.object(remote, "submit", return_value=9) as submit,
        patch.object(remote, "wait", return_value="COMPLETED"),
        patch.object(remote, "job_log_path", return_value="/l.out"),
        patch.object(remote, "run", return_value=done()),
    ):
        code = remote.main(
            [
                "--host",
                "c",
                "--project",
                str(tmp_path),
                "run",
                "--sbatch",
                "--nodes 1 --time 00:10:00",
                "--",
                "echo",
                "hi there",
            ]
        )
    assert code == 0
    text = submit.call_args[1]["script_text"]
    assert "#SBATCH --nodes=1" in text and "#SBATCH --time=00:10:00" in text
    assert "echo 'hi there'" in text


def test_run_sbatch_options_extend_script(tmp_path):
    (tmp_path / "job.sh").write_text("#!/bin/bash\n#SBATCH --nodes=2\nsrun x\n")
    with (
        patch.object(remote, "submit", return_value=9) as submit,
        patch.object(remote, "wait", return_value="COMPLETED"),
        patch.object(remote, "job_log_path", return_value="/l.out"),
        patch.object(remote, "run", return_value=done()),
    ):
        remote.main(
            [
                "--host",
                "c",
                "--project",
                str(tmp_path),
                "run",
                "job.sh",
                "--sbatch",
                "--time 00:05:00",
            ]
        )
    text = submit.call_args[1]["script_text"]
    assert "--nodes=2" in text and "--time=00:05:00" in text and "srun x" in text


def test_run_needs_something_to_run(tmp_path, capsys):
    assert remote.main(["--host", "c", "--project", str(tmp_path), "run"]) == 1
    assert "Give a script" in capsys.readouterr().err


@pytest.mark.parametrize("no_cancel", [False, True])
def test_run_ctrl_c_cancels_job(tmp_path, no_cancel):
    flags = ["--no-cancel"] if no_cancel else []
    with (
        patch.object(remote, "sync", return_value=0),
        patch("slurm_script_generator.remote_env.ensure_env"),
        patch("slurm_script_generator.remote_session.active_session", return_value=None),
        patch.object(remote, "submit", return_value=9),
        patch.object(remote, "wait", side_effect=KeyboardInterrupt),
        patch.object(remote, "cancel", return_value=0) as cancel,
    ):
        code = remote.main(
            ["--host", "c", "--project", str(tmp_path), "run", "j.sh", *flags]
        )
    assert code == 130
    assert cancel.called is not no_cancel


def test_cancel(config, capsys):
    with patch.object(remote, "remote_run", return_value=done()) as rrun:
        assert remote.cancel(config, 5) == 0
    assert rrun.call_args[0][1] == "scancel 5"
    with patch.object(
        remote, "remote_run", return_value=done(returncode=1, stderr="nope")
    ):
        assert remote.cancel(config, 5) == 1
    assert "nope" in capsys.readouterr().err


def test_main_cancel(tmp_path):
    with patch.object(remote, "cancel", return_value=0) as cancel:
        code = remote.main(["--host", "c", "--project", str(tmp_path), "cancel", "4"])
    assert code == 0 and cancel.call_args[0][1] == 4


def test_submit_script_text_goes_through_stdin(config, tmp_path):
    with (
        patch.object(remote, "sync", return_value=0),
        patch.object(remote, "remote_run", return_value=done("8\n")) as rrun,
    ):
        job = remote.submit(config, str(tmp_path), script_text="#!/bin/bash\n")
    assert job == 8
    assert rrun.call_args[0][1].endswith("&& sbatch --parsable")
    assert rrun.call_args[1]["input_text"] == "#!/bin/bash\n"
    with pytest.raises(ValueError), patch.object(remote, "sync", return_value=0):
        remote.submit(config, str(tmp_path))


def test_rsync_gitignore_filter(config):
    plain = remote.rsync_command(config, "a/", "h:b/", [])
    assert "--filter" not in plain
    cmd = remote.rsync_command(config, "a/", "h:b/", [], gitignore=True)
    assert cmd[cmd.index("--filter") + 1] == ":- .gitignore"


def test_sync_uses_gitignore_setting(config, tmp_path):
    for flag in (True, False):
        config.use_gitignore = flag
        with (
            patch.object(remote, "run", return_value=done()) as run,
            patch.object(remote, "remote_run", return_value=done()),
        ):
            remote.sync(config, str(tmp_path))
        assert ("--filter" in run.call_args[0][0]) is flag


def test_main_run_without_command_uses_script(tmp_path):
    with (
        patch.object(remote, "submit", return_value=9) as submit,
        patch.object(remote, "wait", return_value="COMPLETED"),
        patch.object(remote, "job_log_path", return_value="/l.out"),
        patch.object(remote, "run", return_value=done()),
    ):
        code = remote.main(["--host", "c", "--project", str(tmp_path), "run", "job.sh"])
    assert code == 0 and submit.call_args[0][2] == "job.sh"
    assert submit.call_args[1]["script_text"] is None

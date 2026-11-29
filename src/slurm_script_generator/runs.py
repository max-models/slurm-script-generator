"""Run directories submitted as job arrays.

A parameter scan or a campaign is a set of directories, one per run, that all
ask for the same resources and run the same commands. :class:`RunSet` submits
such a set as one SLURM job array, records in each directory which task of
which job it was given to, and reports where every run stands: finished,
running, pending, failed, or not submitted yet. Submitting again only sends
what is neither finished nor in the queue, so a failed or timed-out run goes
back with the same call that started the set.
"""

import json
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Union

from slurm_script_generator.slurm_script import SlurmScript
from slurm_script_generator.squeue import task_states

#: File written into a run directory when it is submitted.
MARKER = "slurm_run.json"

#: Task states (long names, as ``sacct`` and ``squeue %T`` print them) that
#: mean the task is still in the queue.
ACTIVE_TASK_STATES = {
    "CONFIGURING",
    "COMPLETING",
    "PENDING",
    "REQUEUED",
    "REQUEUE_FED",
    "REQUEUE_HOLD",
    "RESIZING",
    "RESV_DEL_HOLD",
    "RUNNING",
    "SIGNALING",
    "STAGE_OUT",
    "STOPPED",
    "SUSPENDED",
}


def array_spec(tasks: Iterable[int], throttle: Optional[int] = None) -> str:
    """Write task IDs as an ``--array`` specification.

    Consecutive IDs become ranges, and *throttle* limits how many tasks run at
    the same time.

    Parameters
    ----------
    tasks : iterable of int
        The task IDs.
    throttle : int, optional
        Maximum number of tasks running at once (the ``%N`` suffix).

    Returns
    -------
    str
        For example ``'1-3,7,9-10%4'``.

    Raises
    ------
    ValueError
        If there are no tasks, or the throttle is not positive.

    Examples
    --------
    >>> array_spec([1, 2, 3, 7, 9, 10], throttle=4)
    '1-3,7,9-10%4'
    """
    ids = sorted(set(tasks))
    if not ids:
        raise ValueError("an array needs at least one task")
    if throttle is not None and throttle < 1:
        raise ValueError("the throttle must be at least 1")
    parts = []
    start = previous = ids[0]
    for task in ids[1:] + [None]:
        if task is not None and task == previous + 1:
            previous = task
            continue
        parts.append(str(start) if start == previous else f"{start}-{previous}")
        if task is not None:
            start = previous = task
    spec = ",".join(parts)
    return f"{spec}%{throttle}" if throttle else spec


@dataclass
class Run:
    """One run directory of a :class:`RunSet` and where it stands.

    Attributes
    ----------
    directory : pathlib.Path
        The run directory.
    task : int
        Its position in the set, counted from 1: the array task ID it is
        submitted as.
    state : str
        ``'finished'``, ``'new'`` (never submitted), a SLURM state in capitals
        (``'PENDING'``, ``'RUNNING'``, ``'FAILED'``, ``'TIMEOUT'``, ...),
        ``'ended'`` (it has left the queue and accounting does not say how), or
        ``'unknown'`` (submitted, and neither ``sacct`` nor ``squeue`` is
        available to ask).
    job_id : int, optional
        The array job it was last submitted with.
    job_task : int, optional
        The task ID it had in that job.
    """

    directory: Path
    task: int
    state: str = "new"
    job_id: Optional[int] = None
    job_task: Optional[int] = None

    @property
    def is_finished(self) -> bool:
        """True if the run is done."""
        return self.state == "finished"

    @property
    def is_active(self) -> bool:
        """True if the run is pending or running in the queue."""
        return self.state in ACTIVE_TASK_STATES

    @property
    def needs_submit(self) -> bool:
        """True if the run is neither finished nor in the queue.

        A run in the state ``'unknown'`` does not count: it may be in the
        queue, and submitting it again could run it twice.
        """
        return not (self.is_finished or self.is_active or self.state == "unknown")


class RunSet:
    """Run directories with one resource request, submitted as a job array.

    Parameters
    ----------
    directories : iterable of str or pathlib.Path
        The run directories. Their order fixes the array task ID of each
        (counted from 1), so keep it the same between calls.
    script : SlurmScript
        The resource request, the modules and the commands of one run. The
        commands are executed inside the run directory. It must not set
        ``--array``.
    name : str
        Name of the set: the job name unless the script has one, and the stem
        of the array script and of the output files of SLURM.
    root : str or pathlib.Path, optional
        Where the array script and the output files of SLURM go. Defaults to
        the parent of the first run directory.
    is_finished : callable, optional
        ``is_finished(directory) -> bool``: whether a run is done, judged from
        what it wrote. Without it a run is finished when SLURM reports its
        task as ``COMPLETED``, which needs accounting.
    log_to_run_directory : bool
        Send the output of the commands to
        ``slurm-<job>_<task>.out`` in the run directory (the default) instead
        of the output file of SLURM under *root*.

    Examples
    --------
    >>> script = SlurmScript(
    ...     nodes=1, ntasks_per_node=32, time="12:00:00",
    ...     custom_commands=["srun ./solver -i input.nml > solver.out"],
    ... )
    >>> runs = RunSet(sorted(Path("scan").glob("case_*")), script, name="scan")
    >>> runs.submit(throttle=8)  # doctest: +SKIP
    4242
    >>> print(runs)  # doctest: +SKIP
    """

    def __init__(
        self,
        directories: Iterable[Union[str, Path]],
        script: SlurmScript,
        name: str = "runs",
        root: Optional[Union[str, Path]] = None,
        is_finished: Optional[Callable[[Path], bool]] = None,
        log_to_run_directory: bool = True,
    ) -> None:
        self.directories = [Path(d).resolve() for d in directories]
        if not self.directories:
            raise ValueError("a RunSet needs at least one run directory")
        if len(set(self.directories)) != len(self.directories):
            raise ValueError("a run directory is listed more than once")
        if any(p.arg_varname == "array" for p in script.pragmas):
            raise ValueError("the script of a RunSet must not set --array itself")
        self.script = script
        self.name = name
        self.root = Path(root).resolve() if root else self.directories[0].parent
        self.is_finished = is_finished
        self.log_to_run_directory = log_to_run_directory

    # -- the array script ----------------------------------------------------------

    def array_script(
        self, tasks: Optional[Iterable[int]] = None, throttle: Optional[int] = None
    ) -> SlurmScript:
        """Return the script that runs the given tasks as a job array.

        It is the script of the set with ``--array`` added, a job name and an
        output file unless the script has them, and in front of the commands
        the list of all run directories and a ``cd`` into the one of the task.
        The list is part of the script, which SLURM copies when the job is
        submitted, so a task that starts later still finds its directory even
        if the set has changed in the meantime.

        Parameters
        ----------
        tasks : iterable of int, optional
            Task IDs to run. Defaults to all.
        throttle : int, optional
            Maximum number of tasks running at once.

        Returns
        -------
        SlurmScript
            The array script.
        """
        if tasks is None:
            tasks = range(1, len(self.directories) + 1)
        tasks = list(tasks)
        if any(t < 1 or t > len(self.directories) for t in tasks):
            raise ValueError(f"task IDs run from 1 to {len(self.directories)}")
        data = self.script.to_dict()
        pragmas = dict(data["pragmas"])
        pragmas["array"] = array_spec(tasks, throttle)
        pragmas.setdefault("job_name", self.name)
        pragmas.setdefault("output", str(self.root / f"{self.name}-%A_%a.out"))
        commands = ["RUN_DIRECTORIES=("]
        commands += [f"  {shlex.quote(str(d))}" for d in self.directories]
        commands += [
            ")",
            'cd "${RUN_DIRECTORIES[$((SLURM_ARRAY_TASK_ID - 1))]}" || exit 1',
        ]
        if self.log_to_run_directory:
            commands.append(
                'exec > "slurm-${SLURM_ARRAY_JOB_ID}_${SLURM_ARRAY_TASK_ID}.out" 2>&1'
            )
        return SlurmScript.from_dict(
            {
                "pragmas": pragmas,
                "modules": list(data["modules"]),
                "custom_commands": commands + list(data["custom_commands"]),
            }
        )

    # -- where the runs stand ------------------------------------------------------

    @staticmethod
    def _marker(directory: Path) -> Optional[Dict[str, int]]:
        """What :meth:`submit` recorded in a run directory, or None."""
        try:
            data = json.loads((directory / MARKER).read_text())
            return {"job_id": int(data["job_id"]), "task": int(data["task"])}
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def status(self) -> List[Run]:
        """Return every run of the set with its current state.

        One ``sacct`` and one ``squeue`` call are made for all the jobs the
        runs were submitted with (see :func:`~slurm_script_generator.squeue.task_states`).

        Returns
        -------
        list of Run
            In the order of the directories.
        """
        markers = [self._marker(d) for d in self.directories]
        finished = [
            bool(self.is_finished(d)) if self.is_finished else False
            for d in self.directories
        ]
        job_ids = sorted(
            {m["job_id"] for m, done in zip(markers, finished) if m and not done}
        )
        states = task_states(job_ids) if job_ids else {}
        can_ask = bool(shutil.which("squeue") or shutil.which("sacct"))
        runs = []
        for task, (directory, marker, done) in enumerate(
            zip(self.directories, markers, finished), start=1
        ):
            run = Run(directory=directory, task=task)
            if marker:
                run.job_id, run.job_task = marker["job_id"], marker["task"]
            if done:
                run.state = "finished"
            elif marker:
                state = states.get(marker["job_id"], {}).get(marker["task"])
                if state is None:
                    run.state = "ended" if can_ask else "unknown"
                elif state == "COMPLETED" and self.is_finished is None:
                    run.state = "finished"
                else:
                    run.state = state
            runs.append(run)
        return runs

    def counts(self) -> Dict[str, int]:
        """Return how many runs are in each state.

        Returns
        -------
        dict of str -> int
            For example ``{'finished': 12, 'RUNNING': 8, 'PENDING': 10}``.
        """
        counts: Dict[str, int] = {}
        for run in self.status():
            counts[run.state] = counts.get(run.state, 0) + 1
        return counts

    # -- submitting and cancelling -------------------------------------------------

    def submit(
        self,
        throttle: Optional[int] = None,
        retry: bool = True,
        force: bool = False,
        verbose: bool = False,
    ) -> Optional[int]:
        """Submit, as one job array, the runs that need it.

        These are the runs that were never submitted and, with *retry*, those
        that left the queue without finishing (failed, timed out, cancelled).
        Runs that are finished, pending or running are left alone, so calling
        this twice submits nothing the second time. The array script is
        written to ``<root>/<name>.sh``, and each submitted run directory
        gets a file ``slurm_run.json`` with the job and task ID.

        Parameters
        ----------
        throttle : int, optional
            Maximum number of tasks running at once.
        retry : bool
            Also submit runs that ended without finishing. Defaults to True.
        force : bool
            Submit every run that is not pending or running, finished ones and
            those in an unknown state included.
        verbose : bool
            Print what ``sbatch`` answers.

        Returns
        -------
        int or None
            The ID of the array job, or None if there was nothing to submit.

        Raises
        ------
        ValueError
            If the script holds a combination of pragmas ``sbatch`` rejects.
        RuntimeError
            If ``sbatch`` fails.
        """
        runs = self.status()
        if force:
            chosen = [r for r in runs if not r.is_active]
        elif retry:
            chosen = [r for r in runs if r.needs_submit]
        else:
            chosen = [r for r in runs if r.state == "new"]
        if not chosen:
            return None
        self.root.mkdir(parents=True, exist_ok=True)
        script = self.array_script([r.task for r in chosen], throttle)
        job_id = script.submit_job(str(self.root / f"{self.name}.sh"), verbose=verbose)
        stamp = datetime.now().isoformat(timespec="seconds")
        for run in chosen:
            (run.directory / MARKER).write_text(
                json.dumps({"job_id": job_id, "task": run.task, "submitted": stamp})
                + "\n"
            )
        return job_id

    def cancel(self, verbose: bool = False) -> List[str]:
        """Cancel the runs of the set that are pending or running.

        Parameters
        ----------
        verbose : bool
            Print the ``scancel`` command.

        Returns
        -------
        list of str
            The tasks that were cancelled, as ``<job>_<task>``.

        Raises
        ------
        RuntimeError
            If ``scancel`` fails.
        """
        tasks = [f"{r.job_id}_{r.job_task}" for r in self.status() if r.is_active]
        if not tasks:
            return []
        if verbose:
            print("scancel " + " ".join(tasks))
        result = subprocess.run(["scancel", *tasks], capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(f"scancel failed: {result.stderr.strip()}")
        return tasks

    # -- display -------------------------------------------------------------------

    def __len__(self) -> int:
        return len(self.directories)

    def __repr__(self) -> str:
        return f"RunSet(name={self.name!r}, runs={len(self.directories)})"

    def __str__(self) -> str:
        runs = self.status()
        width = max(len(r.directory.name) for r in runs)
        lines = [f"{'task':>4}  {'run':<{width}}  {'state':<12}  job"]
        for r in runs:
            job = f"{r.job_id}_{r.job_task}" if r.job_id is not None else "-"
            lines.append(
                f"{r.task:>4}  {r.directory.name:<{width}}  {r.state:<12}  {job}"
            )
        counts: Dict[str, int] = {}
        for r in runs:
            counts[r.state] = counts.get(r.state, 0) + 1
        summary = ", ".join(f"{n} {state}" for state, n in sorted(counts.items()))
        lines.append(f"{len(runs)} runs: {summary}")
        return "\n".join(lines)

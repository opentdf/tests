"""Resource measurement for a single SDK CLI invocation.

Measures wall-clock time, CPU time, and peak resident memory for one child
process and everything it spawns. The SDK CLIs are bash shims that exec a Go
binary, a JVM, or node, so "everything it spawns" is the interesting part.

Why ``os.wait4`` rather than ``resource.getrusage``
---------------------------------------------------
``resource.getrusage(RUSAGE_CHILDREN)`` reports a *process-lifetime* high-water
mark for ``ru_maxrss``. Subtracting successive readings does not give the peak
of the most recent child -- once one big child has run, every later delta reads
zero. ``os.wait4`` returns rusage for the specific child being reaped, which is
what we actually want.

The kernel folds a child's reaped descendants into its rusage, so the shim's
``java``/``node``/``otdfctl`` grandchild is included: CPU times sum and
``ru_maxrss`` takes the maximum. Both are the right aggregation here.

Why the command is not spawned from this process
------------------------------------------------
A forked child inherits the parent's resident-set accounting on Linux, and
exec does not clear it, so ``ru_maxrss`` would report the *measuring* process's
memory whenever the measured command uses less. Everything therefore goes
through :mod:`perf._launcher`, which holds nothing and forks the real command
itself. That module's docstring has the measurements behind this.
"""

from __future__ import annotations

import math
import os
import subprocess
import sys
import tempfile
import threading
from collections.abc import Sequence
from dataclasses import dataclass, fields
from pathlib import Path
from typing import IO, Any

#: ``ru_maxrss`` is kilobytes on Linux and bytes on macOS. There is no portable
#: way to ask, so branch on the platform.
_RSS_SCALE = 1 if sys.platform == "darwin" else 1024

#: How much of a failing child's stderr to keep for the error message.
_STDERR_TAIL_BYTES = 4000

_LAUNCHER = Path(__file__).with_name("_launcher.py")

#: Default per-invocation wall-clock ceiling when no payload size is given.
DEFAULT_TIMEOUT_S = 600.0

#: Cold CLI startup allowance: JVM boot, npx resolution, OIDC and KAS key fetch.
STARTUP_TIMEOUT_S = 120.0

#: Minimum sustained throughput expected once startup finishes (5 MiB/s).
MIN_THROUGHPUT_BYTES_PER_S = 5 * 2**20

#: Grace period on top of the launcher's own timeout, before this process
#: gives up on it. Only reachable if the launcher itself wedges.
LAUNCHER_GRACE_S = 30.0

#: How long the launcher gets to kill the CLI's group after SIGTERM.
TERM_GRACE_S = 10.0


def validate_timeout(timeout_s: float, name: str = "timeout_s") -> float:
    """Require a positive, finite timeout: ``0`` disarms ``setitimer`` and ``inf`` disables the guard."""
    if not math.isfinite(timeout_s) or timeout_s <= 0.0:
        raise ValueError(f"{name} must be a positive, finite number, got {timeout_s}")
    return float(timeout_s)


def timeout_for_size(n_bytes: int) -> float:
    """Per-invocation wall-clock ceiling for ``n_bytes`` of payload.

    Covers cold CLI startup plus sustained work at
    :data:`MIN_THROUGHPUT_BYTES_PER_S`, so small runs fail within ~2m while
    2.1 GiB gets ~9m and 100 GiB+ scales without caller-supplied magic numbers.
    """
    if n_bytes < 0:
        raise ValueError(f"n_bytes must be non-negative, got {n_bytes}")
    return STARTUP_TIMEOUT_S + n_bytes / MIN_THROUGHPUT_BYTES_PER_S


class MeasurementError(RuntimeError):
    """A measured invocation failed, timed out, or could not be measured.

    Benchmarking an operation that does not succeed is worse than not
    benchmarking it: a build that errors out early looks fast.
    """


@dataclass(frozen=True, slots=True)
class Sample:
    """Resource usage of one CLI invocation."""

    #: Wall-clock duration including fork/exec, which is part of the real cost.
    wall_ns: int
    #: User + system CPU seconds, summed over the process tree.
    cpu_s: float
    #: Peak resident set size in bytes, maximum over the process tree.
    max_rss_bytes: int
    exit_code: int
    #: RSS of the launcher at fork time. A child cannot be measured below the
    #: memory of whatever forked it, so a reading at this value is censored
    #: rather than small. Reported so that fact is visible.
    rss_floor_bytes: int = 0

    @property
    def rss_is_floored(self) -> bool:
        """Whether peak RSS is indistinguishable from the measurement floor."""
        return self.rss_floor_bytes > 0 and self.max_rss_bytes <= self.rss_floor_bytes

    @property
    def wall_s(self) -> float:
        return self.wall_ns / 1e9

    def metric(self, name: str) -> float:
        """Return a metric by name, for generic iteration over metric sets."""
        match name:
            case "wall":
                return float(self.wall_ns)
            case "cpu":
                return self.cpu_s
            case "rss":
                return float(self.max_rss_bytes)
            case _:
                raise KeyError(f"unknown metric {name!r}")


#: Metrics a :class:`Sample` can report, in display order.
METRICS: tuple[str, ...] = ("wall", "cpu", "rss")

#: Human-facing labels and units, keyed by metric name.
METRIC_LABELS: dict[str, tuple[str, str]] = {
    "wall": ("wall clock", "ms"),
    "cpu": ("cpu time", "s"),
    "rss": ("peak rss", "MiB"),
}


def format_metric(name: str, value: float) -> str:
    """Render a raw metric value in its display unit."""
    match name:
        case "wall":
            return f"{value / 1e6:.1f} ms"
        case "cpu":
            return f"{value:.3f} s"
        case "rss":
            return f"{value / 2**20:.1f} MiB"
        case _:
            raise KeyError(f"unknown metric {name!r}")


def launcher_command(
    result_path: Path, timeout_s: float | None, argv: Sequence[str]
) -> list[str]:
    """Build the command line that runs ``argv`` inside :mod:`perf._launcher`."""
    timeout_arg = (
        "-" if timeout_s is None else repr(validate_timeout(timeout_s, "timeout_s"))
    )
    return [
        sys.executable,
        "-I",
        "-S",
        str(_LAUNCHER),
        str(result_path),
        timeout_arg,
        *argv,
    ]


def stop_launcher(proc: subprocess.Popen[Any], grace_s: float = TERM_GRACE_S) -> None:
    """Stop the launcher via SIGTERM so it takes the CLI's process group with it."""
    proc.terminate()
    try:
        proc.wait(grace_s)
    except subprocess.TimeoutExpired:
        proc.kill()  # Wedged; its CLI may outlive it.
        proc.wait()


def measure(
    argv: list[str],
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    *,
    timeout_s: float | None = DEFAULT_TIMEOUT_S,
    check: bool = True,
) -> Sample:
    """Run ``argv`` once and return its resource usage.

    Args:
        argv: command to run, already fully constructed.
        env: complete environment for the child (not merged with the parent's).
        cwd: working directory for the child.
        timeout_s: kill the child after this long. ``None`` waits forever,
            which will hang a CI job on a wedged CLI.
        check: raise :class:`MeasurementError` on a non-zero exit.

    Raises:
        MeasurementError: on non-zero exit (when ``check``), timeout,
            interruption, an unknown exit status, or failure to start.
        ValueError: if ``timeout_s`` is not positive and finite.
    """
    if timeout_s is not None:
        timeout_s = validate_timeout(timeout_s, "timeout_s")
    if not hasattr(os, "wait4"):  # pragma: no cover - Unix-only test suite
        raise MeasurementError(
            "per-process rusage requires os.wait4, which this platform lacks"
        )

    # Redirect to real files rather than pipes: nothing here drains a pipe, so
    # a child that fills its stdout buffer would deadlock against us.
    with (
        tempfile.TemporaryFile() as out,
        tempfile.TemporaryFile() as err,
        tempfile.TemporaryDirectory() as scratch,
    ):
        result_path = Path(scratch) / "rusage"
        launcher_argv = launcher_command(result_path, timeout_s, argv)
        try:
            proc = subprocess.Popen(
                launcher_argv, stdout=out, stderr=err, env=env, cwd=cwd
            )
        except OSError as e:  # pragma: no cover - our own interpreter is missing
            raise MeasurementError(
                f"could not start the measurement launcher: {e}"
            ) from e

        # The launcher enforces the real timeout and kills the measured process
        # group. This only covers the launcher itself wedging or an interrupt.
        backstop: threading.Timer | None = None
        if timeout_s is not None:
            backstop = threading.Timer(
                timeout_s + LAUNCHER_GRACE_S, stop_launcher, args=(proc,)
            )
            backstop.daemon = True
            backstop.start()
        try:
            proc.wait()
        finally:
            if backstop is not None:
                backstop.cancel()
            if proc.poll() is None:
                stop_launcher(proc)

        reading = read_reading(result_path, argv)
        if reading.exec_errno:
            raise MeasurementError(
                f"could not start {argv[0]!r}: {os.strerror(reading.exec_errno)}"
            )
        if reading.timed_out:
            if timeout_s is None:
                raise MeasurementError(f"{argv[0]!r} measurement was interrupted")
            raise MeasurementError(
                f"{argv[0]!r} exceeded the {timeout_s:g}s measurement timeout"
            )
        sample = Sample(
            wall_ns=reading.wall_ns,
            cpu_s=reading.cpu_s,
            max_rss_bytes=reading.max_rss_bytes,
            exit_code=reading.exit_code(argv),
            rss_floor_bytes=reading.floor_bytes,
        )
        if check and sample.exit_code != 0:
            raise MeasurementError(
                f"{' '.join(argv)} exited {sample.exit_code}\nstderr: {_tail(err)}"
            )
        return sample


@dataclass(frozen=True, slots=True)
class Reading:
    """The launcher's raw report, shared by :func:`measure` and direct launcher callers.

    ``status == -1`` means a signal arrived after the child was reaped but
    before its wait status could be saved. Callers must reject that reading.
    """

    status: int
    wall_ns: int
    utime_us: int
    stime_us: int
    maxrss_raw: int
    floor_bytes: int
    timed_out: int
    exec_errno: int
    pgid: int = 0

    @property
    def max_rss_bytes(self) -> int:
        return self.maxrss_raw * _RSS_SCALE

    @property
    def cpu_s(self) -> float:
        return (self.utime_us + self.stime_us) / 1e6

    def exit_code(self, argv: Sequence[str]) -> int:
        """Decode ``status`` into an exit code, rejecting unknown or stopped statuses."""
        if self.status < 0:
            raise MeasurementError(
                f"could not determine the exit status of {argv[0]!r} after a signal"
            )
        try:
            return os.waitstatus_to_exitcode(self.status)
        except ValueError as e:
            raise MeasurementError(
                f"invalid wait status {self.status} for {argv[0]!r}: {e}"
            ) from e


#: Integers the launcher writes, one per :class:`Reading` field.
_RESULT_FIELD_COUNT = len(fields(Reading))


def read_reading(path: Path, argv: Sequence[str]) -> Reading:
    """Parse the launcher's report, or say clearly that it never made one."""
    try:
        raw_fields = [int(v) for v in path.read_text().split()]
    except (OSError, ValueError) as e:
        raise MeasurementError(
            f"the measurement launcher did not report on {argv[0]!r}: {e}"
        ) from e
    if len(raw_fields) != _RESULT_FIELD_COUNT:
        raise MeasurementError(
            f"the measurement launcher reported {len(raw_fields)} fields for "
            f"{argv[0]!r}, expected {_RESULT_FIELD_COUNT}"
        )
    return Reading(*raw_fields)


def _tail(fh: IO[bytes]) -> str:
    """Read the last few KiB of a temp file, for error messages."""
    try:
        fh.seek(0, os.SEEK_END)
        fh.seek(max(0, fh.tell() - _STDERR_TAIL_BYTES))
        return fh.read().decode(errors="replace").strip()
    except OSError:  # pragma: no cover - defensive
        return "<unreadable>"

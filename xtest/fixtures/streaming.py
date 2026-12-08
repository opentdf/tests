"""Pytest glue for the streaming harness (DSPX-5108).

Streaming controls in ``test_streaming.py`` ride on existing serial CI tiers:
``harness`` runs the 5 MiB route probe and control on every PR, and ``zip64``
runs the multi-GiB control whenever ``--sizes`` reaches ``2**31`` (``medium`` =
2.1 GiB nightly). Neither touches ``pt_file``, so nothing is added to the
ordinary ``--sizes`` fanout.
"""

import logging
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import sizes
import streamharness as sh
import tdfs
from perf import report

logger = logging.getLogger("xtest")

#: The probe's size, and so the 5 MiB control's.
PROBE_BYTES = sizes.CHUNKY_BYTES

_summaries: list[str] = []


def pytest_configure(config: pytest.Config) -> None:
    try:
        sh.Budget.from_env()
    except ValueError as e:
        raise pytest.UsageError(f"invalid streaming budget environment: {e}") from e


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """Reject pytest-xdist when any streaming item remains selected after -m."""
    if not any("stream_probe" in getattr(i, "fixturenames", ()) for i in items):
        return
    distributed = getattr(config, "workerinput", None) is not None or bool(
        config.getoption("numprocesses", default=None)
    )
    if distributed:
        raise pytest.UsageError(
            "streaming controls cannot run under pytest-xdist: summary state is "
            "in-process and parallel workers contend for memory and scratch disk. "
            "Drop -n / --dist."
        )


def pytest_terminal_summary(
    terminalreporter: pytest.TerminalReporter, config: pytest.Config
) -> None:
    del config
    if not _summaries:
        return
    terminalreporter.write_sep("=", "streaming harness")
    for s in _summaries:
        terminalreporter.write_line(s)


def encrypt_command(sdk: tdfs.SDK) -> sh.Command:
    return lambda src, dst: sdk.encrypt_command(src, dst, container="ztdf")


def decrypt_command(sdk: tdfs.SDK) -> sh.Command:
    return lambda src, dst: sdk.decrypt_command(src, dst, container="ztdf")


def _mib(n: int) -> str:
    return f"{n / 2**20:,.1f} MiB"


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")[:240]


def verdict(a: sh.Attempt) -> str:
    if a.error:
        return f"unsupported: {a.error}"
    if a.spooled and a.run is not None:
        return f"accepted, but spooled {_mib(a.run.peak_tmp_bytes)} to TMPDIR"
    return "**streams**"


_HEADER = (
    "| op | src | dst | result | in | out | wall | peak RSS | peak scratch |\n"
    "|---|---|---|---|---|---|---|---|---|\n"
)


def row(op: str, route: sh.Route, result: str, r: sh.Run[Any] | None) -> str:
    nums = (
        [
            _mib(r.bytes_in),
            _mib(r.bytes_out),
            f"{r.wall_s:.1f} s",
            _mib(r.peak_rss_bytes),
            _mib(r.peak_scratch_bytes),
        ]
        if r
        else [""] * 5
    )
    return "| " + " | ".join([op, route.src, route.dst, _cell(result), *nums]) + " |\n"


def summarize(title: str, rows: list[str], notes: list[str]) -> None:
    text = f"\n#### {title}\n\n{_HEADER}{''.join(rows)}"
    text += "".join(f"\n- {n}" for n in notes) + "\n"
    _summaries.append(text)
    logger.info("%s", text)
    report.append_step_summary(text)


def probe_notes(probe: sh.Probe) -> list[str]:
    notes: list[str] = []
    for a in (probe.encrypt, probe.decrypt):
        notes.append(f"{a.op}: {a.route}")
        evidence = a.run.result if a.run else None
        if isinstance(evidence, sh.TdfEvidence) and evidence.payload_start:
            notes[-1] += f" (payload_start {evidence.payload_start})"
        if a.route.src == "file":
            notes[-1] += (
                " -- input must be a seekable file: a DSPX-5543 mount above "
                "scratch size, a materialised copy below it"
            )
        if a.route.dst == "file":
            notes[-1] += " -- output must be a regular file, written to scratch"
    return notes


def stream_scratch(tmp_dir: Path, sdk: tdfs.SDK, name: str) -> Path:
    """A fresh scratch root for one SDK's runs; the budget's scratch is measured here."""
    root = tmp_dir / "stream" / f"{sdk.sdk}-{sdk.version.replace('/', '-')}" / name
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    return root


def make_stream_probe(tmp_dir: Path) -> Callable[[tdfs.SDK], sh.Probe]:
    cache: dict[tdfs.SDK, sh.Probe] = {}

    def get(sdk: tdfs.SDK) -> sh.Probe:
        if sdk not in cache:
            scratch = stream_scratch(tmp_dir, sdk, "probe")
            probe = sh.probe(
                encrypt_command(sdk),
                decrypt_command(sdk),
                sh.Plaintext(PROBE_BYTES),
                scratch=scratch,
                budget=sh.Budget.from_env(PROBE_BYTES),
            )
            summarize(
                f"{sdk}: {_mib(PROBE_BYTES)} probe",
                [
                    row(
                        a.op
                        + (
                            " (chosen)"
                            if a is probe.encrypt or a is probe.decrypt
                            else ""
                        ),
                        a.route,
                        verdict(a),
                        a.run,
                    )
                    for a in probe.attempts
                ],
                probe_notes(probe),
            )
            shutil.rmtree(scratch, ignore_errors=True)
            cache[sdk] = probe
        return cache[sdk]

    return get


@pytest.fixture(scope="session")
def stream_probe(tmp_dir: Path) -> Callable[[tdfs.SDK], sh.Probe]:
    """Probe an SDK's CLI once per session, at 5 MiB, and report what it accepts."""
    return make_stream_probe(tmp_dir)

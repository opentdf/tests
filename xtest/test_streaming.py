"""Bounded streaming controls for each SDK CLI (DSPX-5108).

Two serial CI tiers exercise the harness without adding anything to ``pt_file``:
- ``harness`` runs the 5 MiB route probe and control on every PR;
- ``zip64`` runs the multi-GiB control whenever ``--sizes`` reaches ``2**31``
  (``medium`` = 2.1 GiB in the nightly job, or ``large`` = 5 GiB locally).

Each SDK is probed first, at 5 MiB, for which of a FIFO and a regular file its
CLI accepts as input and as output (see :func:`streamharness.probe`). The
probe's chosen encrypt and decrypt are the 5 MiB control; larger sizes reuse
the chosen routes. Either way the TDF's ZIP structure and manifest must account
for exactly the plaintext sent, the decrypted output must match the generator
byte for byte, and no step may hold three full copies in scratch.
"""

import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import sizes
import streamharness as sh
import tdfs
from fixtures.streaming import (
    PROBE_BYTES,
    decrypt_command,
    encrypt_command,
    probe_notes,
    row,
    stream_scratch,
    summarize,
)

pytestmark = pytest.mark.no_audit_logs


def _focused_probe(
    sdk: tdfs.SDK,
    in_focus: set[tdfs.SDK],
    stream_probe: Callable[[tdfs.SDK], sh.Probe],
    record_property: Callable[[str, object], None],
) -> sh.Probe:
    if sdk not in in_focus:
        pytest.skip("Not in focus")
    probe = stream_probe(sdk)
    record_property("encrypt_route", str(probe.encrypt.route))
    record_property("decrypt_route", str(probe.decrypt.route))
    return probe


def _assert_control(enc: sh.Run[Any], dec: sh.Run[Any], length: int) -> None:
    assert enc.bytes_in == length
    evidence = enc.result
    assert isinstance(evidence, sh.TdfEvidence)
    assert evidence.manifest.plaintext_length == length
    assert enc.bytes_out == evidence.byte_count
    assert dec.result == dec.bytes_out == length
    peak = max(enc.peak_scratch_bytes, dec.peak_scratch_bytes)
    if length >= PROBE_BYTES:
        assert peak < 3 * length, (
            f"scratch peaked at {peak} bytes: three copies of {length}"
        )


@pytest.mark.harness
def test_stream_probe_control(
    encrypt_sdk: tdfs.SDK,
    in_focus: set[tdfs.SDK],
    stream_probe: Callable[[tdfs.SDK], sh.Probe],
    record_property: Callable[[str, object], None],
) -> None:
    probe = _focused_probe(encrypt_sdk, in_focus, stream_probe, record_property)
    enc, dec = probe.encrypt.run, probe.decrypt.run
    assert enc is not None and dec is not None
    _assert_control(enc, dec, PROBE_BYTES)


@pytest.mark.zip64
def test_stream_large_control(
    encrypt_sdk: tdfs.SDK,
    size: str,
    in_focus: set[tdfs.SDK],
    stream_probe: Callable[[tdfs.SDK], sh.Probe],
    tmp_dir: Path,
    record_property: Callable[[str, object], None],
) -> None:
    probe = _focused_probe(encrypt_sdk, in_focus, stream_probe, record_property)
    length = sizes.SIZES[size]

    scratch = stream_scratch(tmp_dir, encrypt_sdk, size)
    plaintext = sh.Plaintext(length)
    budget = sh.Budget.from_env(length)
    ciphertext = scratch / "control.tdf"
    try:
        enc = sh.encrypt(
            encrypt_command(encrypt_sdk),
            plaintext,
            route=probe.encrypt.route,
            scratch=scratch,
            budget=budget,
            downstream=sh.FileSink(ciphertext),
        )
        dec = sh.decrypt(
            decrypt_command(encrypt_sdk),
            ciphertext,
            plaintext,
            length,
            route=probe.decrypt.route,
            scratch=scratch,
            budget=budget,
        )
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    summarize(
        f"{encrypt_sdk}: {size} control",
        [
            row("encrypt", probe.encrypt.route, "ok", enc),
            row("decrypt", probe.decrypt.route, "ok", dec),
        ],
        probe_notes(probe),
    )
    _assert_control(enc, dec, length)

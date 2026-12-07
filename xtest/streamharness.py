"""Bounded plaintext generation and TDF stream consumers (DSPX-5108).

A 100 GiB-50 TiB test cannot keep a plaintext, a ciphertext and a decrypted
copy on the runner. These primitives generate plaintext by offset and validate
streamed TDF ciphertext or decrypted output in bounded memory:

- :class:`Plaintext` is an AES-128-CTR keystream: any ``(offset, length)`` is
  computable directly at GB/s, and it is a :class:`rangeserve.Source` so it can
  be served over HTTP or mounted as a file.
- :class:`CountedSink` counts a TDF as it passes, keeps its last
  ``tail_ceiling`` bytes, and at close parses the central directory and
  manifest out of them, optionally forwarding chunks to a downstream consumer
  such as :class:`rangeserve.SparseSink`.
- :class:`Validator` checks decrypted output against the generator by position.
"""

from __future__ import annotations

import hashlib
import io
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import ijson
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

import zipinspect
from rangeserve import (
    HEAD_MAX,
    PAYLOAD_GCM_OVERHEAD,
    ExtentStore,
    SourceReader,
    SparseSink,
    TailView,
)

#: Holds the manifest of a 100 GiB TDF with 2 MiB segments (~5 MB) many times
#: over. At 50 TiB the manifest is ~2.6 GB; size the ceiling to the run.
DEFAULT_TAIL_CEILING = 64 << 20


class StreamError(Exception):
    """A streamed run or consumer did not do what was asked."""


# --- input ------------------------------------------------------------------


class Plaintext:
    """Deterministic bytes, computable at any offset: an AES-128-CTR keystream.

    Block ``i`` is ``AES(key, i)``, so ``self(offset, n)`` starts the counter
    at ``offset // 16`` and never generates what precedes it. A 128-bit
    counter reaches far past 50 TiB. Not the line format ``pt_file`` writes,
    which breaks at ~931 GiB (DSPX-4735).

    Call it as ``(offset, length) -> bytes``, or use it as a
    :class:`rangeserve.Source`.
    """

    def __init__(self, length: int, *, seed: bytes = b"DSPX-5108"):
        if length < 0:
            raise ValueError(f"length must be non-negative, got {length}")
        self.length = length
        self._key = hashlib.sha256(seed).digest()[:16]

    def __call__(self, offset: int, length: int) -> bytes:
        if offset < 0 or length < 0 or offset + length > self.length:
            raise ValueError(
                f"bytes {offset}-{offset + length} are outside 0-{self.length}"
            )
        block, skip = divmod(offset, 16)
        ctr = modes.CTR(block.to_bytes(16, "big"))
        enc = Cipher(algorithms.AES(self._key), ctr).encryptor()
        return enc.update(bytes(skip + length))[skip:]

    def check(self, start: int, end: int) -> None:
        pass

    def read(self, start: int, end: int) -> bytes:
        return self(start, end - start)


# --- output -----------------------------------------------------------------


class Consumer[T](Protocol):
    """Anything fed with ``write`` in stream order and finished with ``close``.

    An optional ``abort()`` is called instead of ``close`` when the run fails.
    """

    def write(self, data: bytes, /) -> object: ...

    def close(self) -> T: ...


def _abort(consumer: object) -> None:
    abort = getattr(consumer, "abort", None)
    if callable(abort):
        abort()


class FileSink:
    """Keep a full copy, for a control small enough to store. Abort removes it."""

    def __init__(self, path: Path):
        self.path = path
        self._f = path.open("wb")

    def write(self, data: bytes) -> None:
        self._f.write(data)

    def close(self) -> Path:
        self._f.close()
        return self.path

    def abort(self) -> None:
        self._f.close()
        self.path.unlink(missing_ok=True)


@dataclass(frozen=True, slots=True)
class ManifestSummary:
    """A TDF manifest with its per-segment array reduced to totals and counts.

    A segment with no explicit size counts at the manifest-level default, as
    readers resolve it.
    """

    size: int
    segment_count: int
    segment_size_default: int
    #: Segments that left a size to the manifest-level default.
    elided_sizes: int
    plaintext_length: int
    encrypted_length: int

    @classmethod
    def parse(
        cls, f: zipinspect.Seekable, entry: zipinspect.CentralDirectoryEntry
    ) -> ManifestSummary:
        """Reduce the manifest from bounded reads without retaining its segments."""

        def reader() -> _EntryReader:
            _, start = zipinspect.read_local_file_header(f, entry.local_header_offset)
            return _EntryReader(f, start, entry.compressed_size)

        # Defaults may follow the segments in JSON. Find them first so the
        # segment pass never needs to retain unresolved entries.
        seg_default = enc_default = 0
        found: set[str] = set()
        prefix = "encryptionInformation.integrityInformation."
        for path, event, value in ijson.parse(reader()):
            if path == prefix + "segmentSizeDefault" and event in ("number", "null"):
                seg_default = int(value or 0)
                found.add("segmentSizeDefault")
            elif path == prefix + "encryptedSegmentSizeDefault" and event in (
                "number",
                "null",
            ):
                enc_default = int(value or 0)
                found.add("encryptedSegmentSizeDefault")
            if len(found) == 2:
                break

        elided = plaintext = encrypted = segment_count = 0
        for s in ijson.items(
            reader(), "encryptionInformation.integrityInformation.segments.item"
        ):
            pt, ct = s.get("segmentSize"), s.get("encryptedSegmentSize")
            pt_size = seg_default if pt is None else int(pt)
            ct_size = enc_default if ct is None else int(ct)
            if ct_size - pt_size != PAYLOAD_GCM_OVERHEAD:
                raise StreamError(
                    f"manifest segment {segment_count} has {pt_size} plaintext "
                    f"bytes and {ct_size} ciphertext bytes; expected "
                    f"{PAYLOAD_GCM_OVERHEAD} bytes of AES-GCM overhead"
                )
            elided += pt is None or ct is None
            plaintext += pt_size
            encrypted += ct_size
            segment_count += 1
        return cls(
            size=entry.compressed_size,
            segment_count=segment_count,
            segment_size_default=seg_default,
            elided_sizes=elided,
            plaintext_length=plaintext,
            encrypted_length=encrypted,
        )


@dataclass(frozen=True, slots=True)
class TdfEvidence:
    """What a :class:`CountedSink` keeps of a TDF: sizes and structure, no data."""

    byte_count: int
    central_directory: zipinspect.CentralDirectory
    payload_length: int
    #: Where ``0.payload``'s data starts: the ``payload_start`` a
    #: :class:`rangeserve.SparseSink` plan for this route needs. None if the
    #: payload's local header lies past the kept head.
    payload_start: int | None
    manifest: ManifestSummary

    def check(self, plaintext_length: int) -> None:
        """Raise unless this is a consistent TDF of ``plaintext_length`` bytes."""
        m = self.manifest
        if m.plaintext_length != plaintext_length:
            raise StreamError(
                f"manifest segments hold {m.plaintext_length} plaintext bytes; "
                f"{plaintext_length} were sent"
            )
        if m.encrypted_length != self.payload_length:
            raise StreamError(
                f"manifest segments hold {m.encrypted_length} ciphertext bytes, "
                f"but 0.payload is {self.payload_length}"
            )
        overhead = self.payload_length - plaintext_length
        if overhead != PAYLOAD_GCM_OVERHEAD * m.segment_count:
            raise StreamError(
                f"0.payload is {overhead} bytes longer than the plaintext; "
                f"{m.segment_count} AES-GCM segments account for "
                f"{PAYLOAD_GCM_OVERHEAD * m.segment_count}"
            )
        try:
            zipinspect.assert_offsets_are_consistent(self.central_directory)
        except AssertionError as e:
            raise StreamError(str(e)) from e


class _EntryReader:
    """A bounded file-like view of one ZIP entry for ijson."""

    def __init__(self, f: zipinspect.Seekable, start: int, length: int):
        self._f, self._remaining = f, length
        f.seek(start)

    def read(self, n: int = -1) -> bytes:
        size = min(self._remaining, 64 << 10, n if n >= 0 else 64 << 10)
        data = self._f.read(size)
        if len(data) != size:
            raise zipinspect.MalformedZipError(
                f"manifest entry ends {size - len(data)} bytes early"
            )
        self._remaining -= size
        return data


def _evidence(
    f: zipinspect.Seekable, total: int, head: bytes | bytearray
) -> TdfEvidence:
    cd = zipinspect.read_central_directory(f, total)
    by_name = {e.name: e for e in cd.entries}
    payload = by_name.get("0.payload")
    manifest = by_name.get("0.manifest.json")
    if payload is None or manifest is None:
        raise zipinspect.MalformedZipError(
            f"no 0.payload and 0.manifest.json among {sorted(by_name)}"
        )
    start = None
    at = payload.local_header_offset
    if at + zipinspect.LOCAL_FILE_HEADER_FIXED_SIZE <= len(head):
        _, start = zipinspect.read_local_file_header(io.BytesIO(head), at)
    return TdfEvidence(
        byte_count=total,
        central_directory=cd,
        payload_length=payload.compressed_size,
        payload_start=start,
        manifest=ManifestSummary.parse(f, manifest),
    )


class CountedSink:
    """Count a TDF as it streams past, and keep bounded evidence of it.

    The last ``tail_ceiling`` bytes are held in a ring buffer. If the manifest
    is the first ZIP entry, an equally bounded prefix keeps it instead.
    :meth:`close` parses them into a :class:`TdfEvidence`, or raises
    :class:`ManifestTooLarge` rather than summarising part of a manifest. With
    ``plaintext_length`` it also checks the TDF holds exactly that many bytes.

    Each chunk is passed to ``downstream`` before ``write`` returns, so a slow
    downstream backpressures the producer rather than buffering here. A
    :class:`rangeserve.SparseSink` downstream keeps the tail itself, so this
    holds none and parses its store instead.
    """

    def __init__(
        self,
        *,
        tail_ceiling: int = DEFAULT_TAIL_CEILING,
        downstream: Consumer[Any] | None = None,
        plaintext_length: int | None = None,
    ):
        self._ceiling = max(tail_ceiling, zipinspect.MAX_EOCD_SEARCH)
        self._head = bytearray()
        self._tail = bytearray()
        self._tail_pos = 0
        self._leading_manifest: bytearray | None = None
        self._first_entry_known = False
        self._downstream = downstream
        self._sparse = downstream if isinstance(downstream, SparseSink) else None
        self._plaintext_length = plaintext_length
        self.count = 0
        #: What ``downstream.close()`` returned, once closed.
        self.downstream_result: object = None

    def write(self, data: bytes) -> None:
        self.count += len(data)
        old_head_len = len(self._head)
        if len(self._head) < HEAD_MAX:
            self._head += data[: HEAD_MAX - len(self._head)]
        if self._sparse is None:
            self._capture_leading_manifest(data, len(self._head) - old_head_len)
            self._append_tail(data)
        if self._downstream is not None:
            self._downstream.write(data)

    def _capture_leading_manifest(self, data: bytes, added_to_head: int) -> None:
        activated = False
        if not self._first_entry_known and len(self._head) >= 30:
            name_len = int.from_bytes(self._head[26:28], "little")
            if len(self._head) >= 30 + name_len:
                self._first_entry_known = True
                if self._head[:4] == zipinspect.LOCAL_FILE_HEADER_SIG and (
                    self._head[30 : 30 + name_len] == b"0.manifest.json"
                ):
                    self._leading_manifest = bytearray(self._head)
                    activated = True
        if self._leading_manifest is not None:
            more = data[added_to_head:] if activated else data
            remaining = self._ceiling + HEAD_MAX - len(self._leading_manifest)
            self._leading_manifest += more[:remaining]

    def _append_tail(self, data: bytes) -> None:
        if len(data) >= self._ceiling:
            self._tail[:] = data[-self._ceiling :]
            self._tail_pos = 0
            return
        if len(self._tail) < self._ceiling:
            n = min(len(data), self._ceiling - len(self._tail))
            self._tail.extend(data[:n])
            data = data[n:]
        if data:
            first = min(len(data), self._ceiling - self._tail_pos)
            self._tail[self._tail_pos : self._tail_pos + first] = data[:first]
            self._tail[: len(data) - first] = data[first:]
            self._tail_pos = (self._tail_pos + len(data)) % self._ceiling

    def close(self) -> TdfEvidence:
        store: ExtentStore | None = None
        try:
            if self._sparse is not None:
                store = self._sparse.close()
                f: zipinspect.Seekable = SourceReader(store)
            else:
                f = TailView(
                    self._tail,
                    self.count,
                    ring_start=self._tail_pos,
                    head=self._leading_manifest,
                )
            evidence = _evidence(f, self.count, self._head)
            if self._plaintext_length is not None:
                evidence.check(self._plaintext_length)
        except (zipinspect.MalformedZipError, ValueError) as e:
            self._discard(store)
            raise StreamError(f"TDF rejected: {e}") from e
        except BaseException:
            self._discard(store)
            raise
        self._tail = bytearray()
        if store is not None:
            self.downstream_result = store
        elif self._downstream is not None:
            self.downstream_result = self._downstream.close()
        return evidence

    def _discard(self, store: ExtentStore | None) -> None:
        if store is None:
            self.abort()
        else:
            store.close()
            store.data_path.unlink(missing_ok=True)

    def abort(self) -> None:
        if self._downstream is not None:
            _abort(self._downstream)


class Validator:
    """Compare a stream with ``expected`` by position, and demand its exact length."""

    def __init__(self, expected: Callable[[int, int], bytes], length: int):
        self._expected = expected
        self.length = length
        self.count = 0

    def write(self, data: bytes) -> None:
        end = self.count + len(data)
        if end > self.length:
            raise StreamError(f"output runs past {self.length} bytes, to {end}")
        want = self._expected(self.count, len(data))
        if data != want:
            i = next(
                i for i, (a, b) in enumerate(zip(data, want, strict=True)) if a != b
            )
            raise StreamError(
                f"output differs from the plaintext at byte {self.count + i}"
            )
        self.count = end

    def close(self) -> int:
        if self.count != self.length:
            raise StreamError(f"output ended at {self.count} of {self.length} bytes")
        return self.count

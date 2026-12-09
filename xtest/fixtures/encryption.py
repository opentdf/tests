"""Session-scoped factory fixture for memoized TDF encryption.

The cache key is derived from encryption input parameters; on-disk filenames also embed
the requesting test's name and a short hash for debuggability.
"""

import hashlib
from pathlib import Path

import pytest

import tdfs

_MAX_CT_FILENAME_LEN = 140
_MAX_RT_FILENAME_LEN = 180


def _bounded_filename(stem: str, suffix: str, max_bytes: int) -> str:
    """Return ``f'{stem}{suffix}'`` bounded to ``max_bytes`` UTF-8 bytes.

    Leaves headroom for mutation suffixes and CLI atomic-write temp names
    (e.g. ``.<name>.tmp-<16hex>``) to stay well below Linux's 255-byte
    ``NAME_MAX`` when testing long branch refs.
    """
    full = f"{stem}{suffix}"
    if len(full.encode("utf-8")) <= max_bytes:
        return full
    digest = hashlib.sha1(full.encode("utf-8")).hexdigest()[:12]
    tail = f"-{digest}{suffix}"
    budget = max_bytes - len(tail.encode("utf-8"))
    if budget <= 0:
        return f"{digest}{suffix}"
    prefix = stem.encode("utf-8")[:budget].decode("utf-8", errors="ignore").rstrip("-")
    return f"{prefix}{tail}" if prefix else f"{digest}{suffix}"


class EncryptFactory:
    """Memoized TDF encryption factory bound to the current test.

    Call to encrypt (results are cached by input parameters). Use rt_file() to
    generate a test-unique decrypted output path derived from the ciphertext.
    """

    def __init__(
        self,
        label: str,
        pt_file: Path,
        tmp_dir: Path,
        cache: dict[tuple, Path],
    ) -> None:
        self._label = label
        self._pt_file = pt_file
        self._tmp_dir = tmp_dir
        self._cache = cache

    def __call__(
        self,
        encrypt_sdk: tdfs.SDK,
        *,
        container: tdfs.container_type = "ztdf",
        attr_values: list[str] | None = None,
        target_mode: tdfs.container_version | None = None,
        az: str = "",
        mime_type: str = "text/plain",
    ) -> Path:
        attr_key = tuple(attr_values) if attr_values is not None else None
        plaintext = self._pt_file.resolve()
        key = (
            plaintext,
            str(encrypt_sdk),
            container,
            target_mode,
            attr_key,
            az,
            mime_type,
        )
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        digest = hashlib.sha1(repr(key).encode()).hexdigest()[:8]
        ct_file = self._tmp_dir / _bounded_filename(
            f"ct-{self._label}-{self._pt_file.stem}-{encrypt_sdk}-{container}-{digest}",
            ".tdf",
            _MAX_CT_FILENAME_LEN,
        )
        encrypt_sdk.encrypt(
            self._pt_file,
            ct_file,
            mime_type=mime_type,
            container=container,
            attr_values=attr_values,
            assert_value=az,
            target_mode=target_mode,
        )
        assert ct_file.is_file()
        self._cache[key] = ct_file
        return ct_file

    def rt_file(self, ct_file: Path, decrypt_sdk: tdfs.SDK, variant: str = "") -> Path:
        """Return a test-unique path for the decrypted output.

        Embeds the current test label so tests that share a cached ciphertext
        don't collide on their output files.
        """
        variant_part = f"-{variant}" if variant else ""
        return ct_file.with_name(
            _bounded_filename(
                f"{ct_file.stem}-{decrypt_sdk}-{self._label}{variant_part}",
                ".untdf",
                _MAX_RT_FILENAME_LEN,
            )
        )


@pytest.fixture(scope="session")
def _encryption_cache() -> dict[tuple, Path]:
    """Session-wide cache mapping input-tuple keys to encrypted Paths."""
    return {}


@pytest.fixture
def encrypted_tdf(
    request: pytest.FixtureRequest,
    pt_file: Path,
    tmp_dir: Path,
    _encryption_cache: dict[tuple, Path],
) -> EncryptFactory:
    """Return a memoized encrypt-to-TDF factory for the current test.

    Two callers with identical inputs share a ciphertext; differing inputs
    produce distinct ciphertexts. Use rt_file() to get a test-unique output path.
    """
    label = request.node.originalname or request.node.name
    return EncryptFactory(label, pt_file, tmp_dir, _encryption_cache)


@pytest.fixture
def chunky_tdf(
    request: pytest.FixtureRequest,
    chunky_pt_file: Path,
    tmp_dir: Path,
    _encryption_cache: dict[tuple, Path],
) -> EncryptFactory:
    """An :class:`EncryptFactory` bound to the 5 MiB multi-segment plaintext."""
    label = request.node.originalname or request.node.name
    return EncryptFactory(label, chunky_pt_file, tmp_dir, _encryption_cache)


@pytest.fixture
def zip_conformance_tdf(
    request: pytest.FixtureRequest,
    zip_conformance_pt_file: Path,
    tmp_dir: Path,
    _encryption_cache: dict[tuple, Path],
) -> EncryptFactory:
    """An :class:`EncryptFactory` bound to the 128-byte structural-test plaintext."""
    label = request.node.originalname or request.node.name
    return EncryptFactory(label, zip_conformance_pt_file, tmp_dir, _encryption_cache)

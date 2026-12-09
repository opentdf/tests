"""Tests for post-quantum KEM key wrapping and rewrap session encryption.

These tests verify:
- Hybrid PQ/T (X-Wing, NIST secp+ML-KEM) and pure ML-KEM managed key wrapping.
- Explicit rewrap session encryption mechanisms (rsa:2048, rsa:4096, ec:secp256r1,
  mlkem:768, mlkem:1024) via KAS rewrap audit logs.
- Default mlkem:1024 session encryption across classical, ML-KEM, and mixed-KAO
  split-key TDFs.
- Automatic one-time rsa:4096 fallback on omitted defaults vs. explicit
  fail-closed behavior against an ML-KEM-disabled KAS (km3).
"""

import base64
import filecmp
import json
import os
import subprocess
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

import tdfs
from abac import Attribute, KasEntry, KasKey, Namespace, SubjectConditionSet
from audit_logs import AuditLogAsserter
from fixtures.encryption import EncryptFactory
from fixtures.keys import _create_keyed_attribute, _get_or_create_key
from otdfctl import OpentdfCommandLineTool
from tdfs import KeyAccessObject

pytestmark = pytest.mark.multikas

# Rewrap session encryption mechanisms, as passed to
# SDK.decrypt(session_encryption_mechanism=...) / the CLI wrappers, mapped to
# the features that must be present to try them. Every case also needs the
# platform's "audit-session-key-type". RSA-2048 is supported by every SDK and
# needs nothing more. EC uses "ecwrap" as a version proxy: its SDK probes check
# the encrypt-side flag and the corrected HKDF salt, not the decrypt-side
# session-key flag itself.
SESSION_KEY_FEATURES: dict[str, tuple[tdfs.feature_type, ...]] = {
    "rsa:2048": (),
    "rsa:4096": ("session-key-rsa4096",),
    "ec:secp256r1": ("ecwrap",),
    "mlkem:768": ("session-key-mlkem",),
    "mlkem:1024": ("session-key-mlkem",),
}

# X-Wing KEM sizes per draft-connolly-cfrg-xwing-kem-10
XWING_ENCAPSULATION_KEY_SIZE = 1216  # public key, bytes
XWING_CIPHERTEXT_SIZE = 1120  # KEM ciphertext (wrappedKey), bytes

# Pure ML-KEM sizes per FIPS 203 §8.
MLKEM768_ENCAPSULATION_KEY_SIZE = 1184
MLKEM768_CIPHERTEXT_SIZE = 1088
MLKEM1024_ENCAPSULATION_KEY_SIZE = 1568
MLKEM1024_CIPHERTEXT_SIZE = 1568


def _b64_decoded_len(s: str) -> int:
    """Return the byte length of a base64-encoded string."""
    return len(base64.b64decode(s))


def _pem_decoded_len(pem: str) -> int:
    """Return the byte length of the DER payload inside a PEM block."""
    lines = [ln for ln in pem.strip().splitlines() if not ln.startswith("-----")]
    return len(base64.b64decode("".join(lines)))


def assert_xwing_kao_sizes(kao: KeyAccessObject):
    """Assert that an X-Wing KAO has correctly sized wrappedKey.

    The wrappedKey is an ASN.1 DER structure containing the X-Wing KEM
    ciphertext (1120 bytes) plus an AES-GCM encrypted DEK (~60 bytes)
    and ASN.1 framing overhead, so it must be larger than the raw
    ciphertext alone.  hybrid-wrapped KAOs do not use ephemeralPublicKey.
    """
    wrapped_len = _b64_decoded_len(kao.wrappedKey)
    assert wrapped_len > XWING_CIPHERTEXT_SIZE, (
        f"X-Wing wrappedKey should be > {XWING_CIPHERTEXT_SIZE} bytes, got {wrapped_len}"
    )
    assert kao.ephemeralPublicKey is None, (
        "hybrid-wrapped X-Wing KAO should not have ephemeralPublicKey"
    )


def assert_xwing_public_key_size(kas_key: KasKey):
    """Assert that the KAS registry public key for X-Wing is the expected size."""
    pem = kas_key.key.public_key_ctx.pem
    der_len = _pem_decoded_len(pem)
    assert der_len >= XWING_ENCAPSULATION_KEY_SIZE, (
        f"X-Wing public key DER should be >= {XWING_ENCAPSULATION_KEY_SIZE} bytes, got {der_len}"
    )


def test_xwing_roundtrip(
    attribute_with_xwing_key: tuple[Attribute, list[str]],
    key_xwing: KasKey,
    encrypt_sdk: tdfs.SDK,
    decrypt_sdk: tdfs.SDK,
    pt_file: Path,
    kas_url_km1: str,
    in_focus: set[tdfs.SDK],
    encrypted_tdf: EncryptFactory,
):
    """Encrypt and decrypt with an X-Wing managed key."""
    if not in_focus & {encrypt_sdk, decrypt_sdk}:
        pytest.skip("Not in focus")
    pfs = tdfs.get_platform_features()
    pfs.skip_if_unsupported("key_management", "autoconfigure", "mechanism-xwing")
    encrypt_sdk.skip_if_unsupported(
        "key_management", "autoconfigure", "mechanism-xwing"
    )
    tdfs.skip_connectrpc_skew(encrypt_sdk, decrypt_sdk, pfs)
    tdfs.skip_hexless_skew(encrypt_sdk, decrypt_sdk)
    tdfs.skip_pqc_hybrid_format_skew(encrypt_sdk)

    attr, key_ids = attribute_with_xwing_key

    ct_file = encrypted_tdf(
        encrypt_sdk,
        attr_values=attr.value_fqns,
        target_mode=tdfs.select_target_version(encrypt_sdk, decrypt_sdk),
    )

    manifest = tdfs.manifest(ct_file)
    assert len(manifest.encryptionInformation.keyAccess) == 1

    manifest_kids = {kao.kid for kao in manifest.encryptionInformation.keyAccess}
    expected_kids = set(key_ids)
    assert manifest_kids == expected_kids, (
        f"Expected key IDs {expected_kids} but got {manifest_kids}"
    )

    manifest_urls = {kao.url for kao in manifest.encryptionInformation.keyAccess}
    assert kas_url_km1 in manifest_urls

    # Verify X-Wing KEM sizes in the KAO and registered public key
    kao = manifest.encryptionInformation.keyAccess[0]
    assert_xwing_kao_sizes(kao)
    assert_xwing_public_key_size(key_xwing)

    rt_file = encrypted_tdf.rt_file(ct_file, decrypt_sdk)
    decrypt_sdk.decrypt(ct_file, rt_file, "ztdf")
    assert filecmp.cmp(pt_file, rt_file)


def test_xwing_with_ec_roundtrip(
    attribute_with_xwing_and_ec_keys: tuple[Attribute, list[str]],
    key_xwing: KasKey,
    encrypt_sdk: tdfs.SDK,
    decrypt_sdk: tdfs.SDK,
    pt_file: Path,
    kas_url_km1: str,
    kas_url_km2: str,
    in_focus: set[tdfs.SDK],
    encrypted_tdf: EncryptFactory,
):
    """Encrypt and decrypt with both X-Wing and EC keys (multi-mechanism)."""
    if not in_focus & {encrypt_sdk, decrypt_sdk}:
        pytest.skip("Not in focus")
    pfs = tdfs.get_platform_features()
    pfs.skip_if_unsupported("key_management", "autoconfigure", "mechanism-xwing")
    encrypt_sdk.skip_if_unsupported(
        "key_management", "autoconfigure", "mechanism-xwing"
    )
    tdfs.skip_connectrpc_skew(encrypt_sdk, decrypt_sdk, pfs)
    tdfs.skip_hexless_skew(encrypt_sdk, decrypt_sdk)
    tdfs.skip_pqc_hybrid_format_skew(encrypt_sdk)

    attr, key_ids = attribute_with_xwing_and_ec_keys

    ct_file = encrypted_tdf(
        encrypt_sdk,
        attr_values=attr.value_fqns,
        target_mode=tdfs.select_target_version(encrypt_sdk, decrypt_sdk),
    )

    manifest = tdfs.manifest(ct_file)
    assert len(manifest.encryptionInformation.keyAccess) == 2

    manifest_kids = {kao.kid for kao in manifest.encryptionInformation.keyAccess}
    expected_kids = set(key_ids)
    assert manifest_kids == expected_kids, (
        f"Expected key IDs {expected_kids} but got {manifest_kids}"
    )

    manifest_urls = {kao.url for kao in manifest.encryptionInformation.keyAccess}
    assert manifest_urls <= {kas_url_km1, kas_url_km2}, (
        f"Expected KAS URLs from km1 or km2, but got {manifest_urls}"
    )

    # Verify X-Wing KEM sizes on the xwing KAO
    xwing_kid = key_xwing.key.key_id
    xwing_kao = next(
        kao for kao in manifest.encryptionInformation.keyAccess if kao.kid == xwing_kid
    )
    assert xwing_kao is not None, (
        f"X-Wing KAO with kid={xwing_kid} not found in manifest"
    )

    assert_xwing_kao_sizes(xwing_kao)
    assert_xwing_public_key_size(key_xwing)

    if any(
        kao.type == "ec-wrapped" for kao in manifest.encryptionInformation.keyAccess
    ):
        tdfs.skip_if_unsupported(decrypt_sdk, "ecwrap")
    rt_file = encrypted_tdf.rt_file(ct_file, decrypt_sdk)
    decrypt_sdk.decrypt(ct_file, rt_file, "ztdf")
    assert filecmp.cmp(pt_file, rt_file)


def test_secpmlkem_3_roundtrip(
    attribute_with_secpmlkem_3_key: tuple[Attribute, list[str]],
    key_secpmlkem_3: KasKey,
    encrypt_sdk: tdfs.SDK,
    decrypt_sdk: tdfs.SDK,
    pt_file: Path,
    kas_url_km1: str,
    in_focus: set[tdfs.SDK],
    encrypted_tdf: EncryptFactory,
):
    """Encrypt and decrypt with an X-Wing managed key."""
    if not in_focus & {encrypt_sdk, decrypt_sdk}:
        pytest.skip("Not in focus")
    pfs = tdfs.get_platform_features()
    pfs.skip_if_unsupported("key_management", "autoconfigure", "mechanism-secpmlkem")
    encrypt_sdk.skip_if_unsupported(
        "key_management", "autoconfigure", "mechanism-secpmlkem"
    )
    tdfs.skip_connectrpc_skew(encrypt_sdk, decrypt_sdk, pfs)
    tdfs.skip_hexless_skew(encrypt_sdk, decrypt_sdk)
    tdfs.skip_pqc_hybrid_format_skew(encrypt_sdk)

    attr, key_ids = attribute_with_secpmlkem_3_key

    ct_file = encrypted_tdf(
        encrypt_sdk,
        attr_values=attr.value_fqns,
        target_mode=tdfs.select_target_version(encrypt_sdk, decrypt_sdk),
    )

    manifest = tdfs.manifest(ct_file)
    assert len(manifest.encryptionInformation.keyAccess) == 1

    manifest_kids = {kao.kid for kao in manifest.encryptionInformation.keyAccess}
    expected_kids = set(key_ids)
    assert manifest_kids == expected_kids, (
        f"Expected key IDs {expected_kids} but got {manifest_kids}"
    )

    manifest_urls = {kao.url for kao in manifest.encryptionInformation.keyAccess}
    assert kas_url_km1 in manifest_urls

    # Verify NIST curve compatible MLKEM hybrid sizes in the KAO and registered public key
    kao = manifest.encryptionInformation.keyAccess[0]
    wrapped_len = _b64_decoded_len(kao.wrappedKey)
    assert wrapped_len > XWING_CIPHERTEXT_SIZE, (
        f"wrappedKey should be larger than {XWING_CIPHERTEXT_SIZE} bytes, got {wrapped_len}"
    )
    pem = key_secpmlkem_3.key.public_key_ctx.pem
    der_len = _pem_decoded_len(pem)
    assert der_len >= XWING_ENCAPSULATION_KEY_SIZE, (
        f"public key DER should be >= {XWING_ENCAPSULATION_KEY_SIZE} bytes, got {der_len}"
    )

    rt_file = encrypted_tdf.rt_file(ct_file, decrypt_sdk)
    decrypt_sdk.decrypt(ct_file, rt_file, "ztdf")
    assert filecmp.cmp(pt_file, rt_file)


def _assert_mlkem_kao(
    kao: KeyAccessObject,
    expected_kids: set[str],
    expected_url: str,
    min_ciphertext_size: int,
) -> None:
    assert kao.kid in expected_kids
    assert kao.url == expected_url
    # PR #3537 currently emits the legacy "wrapped" type for pure ML-KEM. Some
    # roadmap notes mention "mlkem-wrapped"; accept either so the test records
    # which one ships without breaking on a naming change.
    assert kao.type in {"wrapped", "mlkem-wrapped"}, (
        f"unexpected KAO type for ML-KEM: {kao.type!r}"
    )
    wrapped_len = _b64_decoded_len(kao.wrappedKey)
    assert wrapped_len > min_ciphertext_size, (
        f"wrappedKey should exceed raw ML-KEM ciphertext ({min_ciphertext_size}), got {wrapped_len}"
    )


def test_secpmlkem_5_roundtrip(
    attribute_with_secpmlkem_5_key: tuple[Attribute, list[str]],
    key_secpmlkem_5: KasKey,
    encrypt_sdk: tdfs.SDK,
    decrypt_sdk: tdfs.SDK,
    pt_file: Path,
    kas_url_km1: str,
    in_focus: set[tdfs.SDK],
    encrypted_tdf: EncryptFactory,
):
    """Encrypt and decrypt with an X-Wing managed key."""
    if not in_focus & {encrypt_sdk, decrypt_sdk}:
        pytest.skip("Not in focus")
    pfs = tdfs.get_platform_features()
    pfs.skip_if_unsupported("key_management", "autoconfigure", "mechanism-secpmlkem")
    encrypt_sdk.skip_if_unsupported(
        "key_management", "autoconfigure", "mechanism-secpmlkem"
    )
    tdfs.skip_connectrpc_skew(encrypt_sdk, decrypt_sdk, pfs)
    tdfs.skip_hexless_skew(encrypt_sdk, decrypt_sdk)
    tdfs.skip_pqc_hybrid_format_skew(encrypt_sdk)

    attr, key_ids = attribute_with_secpmlkem_5_key

    ct_file = encrypted_tdf(
        encrypt_sdk,
        attr_values=attr.value_fqns,
        target_mode=tdfs.select_target_version(encrypt_sdk, decrypt_sdk),
    )

    manifest = tdfs.manifest(ct_file)
    assert len(manifest.encryptionInformation.keyAccess) == 1

    manifest_kids = {kao.kid for kao in manifest.encryptionInformation.keyAccess}
    expected_kids = set(key_ids)
    assert manifest_kids == expected_kids, (
        f"Expected key IDs {expected_kids} but got {manifest_kids}"
    )

    manifest_urls = {kao.url for kao in manifest.encryptionInformation.keyAccess}
    assert kas_url_km1 in manifest_urls

    # Verify NIST curve compatible MLKEM hybrid sizes in the KAO and registered public key
    kao = manifest.encryptionInformation.keyAccess[0]
    wrapped_len = _b64_decoded_len(kao.wrappedKey)
    assert wrapped_len > XWING_CIPHERTEXT_SIZE, (
        f"wrappedKey should be larger than {XWING_CIPHERTEXT_SIZE} bytes, got {wrapped_len}"
    )
    pem = key_secpmlkem_5.key.public_key_ctx.pem
    der_len = _pem_decoded_len(pem)
    assert der_len >= XWING_ENCAPSULATION_KEY_SIZE, (
        f"public key DER should be >= {XWING_ENCAPSULATION_KEY_SIZE} bytes, got {der_len}"
    )

    rt_file = encrypted_tdf.rt_file(ct_file, decrypt_sdk)
    decrypt_sdk.decrypt(ct_file, rt_file, "ztdf")
    assert filecmp.cmp(pt_file, rt_file)


def test_mlkem_768_roundtrip(
    attribute_with_mlkem_768_key: tuple[Attribute, list[str]],
    key_mlkem_768: KasKey,
    encrypt_sdk: tdfs.SDK,
    decrypt_sdk: tdfs.SDK,
    pt_file: Path,
    kas_url_km1: str,
    in_focus: set[tdfs.SDK],
    encrypted_tdf: EncryptFactory,
):
    """Encrypt with a pure ML-KEM-768 managed key, then attempt decrypt.

    The decrypt SDK is intentionally NOT pre-skipped on `mechanism-mlkem` so
    we can observe whether SDKs lacking explicit pure-mlkem support can still
    process the new ``mlkem-wrapped`` KAO type.
    """
    if not in_focus & {encrypt_sdk, decrypt_sdk}:
        pytest.skip("Not in focus")
    pfs = tdfs.get_platform_features()
    pfs.skip_if_unsupported("key_management", "autoconfigure", "mechanism-mlkem")
    encrypt_sdk.skip_if_unsupported(
        "key_management", "autoconfigure", "mechanism-mlkem"
    )
    tdfs.skip_connectrpc_skew(encrypt_sdk, decrypt_sdk, pfs)
    tdfs.skip_hexless_skew(encrypt_sdk, decrypt_sdk)

    attr, key_ids = attribute_with_mlkem_768_key

    ct_file = encrypted_tdf(
        encrypt_sdk,
        attr_values=attr.value_fqns,
        target_mode=tdfs.select_target_version(encrypt_sdk, decrypt_sdk),
    )

    manifest = tdfs.manifest(ct_file)
    assert len(manifest.encryptionInformation.keyAccess) == 1
    _assert_mlkem_kao(
        manifest.encryptionInformation.keyAccess[0],
        expected_kids=set(key_ids),
        expected_url=kas_url_km1,
        min_ciphertext_size=MLKEM768_CIPHERTEXT_SIZE,
    )
    der_len = _pem_decoded_len(key_mlkem_768.key.public_key_ctx.pem)
    assert der_len >= MLKEM768_ENCAPSULATION_KEY_SIZE, (
        f"public key DER should be >= {MLKEM768_ENCAPSULATION_KEY_SIZE} bytes, got {der_len}"
    )

    rt_file = encrypted_tdf.rt_file(ct_file, decrypt_sdk)
    decrypt_sdk.decrypt(ct_file, rt_file, "ztdf")
    assert filecmp.cmp(pt_file, rt_file)


@pytest.mark.parametrize("session_encryption_mechanism", list(SESSION_KEY_FEATURES))
def test_session_key_roundtrip(
    session_encryption_mechanism: str,
    attribute_default_rsa: Attribute,
    encrypt_sdk: tdfs.SDK,
    decrypt_sdk: tdfs.SDK,
    pt_file: Path,
    in_focus: set[tdfs.SDK],
    encrypted_tdf: EncryptFactory,
    audit_logs: AuditLogAsserter,
):
    """Rewrap with an explicitly-requested client-generated ephemeral session key.

    The session key is the ephemeral key the KAS wraps its rewrap response back
    to. It is a separate axis from the TDF's own KAO wrapping mechanism, so
    every case here encrypts against a plain RSA-wrapped attribute key: a
    failure can then only be attributed to the session-key channel, not to
    KAS-managed mechanism support (covered by the per-mechanism roundtrip tests
    in this module).

    A successful decrypt alone doesn't prove KAS honored the request -- it
    would also succeed if the SDK silently fell back to its default and KAS
    answered in kind. So each case asserts on KAS's rewrap audit log, which
    records the parsed clientPublicKey's type (eventMetaData.sessionKeyType)
    independently of anything the client reports about itself. Platforms that
    predate that field skip every case, since without it this is just another
    roundtrip. The match is scoped to this TDF's policy UUID, so a concurrent
    rewrap from another xdist worker can't satisfy it.

    rsa:2048 is included explicitly here so both legacy and post-DSPX-5816 SDKs
    (which default to mlkem:1024) are verified to honor an explicit rsa:2048
    override.
    """
    if not in_focus & {encrypt_sdk, decrypt_sdk}:
        pytest.skip(f"Not in focus: encrypt={encrypt_sdk}, decrypt={decrypt_sdk}")
    pfs = tdfs.get_platform_features()
    required = SESSION_KEY_FEATURES[session_encryption_mechanism]
    pfs.skip_if_unsupported("audit-session-key-type", *required)
    decrypt_sdk.skip_if_unsupported(*required)
    tdfs.skip_connectrpc_skew(encrypt_sdk, decrypt_sdk, pfs)
    tdfs.skip_hexless_skew(encrypt_sdk, decrypt_sdk)

    ct_file = encrypted_tdf(
        encrypt_sdk,
        attr_values=attribute_default_rsa.value_fqns,
        target_mode=tdfs.select_target_version(encrypt_sdk, decrypt_sdk),
    )

    manifest = tdfs.manifest(ct_file)
    assert len(manifest.encryptionInformation.keyAccess) == 1
    assert manifest.encryptionInformation.keyAccess[0].type == "wrapped"
    policy_uuid = manifest.encryptionInformation.policy_object.uuid

    mark = audit_logs.mark("before_decrypt")
    rt_file = encrypted_tdf.rt_file(
        ct_file, decrypt_sdk, variant=session_encryption_mechanism
    )
    decrypt_sdk.decrypt(
        ct_file,
        rt_file,
        "ztdf",
        session_encryption_mechanism=session_encryption_mechanism,
    )
    assert filecmp.cmp(pt_file, rt_file, shallow=False)

    audit_logs.assert_rewrap_success(
        policy_uuid=policy_uuid,
        session_key_type=session_encryption_mechanism,
        since_mark=mark,
    )


def test_mlkem_1024_roundtrip(
    attribute_with_mlkem_1024_key: tuple[Attribute, list[str]],
    key_mlkem_1024: KasKey,
    encrypt_sdk: tdfs.SDK,
    decrypt_sdk: tdfs.SDK,
    pt_file: Path,
    kas_url_km1: str,
    in_focus: set[tdfs.SDK],
    encrypted_tdf: EncryptFactory,
):
    """Encrypt with a pure ML-KEM-1024 managed key, then attempt decrypt.

    See ``test_mlkem_768_roundtrip`` for the decrypt-SDK skip rationale.
    """
    if not in_focus & {encrypt_sdk, decrypt_sdk}:
        pytest.skip("Not in focus")
    pfs = tdfs.get_platform_features()
    pfs.skip_if_unsupported("key_management", "autoconfigure", "mechanism-mlkem")
    encrypt_sdk.skip_if_unsupported(
        "key_management", "autoconfigure", "mechanism-mlkem"
    )
    tdfs.skip_connectrpc_skew(encrypt_sdk, decrypt_sdk, pfs)
    tdfs.skip_hexless_skew(encrypt_sdk, decrypt_sdk)

    attr, key_ids = attribute_with_mlkem_1024_key

    ct_file = encrypted_tdf(
        encrypt_sdk,
        attr_values=attr.value_fqns,
        target_mode=tdfs.select_target_version(encrypt_sdk, decrypt_sdk),
    )

    manifest = tdfs.manifest(ct_file)
    assert len(manifest.encryptionInformation.keyAccess) == 1
    _assert_mlkem_kao(
        manifest.encryptionInformation.keyAccess[0],
        expected_kids=set(key_ids),
        expected_url=kas_url_km1,
        min_ciphertext_size=MLKEM1024_CIPHERTEXT_SIZE,
    )
    der_len = _pem_decoded_len(key_mlkem_1024.key.public_key_ctx.pem)
    assert der_len >= MLKEM1024_ENCAPSULATION_KEY_SIZE, (
        f"public key DER should be >= {MLKEM1024_ENCAPSULATION_KEY_SIZE} bytes, got {der_len}"
    )

    rt_file = encrypted_tdf.rt_file(ct_file, decrypt_sdk)
    decrypt_sdk.decrypt(ct_file, rt_file, "ztdf")
    assert filecmp.cmp(pt_file, rt_file)


@pytest.mark.parametrize("kao_mechanism", ["rsa", "mlkem:768", "mlkem:1024"])
def test_default_session_encryption_mechanism_mlkem_1024(
    kao_mechanism: str,
    request: pytest.FixtureRequest,
    encrypt_sdk: tdfs.SDK,
    decrypt_sdk: tdfs.SDK,
    pt_file: Path,
    in_focus: set[tdfs.SDK],
    encrypted_tdf: EncryptFactory,
    audit_logs: AuditLogAsserter,
):
    """Omitting session encryption mechanism defaults to mlkem:1024 across KAO types.

    Per DSPX-5816, all SDKs default omitted decrypts to mlkem:1024 uniformly
    regardless of the TDF's KAO wrapping mechanism (classical RSA, ML-KEM-768,
    or ML-KEM-1024) -- no per-envelope ML-KEM level inference is performed.
    """
    if not in_focus & {encrypt_sdk, decrypt_sdk}:
        pytest.skip(f"Not in focus: encrypt={encrypt_sdk}, decrypt={decrypt_sdk}")
    pfs = tdfs.get_platform_features()
    pfs.skip_if_unsupported("audit-session-key-type", "session-key-mlkem")
    decrypt_sdk.skip_if_unsupported("session-encryption-mechanism-default-mlkem")

    if kao_mechanism == "rsa":
        attr: Attribute = request.getfixturevalue("attribute_default_rsa")
    else:
        pfs.skip_if_unsupported("key_management", "autoconfigure", "mechanism-mlkem")
        encrypt_sdk.skip_if_unsupported(
            "key_management", "autoconfigure", "mechanism-mlkem"
        )
        fixture_name = (
            "attribute_with_mlkem_768_key"
            if kao_mechanism == "mlkem:768"
            else "attribute_with_mlkem_1024_key"
        )
        attr, _ = request.getfixturevalue(fixture_name)

    tdfs.skip_connectrpc_skew(encrypt_sdk, decrypt_sdk, pfs)
    tdfs.skip_hexless_skew(encrypt_sdk, decrypt_sdk)

    ct_file = encrypted_tdf(
        encrypt_sdk,
        attr_values=attr.value_fqns,
        target_mode=tdfs.select_target_version(encrypt_sdk, decrypt_sdk),
    )

    manifest = tdfs.manifest(ct_file)
    assert len(manifest.encryptionInformation.keyAccess) == 1
    policy_uuid = manifest.encryptionInformation.policy_object.uuid

    mark = audit_logs.mark("before_decrypt")
    rt_file = encrypted_tdf.rt_file(
        ct_file, decrypt_sdk, variant=f"default-mlkem1024-{kao_mechanism}"
    )
    decrypt_sdk.decrypt(ct_file, rt_file, "ztdf")
    assert filecmp.cmp(pt_file, rt_file, shallow=False)

    audit_logs.assert_rewrap_success(
        policy_uuid=policy_uuid,
        session_key_type="mlkem:1024",
        since_mark=mark,
    )


@pytest.fixture(scope="module")
def attribute_with_mlkem_and_ec_keys(
    otdfctl: OpentdfCommandLineTool,
    key_mlkem_768: KasKey,
    managed_key_km2_ec: KasKey,
    otdf_client_scs: SubjectConditionSet,
    temporary_namespace: Namespace,
) -> tuple[Attribute, list[str]]:
    """Create an ALL_OF attribute with both ML-KEM-768 (km1) and EC (km2) keys."""
    return _create_keyed_attribute(
        otdfctl,
        temporary_namespace,
        "mlkem-ec-split-test",
        [("mlkem768", key_mlkem_768), ("ec1", managed_key_km2_ec)],
        otdf_client_scs,
        "mechanism-mlkem",
    )


def _assert_mlkem_ec_split_manifest(
    ct_file: Path,
    expected_kids: set[str],
    mlkem_kid: str,
    kas_url_km1: str,
    kas_url_km2: str,
) -> str:
    """Validate a 2-KAO ML-KEM-768 + EC split manifest and return its policy UUID."""
    manifest = tdfs.manifest(ct_file)
    kaos = manifest.encryptionInformation.keyAccess
    assert len(kaos) == 2

    manifest_kids = {kao.kid for kao in kaos}
    assert manifest_kids == expected_kids, (
        f"Expected key IDs {expected_kids} but got {manifest_kids}"
    )

    manifest_urls = {kao.url for kao in kaos}
    assert manifest_urls == {kas_url_km1, kas_url_km2}, (
        f"Expected KAS URLs {{{kas_url_km1}, {kas_url_km2}}} but got {manifest_urls}"
    )

    mlkem_kao = next(kao for kao in kaos if kao.kid == mlkem_kid)
    _assert_mlkem_kao(
        mlkem_kao,
        expected_kids={mlkem_kid},
        expected_url=kas_url_km1,
        min_ciphertext_size=MLKEM768_CIPHERTEXT_SIZE,
    )
    other_kao = next(kao for kao in kaos if kao.kid != mlkem_kid)
    assert other_kao.type == "ec-wrapped", (
        f"Expected companion KAO to be ec-wrapped, got {other_kao.type!r}"
    )
    return manifest.encryptionInformation.policy_object.uuid


def test_mlkem_mixed_kao_default_session_mechanism(
    attribute_with_mlkem_and_ec_keys: tuple[Attribute, list[str]],
    key_mlkem_768: KasKey,
    encrypt_sdk: tdfs.SDK,
    decrypt_sdk: tdfs.SDK,
    pt_file: Path,
    kas_url_km1: str,
    kas_url_km2: str,
    in_focus: set[tdfs.SDK],
    encrypted_tdf: EncryptFactory,
    audit_logs: AuditLogAsserter,
):
    """Mixed-KAO split-key TDF (ML-KEM-768 + EC) defaults both KAOs to mlkem:1024."""
    if not in_focus & {encrypt_sdk, decrypt_sdk}:
        pytest.skip(f"Not in focus: encrypt={encrypt_sdk}, decrypt={decrypt_sdk}")
    pfs = tdfs.get_platform_features()
    pfs.skip_if_unsupported(
        "key_management",
        "autoconfigure",
        "ecwrap",
        "mechanism-mlkem",
        "audit-session-key-type",
        "session-key-mlkem",
    )
    encrypt_sdk.skip_if_unsupported(
        "key_management", "autoconfigure", "ecwrap", "mechanism-mlkem"
    )
    decrypt_sdk.skip_if_unsupported(
        "ecwrap", "session-encryption-mechanism-default-mlkem"
    )
    tdfs.skip_connectrpc_skew(encrypt_sdk, decrypt_sdk, pfs)
    tdfs.skip_hexless_skew(encrypt_sdk, decrypt_sdk)

    attr, key_ids = attribute_with_mlkem_and_ec_keys
    ct_file = encrypted_tdf(
        encrypt_sdk,
        attr_values=attr.value_fqns,
        target_mode=tdfs.select_target_version(encrypt_sdk, decrypt_sdk),
    )
    policy_uuid = _assert_mlkem_ec_split_manifest(
        ct_file,
        expected_kids=set(key_ids),
        mlkem_kid=key_mlkem_768.key.key_id,
        kas_url_km1=kas_url_km1,
        kas_url_km2=kas_url_km2,
    )

    mark = audit_logs.mark("before_decrypt")
    rt_file = encrypted_tdf.rt_file(ct_file, decrypt_sdk, variant="mixed-default")
    decrypt_sdk.decrypt(ct_file, rt_file, "ztdf")
    assert filecmp.cmp(pt_file, rt_file, shallow=False)

    audit_logs.assert_rewrap_success(
        policy_uuid=policy_uuid,
        session_key_type="mlkem:1024",
        min_count=2,
        since_mark=mark,
    )


@pytest.mark.parametrize("session_encryption_mechanism", ["rsa:2048", "rsa:4096"])
def test_mlkem_mixed_kao_explicit_session_override(
    session_encryption_mechanism: str,
    attribute_with_mlkem_and_ec_keys: tuple[Attribute, list[str]],
    key_mlkem_768: KasKey,
    encrypt_sdk: tdfs.SDK,
    decrypt_sdk: tdfs.SDK,
    pt_file: Path,
    kas_url_km1: str,
    kas_url_km2: str,
    in_focus: set[tdfs.SDK],
    encrypted_tdf: EncryptFactory,
    audit_logs: AuditLogAsserter,
):
    """Explicit rsa:2048/rsa:4096 override applies to both KAOs of a mixed ML-KEM+EC TDF."""
    if not in_focus & {encrypt_sdk, decrypt_sdk}:
        pytest.skip(f"Not in focus: encrypt={encrypt_sdk}, decrypt={decrypt_sdk}")
    pfs = tdfs.get_platform_features()
    required = SESSION_KEY_FEATURES[session_encryption_mechanism]
    pfs.skip_if_unsupported(
        "key_management",
        "autoconfigure",
        "ecwrap",
        "mechanism-mlkem",
        "audit-session-key-type",
        *required,
    )
    encrypt_sdk.skip_if_unsupported(
        "key_management", "autoconfigure", "ecwrap", "mechanism-mlkem"
    )
    decrypt_sdk.skip_if_unsupported("ecwrap", *required)
    tdfs.skip_connectrpc_skew(encrypt_sdk, decrypt_sdk, pfs)
    tdfs.skip_hexless_skew(encrypt_sdk, decrypt_sdk)

    attr, key_ids = attribute_with_mlkem_and_ec_keys
    ct_file = encrypted_tdf(
        encrypt_sdk,
        attr_values=attr.value_fqns,
        target_mode=tdfs.select_target_version(encrypt_sdk, decrypt_sdk),
    )
    policy_uuid = _assert_mlkem_ec_split_manifest(
        ct_file,
        expected_kids=set(key_ids),
        mlkem_kid=key_mlkem_768.key.key_id,
        kas_url_km1=kas_url_km1,
        kas_url_km2=kas_url_km2,
    )

    mark = audit_logs.mark("before_decrypt")
    rt_file = encrypted_tdf.rt_file(
        ct_file, decrypt_sdk, variant=f"mixed-{session_encryption_mechanism}"
    )
    decrypt_sdk.decrypt(
        ct_file,
        rt_file,
        "ztdf",
        session_encryption_mechanism=session_encryption_mechanism,
    )
    assert filecmp.cmp(pt_file, rt_file, shallow=False)

    audit_logs.assert_rewrap_success(
        policy_uuid=policy_uuid,
        session_key_type=session_encryption_mechanism,
        min_count=2,
        since_mark=mark,
    )


def _km3_log_path() -> Path | None:
    """Return km3's log file path from env or auto-discovery, or None if absent."""
    if p := os.getenv("KAS_KM3_LOG_FILE"):
        return Path(p)
    platform_dir = os.getenv("PLATFORM_DIR", "../../platform")
    candidate = Path(platform_dir) / "logs" / "kas-km3.log"
    return candidate if candidate.exists() else None


def _kas_base_url(kas_url: str) -> str:
    parsed = urllib.parse.urlparse(kas_url)
    return f"{parsed.scheme}://{parsed.netloc}"


def _kas_healthz_ok(kas_url: str) -> bool:
    url = f"{_kas_base_url(kas_url)}/healthz"
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return resp.status == 200
    except Exception:
        return False


def _kas_supports_algorithm_at(kas_url: str, algorithm: str) -> bool:
    url = f"{_kas_base_url(kas_url)}/kas.AccessService/PublicKey"
    data = json.dumps({"algorithm": algorithm}).encode()
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status == 200
    except Exception:
        return False


def _km3_mlkem_disabled_reason(kas_url_km3: str) -> str | None:
    """Return None if km3 is reachable and has ML-KEM disabled, else a skip reason.

    In CI (.github/workflows/xtest.yml), kas-km3 is started without
    ``pqc-enabled: true`` (so both ``preview.hybrid_tdf_enabled`` and
    ``preview.mlkem_tdf_enabled`` are false) and with ``log-level: debug``.
    In local environments (e.g. otdf-local), km3 may not be running or may be
    configured with PQC enabled, in which case these tests skip cleanly.
    """
    if not _kas_healthz_ok(kas_url_km3):
        return f"km3 KAS at {kas_url_km3} is not reachable"

    log = _km3_log_path()
    if log and log.exists():
        found_config = False
        try:
            with log.open() as f:
                for line in f:
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if entry.get("msg") == "kas config loaded" and isinstance(
                        entry.get("config"), dict
                    ):
                        found_config = True
                        cfg = entry["config"]
                        preview = cfg.get("preview")
                        preview_dict = preview if isinstance(preview, dict) else {}
                        if (
                            preview_dict.get("mlkem_tdf_enabled") is True
                            or preview_dict.get("hybrid_tdf_enabled") is True
                            or cfg.get("hybrid_tdf_enabled") is True
                        ):
                            return "km3 KAS has ML-KEM/hybrid TDF enabled in kas config"
                    if entry.get(
                        "msg"
                    ) == "kas trust mechanisms initialized" and isinstance(
                        entry.get("mechanisms"), list
                    ):
                        mechs = entry["mechanisms"]
                        if any(
                            isinstance(m, str)
                            and (m.startswith("mlkem:") or m.startswith("hpqt:"))
                            for m in mechs
                        ):
                            return f"km3 KAS advertises PQC mechanisms: {mechs}"
        except OSError:
            pass
        if found_config:
            return None

    # Fallback when km3's debug startup log is unavailable. A PublicKey probe
    # only reports whether a PQC *key* is registered, not whether the ML-KEM
    # rewrap session path is disabled, so it can only prove "enabled".
    for alg in ("mlkem:768", "mlkem:1024", "hpqt:xwing"):
        if _kas_supports_algorithm_at(kas_url_km3, alg):
            return f"km3 KAS advertises PQC public key for {alg}"
    return "cannot confirm km3 has ML-KEM disabled: kas config log unavailable"


@pytest.fixture(scope="module")
def attribute_km3_rsa(
    otdfctl: OpentdfCommandLineTool,
    kas_entry_km3: KasEntry,
    kas_url_km3: str,
    root_key: str,
    otdf_client_scs: SubjectConditionSet,
    temporary_namespace: Namespace,
) -> tuple[Attribute, KasKey]:
    """Create an RSA-2048 managed key and attribute on km3 (ML-KEM-disabled KAS)."""
    tdfs.get_platform_features().skip_if_unsupported("key_management")
    reason = _km3_mlkem_disabled_reason(kas_url_km3)
    if reason is not None:
        pytest.skip(reason)

    key = _get_or_create_key(
        otdfctl, kas_entry_km3, "km3-pqc-fallback-rsa", "rsa:2048", root_key
    )
    attr, _ = _create_keyed_attribute(
        otdfctl,
        temporary_namespace,
        "km3-pqc-fallback",
        [("rsa", key)],
        otdf_client_scs,
    )
    return attr, key


@pytest.fixture(scope="module")
def attribute_km1_and_km3_mixed_kas(
    otdfctl: OpentdfCommandLineTool,
    managed_key_km1_rsa: KasKey,
    kas_entry_km3: KasEntry,
    kas_url_km3: str,
    root_key: str,
    otdf_client_scs: SubjectConditionSet,
    temporary_namespace: Namespace,
) -> tuple[Attribute, KasKey, KasKey]:
    """Create a 2-KAO ALL_OF attribute spanning km1 (ML-KEM-enabled) and km3 (disabled)."""
    tdfs.get_platform_features().skip_if_unsupported("key_management")
    reason = _km3_mlkem_disabled_reason(kas_url_km3)
    if reason is not None:
        pytest.skip(reason)

    km3_key = _get_or_create_key(
        otdfctl, kas_entry_km3, "km3-pqc-fallback-rsa", "rsa:2048", root_key
    )
    attr, _ = _create_keyed_attribute(
        otdfctl,
        temporary_namespace,
        "km1-km3-pqc-fallback",
        [("km1", managed_key_km1_rsa), ("km3", km3_key)],
        otdf_client_scs,
    )
    return attr, managed_key_km1_rsa, km3_key


def test_default_session_mechanism_fallback_on_mlkem_disabled_kas(
    attribute_km3_rsa: tuple[Attribute, KasKey],
    encrypt_sdk: tdfs.SDK,
    decrypt_sdk: tdfs.SDK,
    pt_file: Path,
    kas_url_km3: str,
    in_focus: set[tdfs.SDK],
    encrypted_tdf: EncryptFactory,
    audit_logs: AuditLogAsserter,
):
    """Omitted default mlkem:1024 automatically falls back once to rsa:4096 on km3."""
    if not in_focus & {encrypt_sdk, decrypt_sdk}:
        pytest.skip(f"Not in focus: encrypt={encrypt_sdk}, decrypt={decrypt_sdk}")
    pfs = tdfs.get_platform_features()
    pfs.skip_if_unsupported("key_management", "autoconfigure")
    encrypt_sdk.skip_if_unsupported("key_management", "autoconfigure")
    decrypt_sdk.skip_if_unsupported("session-encryption-mechanism-default-mlkem")
    tdfs.skip_connectrpc_skew(encrypt_sdk, decrypt_sdk, pfs)
    tdfs.skip_hexless_skew(encrypt_sdk, decrypt_sdk)

    attr, key = attribute_km3_rsa
    ct_file = encrypted_tdf(
        encrypt_sdk,
        attr_values=attr.value_fqns,
        target_mode=tdfs.select_target_version(encrypt_sdk, decrypt_sdk),
    )

    manifest = tdfs.manifest(ct_file)
    (kao,) = manifest.encryptionInformation.keyAccess
    assert kao.url == kas_url_km3
    assert kao.kid == key.key.key_id
    policy_uuid = manifest.encryptionInformation.policy_object.uuid

    mark = audit_logs.mark("before_decrypt")
    rt_file = encrypted_tdf.rt_file(ct_file, decrypt_sdk, variant="km3-fallback")
    decrypt_sdk.decrypt(ct_file, rt_file, "ztdf")
    assert filecmp.cmp(pt_file, rt_file, shallow=False)

    if "audit-session-key-type" in pfs.features:
        audit_logs.assert_rewrap_success(
            policy_uuid=policy_uuid,
            key_id=key.key.key_id,
            session_key_type="rsa:4096",
            since_mark=mark,
        )
    else:
        audit_logs.assert_rewrap_success(
            policy_uuid=policy_uuid,
            key_id=key.key.key_id,
            since_mark=mark,
        )


def test_explicit_mlkem_fails_closed_on_mlkem_disabled_kas(
    attribute_km3_rsa: tuple[Attribute, KasKey],
    encrypt_sdk: tdfs.SDK,
    decrypt_sdk: tdfs.SDK,
    kas_url_km3: str,
    in_focus: set[tdfs.SDK],
    encrypted_tdf: EncryptFactory,
):
    """Explicit session_encryption_mechanism='mlkem:1024' fails closed on km3."""
    if not in_focus & {encrypt_sdk, decrypt_sdk}:
        pytest.skip(f"Not in focus: encrypt={encrypt_sdk}, decrypt={decrypt_sdk}")
    pfs = tdfs.get_platform_features()
    pfs.skip_if_unsupported("key_management", "autoconfigure")
    encrypt_sdk.skip_if_unsupported("key_management", "autoconfigure")
    decrypt_sdk.skip_if_unsupported("session-key-mlkem")
    tdfs.skip_connectrpc_skew(encrypt_sdk, decrypt_sdk, pfs)
    tdfs.skip_hexless_skew(encrypt_sdk, decrypt_sdk)

    attr, key = attribute_km3_rsa
    ct_file = encrypted_tdf(
        encrypt_sdk,
        attr_values=attr.value_fqns,
        target_mode=tdfs.select_target_version(encrypt_sdk, decrypt_sdk),
    )

    manifest = tdfs.manifest(ct_file)
    (kao,) = manifest.encryptionInformation.keyAccess
    assert kao.url == kas_url_km3
    assert kao.kid == key.key.key_id

    rt_file = encrypted_tdf.rt_file(
        ct_file, decrypt_sdk, variant="km3-explicit-mlkem-fail"
    )
    with pytest.raises(subprocess.CalledProcessError):
        decrypt_sdk.decrypt(
            ct_file,
            rt_file,
            "ztdf",
            expect_error=True,
            session_encryption_mechanism="mlkem:1024",
        )


def test_mixed_kas_independent_session_mechanism_fallback(
    attribute_km1_and_km3_mixed_kas: tuple[Attribute, KasKey, KasKey],
    encrypt_sdk: tdfs.SDK,
    decrypt_sdk: tdfs.SDK,
    pt_file: Path,
    kas_url_km1: str,
    kas_url_km3: str,
    in_focus: set[tdfs.SDK],
    encrypted_tdf: EncryptFactory,
    audit_logs: AuditLogAsserter,
):
    """Per-KAS fallback: km1 succeeds with mlkem:1024 while km3 falls back to rsa:4096."""
    if not in_focus & {encrypt_sdk, decrypt_sdk}:
        pytest.skip(f"Not in focus: encrypt={encrypt_sdk}, decrypt={decrypt_sdk}")
    pfs = tdfs.get_platform_features()
    pfs.skip_if_unsupported(
        "key_management",
        "autoconfigure",
        "audit-session-key-type",
        "session-key-mlkem",
    )
    encrypt_sdk.skip_if_unsupported("key_management", "autoconfigure")
    decrypt_sdk.skip_if_unsupported("session-encryption-mechanism-default-mlkem")
    tdfs.skip_connectrpc_skew(encrypt_sdk, decrypt_sdk, pfs)
    tdfs.skip_hexless_skew(encrypt_sdk, decrypt_sdk)

    attr, km1_key, km3_key = attribute_km1_and_km3_mixed_kas
    ct_file = encrypted_tdf(
        encrypt_sdk,
        attr_values=attr.value_fqns,
        target_mode=tdfs.select_target_version(encrypt_sdk, decrypt_sdk),
    )

    manifest = tdfs.manifest(ct_file)
    kaos = manifest.encryptionInformation.keyAccess
    assert len(kaos) == 2
    assert {kao.url for kao in kaos} == {kas_url_km1, kas_url_km3}
    policy_uuid = manifest.encryptionInformation.policy_object.uuid

    mark = audit_logs.mark("before_decrypt")
    rt_file = encrypted_tdf.rt_file(ct_file, decrypt_sdk, variant="km1-km3-fallback")
    decrypt_sdk.decrypt(ct_file, rt_file, "ztdf")
    assert filecmp.cmp(pt_file, rt_file, shallow=False)

    audit_logs.assert_rewrap_success(
        policy_uuid=policy_uuid,
        key_id=km1_key.key.key_id,
        session_key_type="mlkem:1024",
        since_mark=mark,
    )
    audit_logs.assert_rewrap_success(
        policy_uuid=policy_uuid,
        key_id=km3_key.key.key_id,
        session_key_type="rsa:4096",
        since_mark=mark,
    )

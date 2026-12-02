"""Offline tests for the assertion binding checks in assertions.py.

No platform, no SDK, no subprocess. ``assert_bound`` re-derives every binding
the SDKs write; if it quietly accepted a bad one, the assertion tests in
``test_tdf_assertions.py`` would pass for the wrong reason. So each case here
signs a manifest independently, the way the SDKs do, and checks that the
helper accepts it and rejects each kind of damage.
"""

import base64
import copy
import hashlib
import hmac
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.x509.oid import NameOID

import assertions

HS256_KEY = base64.b64encode(b"0123456789abcdef0123456789abcdef").decode()
RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
RSA_PUBLIC_PEM = (
    RSA_KEY.public_key()
    .public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    .decode()
)
KEYS = assertions.AssertionVerificationKeys(
    keys={
        "hs": assertions.AssertionKey(alg="HS256", key=HS256_KEY),
        "rs": assertions.AssertionKey(alg="RS256", key=RSA_PUBLIC_PEM),
    }
)


def _b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _sign(
    alg: str, claims: dict[str, str], extra_header: dict[str, Any] | None = None
) -> str:
    header = _b64url(
        json.dumps({"alg": alg, "typ": "JWT", **(extra_header or {})}).encode()
    )
    payload = _b64url(json.dumps(claims).encode())
    signing_input = f"{header}.{payload}".encode()
    if alg == "HS256":
        sig = hmac.new(HS256_KEY.encode(), signing_input, hashlib.sha256).digest()
    else:
        sig = RSA_KEY.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{header}.{payload}.{_b64url(sig)}"


def _manifest(schema_version: str | None) -> dict[str, Any]:
    """A manifest with two segments and an HS256 and an RS256 assertion."""
    digests = [hashlib.sha256(b"one").digest(), hashlib.sha256(b"two").digest()]
    if schema_version is None:
        # 4.2.2 segment hashes are base64 of the hex text.
        digests = [d.hex().encode() for d in digests]
    manifest: dict[str, Any] = {
        "encryptionInformation": {
            "integrityInformation": {
                "segments": [{"hash": base64.b64encode(d).decode()} for d in digests]
            }
        },
        "assertions": [],
    }
    if schema_version:
        manifest["schemaVersion"] = schema_version
    for id, alg in (("hs", "HS256"), ("rs", "RS256")):
        assertion: dict[str, Any] = {
            "id": id,
            "type": "handling",
            "scope": "tdo",
            "appliesToState": "encrypted",
            "statement": {"format": "json", "schema": "urn:x", "value": '{"a":"b"}'},
        }
        h = assertions.assertion_hash(assertion)
        claims = {
            "assertionHash": h,
            "assertionSig": assertions.assertion_sig(manifest, h),
        }
        assertion["binding"] = {"method": "jws", "signature": _sign(alg, claims)}
        manifest["assertions"].append(assertion)
    return manifest


def _expected(manifest: dict[str, Any]) -> list[assertions.Assertion]:
    return [
        assertions.Assertion.model_validate(
            {k: v for k, v in a.items() if k != "binding"}
        )
        for a in manifest["assertions"]
    ]


@pytest.mark.parametrize("schema_version", ["4.3.0", None])
def test_accepts_a_correct_binding(schema_version: str | None):
    manifest = _manifest(schema_version)
    assertions.assert_bound(manifest, _expected(manifest), KEYS)


def test_legacy_and_current_bind_differently():
    """The schemaVersion switch is load-bearing, not decorative."""
    h = "00" * 32
    current = _manifest("4.3.0")
    legacy = copy.deepcopy(current)
    del legacy["schemaVersion"]
    assert assertions.assertion_sig(current, h) != assertions.assertion_sig(legacy, h)


def _set_statement(m: dict[str, Any]) -> None:
    m["assertions"][0]["statement"]["value"] = "tampered"


def _break_signature(m: dict[str, Any]) -> None:
    binding = m["assertions"][1]["binding"]
    binding["signature"] = binding["signature"][:-4] + "AAAA"


def _leak_key(m: dict[str, Any]) -> None:
    m["assertions"][0]["signingKey"] = {"alg": "HS256", "key": HS256_KEY}


def _drop(m: dict[str, Any]) -> None:
    del m["assertions"][1]


def _drop_binding(m: dict[str, Any]) -> None:
    del m["assertions"][0]["binding"]


def _change_segment(m: dict[str, Any]) -> None:
    segments = m["encryptionInformation"]["integrityInformation"]["segments"]
    segments[0]["hash"] = base64.b64encode(b"\0" * 32).decode()


@pytest.mark.parametrize(
    "damage, message",
    [
        (_set_statement, "altered on write"),
        (_break_signature, "does not verify"),
        (_leak_key, "leaked its signing key"),
        (_drop, "missing from manifest"),
        (_drop_binding, "invalid-binding"),
        (_change_segment, "does not bind this payload"),
    ],
)
def test_rejects_damage(damage: Callable[[dict[str, Any]], None], message: str):
    manifest = _manifest("4.3.0")
    expected = _expected(manifest)
    damage(manifest)
    with pytest.raises((AssertionError, ValueError), match=message):
        assertions.assert_bound(manifest, expected, KEYS)


def test_unkeyed_assertion_must_be_hs256():
    """An assertion with no key of its own is signed with the payload key."""
    manifest = _manifest("4.3.0")
    with pytest.raises(AssertionError, match="must be HS256"):
        assertions.assert_bound(
            manifest,
            _expected(manifest),
            assertions.AssertionVerificationKeys(keys={"hs": KEYS.keys["hs"]}),
        )


def _rsa_jwk(key: rsa.RSAPublicKey) -> dict[str, Any]:
    numbers = key.public_numbers()
    return {
        "kty": "RSA",
        "n": _b64url(numbers.n.to_bytes((numbers.n.bit_length() + 7) // 8, "big")),
        "e": _b64url(numbers.e.to_bytes((numbers.e.bit_length() + 7) // 8, "big")),
    }


def _ec_jwk() -> dict[str, Any]:
    numbers = ec.generate_private_key(ec.SECP256R1()).public_key().public_numbers()
    return {
        "kty": "EC",
        "crv": "P-256",
        "x": _b64url(numbers.x.to_bytes(32, "big")),
        "y": _b64url(numbers.y.to_bytes(32, "big")),
    }


@pytest.mark.parametrize("utility", [False, True], ids=["verifier", "assert_bound"])
@pytest.mark.parametrize(
    "jwk, reason",
    [
        pytest.param(_rsa_jwk(RSA_KEY.public_key()), None, id="selected-rsa"),
        pytest.param(
            _rsa_jwk(
                rsa.generate_private_key(
                    public_exponent=65537, key_size=2048
                ).public_key()
            ),
            "signer-not-permitted",
            id="different-rsa",
        ),
        pytest.param(_ec_jwk(), "signer-not-permitted", id="valid-ec"),
        pytest.param({"kty": "EC"}, "invalid-embedded-key", id="missing-ec-members"),
        pytest.param(
            {"kty": "RSA", "n": "AA", "e": "AA"}, "invalid-embedded-key", id="zero-rsa"
        ),
        pytest.param({"kty": "RSA"}, "invalid-embedded-key", id="missing-rsa-members"),
        pytest.param(
            {**_rsa_jwk(RSA_KEY.public_key()), "e": "Ag"},
            "invalid-embedded-key",
            id="even-exponent",
        ),
        pytest.param(
            {"kty": "RSA", "n": "Aw", "e": "Aw"},
            "invalid-embedded-key",
            id="exponent-equals-modulus",
        ),
        pytest.param(
            {**_rsa_jwk(RSA_KEY.public_key()), "n": "%%%"},
            "invalid-embedded-key",
            id="invalid-base64",
        ),
        pytest.param(
            {**_rsa_jwk(RSA_KEY.public_key()), "e": "AAEAAQ"},
            "invalid-embedded-key",
            id="leading-zero-integer",
        ),
        pytest.param(
            {**_rsa_jwk(RSA_KEY.public_key()), "d": "AQ"},
            "invalid-embedded-key",
            id="private-rsa",
        ),
        pytest.param(
            {"kty": "EC", "crv": "P-256", "x": "AA", "y": "AA"},
            "invalid-embedded-key",
            id="short-ec-coordinates",
        ),
        pytest.param(
            {
                "kty": "EC",
                "crv": "P-256",
                "x": _b64url(bytes(32)),
                "y": _b64url(bytes(32)),
            },
            "invalid-embedded-key",
            id="point-off-curve",
        ),
        pytest.param(
            {"kty": "oct", "k": "AQ"}, "invalid-embedded-key", id="symmetric-key"
        ),
        pytest.param({"kty": "unknown"}, "invalid-embedded-key", id="unknown-key-type"),
    ],
)
def test_embedded_jwk_validation(
    jwk: dict[str, Any], reason: str | None, utility: bool
):
    manifest = _manifest("4.3.0")
    assertion = manifest["assertions"][1]
    claims = assertions.parse_jws(assertion["binding"]["signature"]).claims
    assertion["binding"]["signature"] = _sign("RS256", claims, {"jwk": jwk})

    def verify():
        if utility:
            assertions.assert_bound(manifest, _expected(manifest), KEYS)
        else:
            assertions.verify_assertion_binding(
                assertion,
                assertions.VerificationKey("RS256", RSA_KEY.public_key()),
                hashlib.sha256(b"one").digest() + hashlib.sha256(b"two").digest(),
                legacy=False,
            )

    if reason is None:
        verify()
    elif utility:
        with pytest.raises(AssertionError, match=f"reason={reason}:"):
            verify()
    else:
        with pytest.raises(assertions.AssertionFailure) as failure:
            verify()
        assert failure.value.reason == reason


@pytest.mark.parametrize(
    "raw",
    [
        '{"SchemaVersion":"4.3.0"}',
        '{"payload":{"URL":"https://example.com"}}',
        '{"encryptionInformation":{"Policy":{}}}',
        '{"encryptionInformation":{"keyAccess":[{"WrappedKey":"x"}]}}',
        '{"encryptionInformation":{"keyAccess":[{"policyBinding":{"Hash":"x"}}]}}',
        '{"encryptionInformation":{"method":{"Algorithm":"x"}}}',
        '{"encryptionInformation":{"integrityInformation":{"Segments":[]}}}',
        '{"encryptionInformation":{"integrityInformation":{"rootSignature":{"Sig":"x"}}}}',
        '{"encryptionInformation":{"integrityInformation":{"segments":[{"Hash":"x"}]}}}',
        '{"assertions":[{"ID":"x"}]}',
    ],
)
def test_manifest_rejects_modelled_case_variants(raw: str):
    with pytest.raises(assertions.AssertionFailure) as failure:
        assertions.parse_manifest(raw)
    assert failure.value.reason == "ambiguous-member"


@pytest.mark.parametrize("name", ["Extra", "\u212a"])
def test_manifest_rejects_case_variant_pairs(name: str):
    original = "extra" if name == "Extra" else "k"
    with pytest.raises(assertions.AssertionFailure) as failure:
        assertions.parse_manifest(json.dumps({original: 1, name: 2}))
    assert failure.value.reason == "ambiguous-member"


def test_legacy_is_streamable_exception_still_rejects_pair():
    assertions.parse_manifest(
        '{"encryptionInformation":{"method":{"IsStreamable":true}}}'
    )
    with pytest.raises(assertions.AssertionFailure) as failure:
        assertions.parse_manifest(
            '{"encryptionInformation":{"method":{"IsStreamable":true,"isStreamable":false}}}'
        )
    assert failure.value.reason == "ambiguous-member"


def _self_signed_der() -> bytes:
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test")])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(RSA_KEY.public_key())
        .serial_number(1)
        .not_valid_before(datetime.now(UTC))
        .not_valid_after(datetime.now(UTC) + timedelta(days=1))
        .sign(RSA_KEY, hashes.SHA256())
    )
    return certificate.public_bytes(serialization.Encoding.DER)


def test_embedded_x5c_rejects_malformed_intermediate():
    leaf = base64.b64encode(_self_signed_der()).decode()
    manifest = _manifest("4.3.0")
    assertion = manifest["assertions"][1]
    claims = assertions.parse_jws(assertion["binding"]["signature"]).claims
    assertion["binding"]["signature"] = _sign("RS256", claims, {"x5c": [leaf, "%%%"]})
    with pytest.raises(assertions.AssertionFailure) as failure:
        assertions.verify_assertion_binding(
            assertion,
            assertions.VerificationKey("RS256", RSA_KEY.public_key()),
            hashlib.sha256(b"one").digest() + hashlib.sha256(b"two").digest(),
            legacy=False,
        )
    assert failure.value.reason == "invalid-embedded-key"


@pytest.mark.parametrize("utility", [False, True], ids=["verifier", "assert_bound"])
def test_embedded_x5c_rejects_unsupported_leaf_public_key(utility: bool):
    der = _self_signed_der()
    # Replace the rsaEncryption SPKI OID (1.2.840.113549.1.1.1) with an unknown OID
    # so DER parsing succeeds and leaf.public_key() raises UnsupportedAlgorithm.
    rsa_oid = bytes.fromhex("06092a864886f70d010101")
    unknown_oid = bytes.fromhex("06092a864886f70d01017f")
    assert der.count(rsa_oid) == 1
    leaf = base64.b64encode(der.replace(rsa_oid, unknown_oid, 1)).decode()

    manifest = _manifest("4.3.0")
    assertion = manifest["assertions"][1]
    claims = assertions.parse_jws(assertion["binding"]["signature"]).claims
    assertion["binding"]["signature"] = _sign("RS256", claims, {"x5c": [leaf]})

    if utility:
        with pytest.raises(AssertionError, match="reason=invalid-embedded-key:"):
            assertions.assert_bound(manifest, _expected(manifest), KEYS)
    else:
        with pytest.raises(assertions.AssertionFailure) as failure:
            assertions.verify_assertion_binding(
                assertion,
                assertions.VerificationKey("RS256", RSA_KEY.public_key()),
                hashlib.sha256(b"one").digest() + hashlib.sha256(b"two").digest(),
                legacy=False,
            )
        assert failure.value.reason == "invalid-embedded-key"


@pytest.mark.parametrize("use_keys", [True, False], ids=["keyed", "unkeyed"])
def test_assert_bound_rejects_case_variant_member_names(use_keys: bool):
    manifest = _manifest("4.3.0")
    if not use_keys:
        # Keep only the HS256 assertion so the unkeyed path exercises the
        # binding check rather than failing the HS256-only check first.
        manifest["assertions"] = [manifest["assertions"][0]]
    assertion = manifest["assertions"][0]
    assertion["ID"] = assertion["id"]
    h = assertions.assertion_hash(assertion)
    claims = {
        "assertionHash": h,
        "assertionSig": assertions.assertion_sig(manifest, h),
    }
    assertion["binding"]["signature"] = _sign("HS256", claims)

    with pytest.raises(AssertionError, match="reason=ambiguous-member:"):
        assertions.assert_bound(
            manifest, _expected(manifest), KEYS if use_keys else None
        )

"""Offline checks for creating or reusing public keys in the KAS registry."""

import base64
from unittest.mock import Mock

import pytest

from abac import (
    KasEntry,
    KasKey,
    KasKeyResponseKeyDetails,
    KasKeyResponsePublicKeyContext,
    KasPublicKey,
)
from otdfctl import OpentdfCommandLineTool, normalized_pem

pytestmark = pytest.mark.no_audit_logs

PEM = "-----BEGIN PUBLIC KEY-----\nQUJDRA==\n-----END PUBLIC KEY-----\n"
WRAPPED = base64.encodebytes(PEM.replace("QUJD", "QU\r\n JD").encode()).decode()


def test_normalized_pem_ignores_wrapping_and_whitespace():
    assert normalized_pem(WRAPPED) == normalized_pem(PEM.strip())
    assert normalized_pem(PEM.lower()) != normalized_pem(PEM)


def registry_key(uri: str, pem: str) -> KasKey:
    return KasKey(
        kas_id="kas",
        kas_uri=uri,
        key=KasKeyResponseKeyDetails(
            id="key",
            key_id="r1",
            key_algorithm=1,
            key_mode=4,
            key_status=1,
            public_key_ctx=KasKeyResponsePublicKeyContext(pem=pem),
        ),
    )


@pytest.mark.parametrize(
    "path", ["existing", "created", "already_exists", "unique field violation"]
)
@pytest.mark.parametrize("matches", [True, False], ids=["same-pem", "different-pem"])
def test_public_key_registration(
    monkeypatch: pytest.MonkeyPatch, path: str, matches: bool
):
    cli = OpentdfCommandLineTool(__file__)
    kas = KasEntry(id="kas", uri="https://example.org/kas", public_key=None)
    requested = KasPublicKey(
        kid="r1", pem=WRAPPED if path == "created" else PEM, algStr="rsa:2048"
    )
    candidate = registry_key(
        kas.uri, WRAPPED if matches else PEM.replace("QUJD", "REVG")
    )
    entries = [registry_key("https://other.example.org/kas", PEM), candidate]
    lists = [entries] if path == "existing" else [[], entries]
    monkeypatch.setattr(cli, "kas_registry_keys_list", Mock(side_effect=lists))
    popen = Mock()
    monkeypatch.setattr("otdfctl.subprocess.Popen", popen)
    process = popen.return_value
    process.returncode = 0 if path == "created" else 1
    process.communicate.return_value = (
        (candidate.model_dump_json().encode(), b"")
        if path == "created"
        else (b"", path.encode())
    )

    if matches:
        assert cli.kas_registry_create_public_key_only(kas, requested) == candidate
    else:
        with pytest.raises(ValueError, match="kid=r1 PEM mismatch"):
            cli.kas_registry_create_public_key_only(kas, requested)
    if path == "existing":
        popen.assert_not_called()
    elif path == "created":
        encoded = "".join(WRAPPED.split())
        assert f"--public-key-pem={encoded}" in popen.call_args.args[0]

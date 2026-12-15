"""Unit tests for the SDK CLI command builders in ``tdfs.py``.

``SDK.encrypt_command`` / ``SDK.decrypt_command`` are the single definition of
the ``XT_WITH_*`` contract: both ``SDK.encrypt``/``SDK.decrypt`` and the
benchmark harness build their invocations through them. Pinning the argv and
env here means a change to that contract shows up as a failing assertion
rather than as a benchmark silently measuring a different operation than the
functional suite.

No platform and no real SDK -- the builders only need ``cli.sh`` to exist, so
these run against a stub tree in ``tmp_path``.
"""

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

import tdfs

pytestmark = pytest.mark.units


@pytest.fixture
def sdk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tdfs.SDK:
    """An SDK pointing at a stub ``cli.sh`` in a temporary dist tree."""
    cli = tmp_path / "sdk" / "go" / "dist" / "main" / "cli.sh"
    cli.parent.mkdir(parents=True)
    cli.write_text("#!/bin/sh\nexit 0\n")
    monkeypatch.chdir(tmp_path)
    return tdfs.SDK("go", "main")


class TestEncryptCommand:
    def test_positional_arguments(self, sdk: tdfs.SDK):
        argv, _ = sdk.encrypt_command(Path("in.txt"), Path("out.tdf"))
        assert argv == [sdk.path, "encrypt", "in.txt", "out.tdf", "ztdf"]

    def test_mime_type_defaults_on(self, sdk: tdfs.SDK):
        _, env = sdk.encrypt_command(Path("in.txt"), Path("out.tdf"))
        assert env == {"XT_WITH_MIME_TYPE": "application/octet-stream"}

    def test_empty_mime_type_omits_the_variable(self, sdk: tdfs.SDK):
        _, env = sdk.encrypt_command(Path("in.txt"), Path("out.tdf"), mime_type="")
        assert "XT_WITH_MIME_TYPE" not in env

    def test_attributes_are_comma_joined(self, sdk: tdfs.SDK):
        _, env = sdk.encrypt_command(
            Path("in.txt"),
            Path("out.tdf"),
            attr_values=[
                "https://e.com/attr/a/value/1",
                "https://e.com/attr/b/value/2",
            ],
        )
        assert env["XT_WITH_ATTRIBUTES"] == (
            "https://e.com/attr/a/value/1,https://e.com/attr/b/value/2"
        )

    def test_empty_attribute_list_omits_the_variable(self, sdk: tdfs.SDK):
        _, env = sdk.encrypt_command(Path("in.txt"), Path("out.tdf"), attr_values=[])
        assert "XT_WITH_ATTRIBUTES" not in env

    def test_assertions(self, sdk: tdfs.SDK):
        _, env = sdk.encrypt_command(
            Path("in.txt"), Path("out.tdf"), assert_value="[{}]"
        )
        assert env["XT_WITH_ASSERTIONS"] == "[{}]"

    def test_target_mode(self, sdk: tdfs.SDK):
        _, env = sdk.encrypt_command(
            Path("in.txt"), Path("out.tdf"), target_mode="4.3.0"
        )
        assert env["XT_WITH_TARGET_MODE"] == "4.3.0"


class TestDecryptCommand:
    def test_positional_arguments(self, sdk: tdfs.SDK):
        argv, env = sdk.decrypt_command(Path("in.tdf"), Path("out.txt"))
        assert argv == [sdk.path, "decrypt", "in.tdf", "out.txt", "ztdf"]
        assert env == {}, "a plain decrypt sets no XT_WITH_* overrides"

    def test_assertion_verification_keys(self, sdk: tdfs.SDK):
        _, env = sdk.decrypt_command(
            Path("in.tdf"), Path("out.txt"), assert_keys="{keys}"
        )
        assert env["XT_WITH_ASSERTION_VERIFICATION_KEYS"] == "{keys}"

    def test_verify_assertions_only_set_when_disabled(self, sdk: tdfs.SDK):
        _, on = sdk.decrypt_command(Path("in.tdf"), Path("out.txt"))
        _, off = sdk.decrypt_command(
            Path("in.tdf"), Path("out.txt"), verify_assertions=False
        )
        assert "XT_WITH_VERIFY_ASSERTIONS" not in on
        assert off["XT_WITH_VERIFY_ASSERTIONS"] == "false"

    def test_session_encryption_mechanism(self, sdk: tdfs.SDK):
        _, env = sdk.decrypt_command(
            Path("in.tdf"), Path("out.txt"), session_encryption_mechanism="mlkem:1024"
        )
        assert env["XT_WITH_SESSION_ENCRYPTION_MECHANISM"] == "mlkem:1024"
        assert env["XT_WITH_SESSION_KEY_ALGORITHM"] == "mlkem:1024"

    def test_legacy_positional_decrypt_with_installed_shim(self, sdk: tdfs.SDK):
        _write_executable(
            Path(sdk.path),
            '#!/bin/sh\nprintf "%s %s" "$XT_WITH_SESSION_KEY_ALGORITHM" '
            '"$XT_WITH_PLAINTEXT_RANGE" > "$3"\n',
        )
        ct, rt = Path("in.tdf"), Path("out.txt")
        _, env = sdk.decrypt_command(
            ct, rt, "ztdf", "", True, "", False, "mlkem:768", (0, 64)
        )
        assert env["XT_WITH_PLAINTEXT_RANGE"] == "0:64"
        sdk.decrypt(ct, rt, "ztdf", "", True, False, "", False, "mlkem:768", (0, 64))
        assert rt.read_text() == "mlkem:768 0:64"

    def test_session_key_algorithm_alias(self, sdk: tdfs.SDK):
        _, env = sdk.decrypt_command(
            Path("in.tdf"), Path("out.txt"), session_key_algorithm="mlkem:768"
        )
        assert env["XT_WITH_SESSION_ENCRYPTION_MECHANISM"] == "mlkem:768"

    def test_session_encryption_mechanism_same_alias_value_accepted(
        self, sdk: tdfs.SDK
    ):
        _, env = sdk.decrypt_command(
            Path("in.tdf"),
            Path("out.txt"),
            session_encryption_mechanism="rsa:4096",
            session_key_algorithm="rsa:4096",
        )
        assert env["XT_WITH_SESSION_ENCRYPTION_MECHANISM"] == "rsa:4096"

    def test_session_encryption_mechanism_conflicting_alias_raises(self, sdk: tdfs.SDK):
        with pytest.raises(ValueError, match="Conflicting"):
            sdk.decrypt_command(
                Path("in.tdf"),
                Path("out.txt"),
                session_encryption_mechanism="mlkem:1024",
                session_key_algorithm="rsa:4096",
            )

    def test_kas_allowlist(self, sdk: tdfs.SDK):
        _, env = sdk.decrypt_command(
            Path("in.tdf"),
            Path("out.txt"),
            kasallowlist="http://localhost:8080",
            ignore_kas_allowlist=True,
        )
        assert env["XT_WITH_KAS_ALLOWLIST"] == "http://localhost:8080"
        assert env["XT_WITH_IGNORE_KAS_ALLOWLIST"] == "true"


class TestDeterminism:
    def test_builders_are_pure(self, sdk: tdfs.SDK):
        # The benchmark builds a command once and runs it many times; a
        # builder that mutated shared state would make round N differ from
        # round 1 and show up as a phantom regression.
        args = (Path("in.txt"), Path("out.tdf"))
        kwargs = {"container": "ztdf", "attr_values": ["a"]}
        first = sdk.encrypt_command(*args, **kwargs)
        second = sdk.encrypt_command(*args, **kwargs)
        assert first == second

    def test_no_side_effects_on_the_filesystem(self, sdk: tdfs.SDK, tmp_path: Path):
        sdk.encrypt_command(Path("in.txt"), Path("out.tdf"))
        sdk.decrypt_command(Path("in.tdf"), Path("out.txt"))
        assert not (tmp_path / "out.tdf").exists()
        assert not (tmp_path / "out.txt").exists()


_XTEST_ROOT = Path(__file__).resolve().parent


def _write_executable(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _setup_shim_workspace(tmp_path: Path, sdk_lang: str) -> tuple[Path, Path]:
    """Create a minimal xtest root with a copy of sdk/<lang>/cli.sh."""
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "xtest"\n')
    (tmp_path / "test.env").write_text(
        "PLATFORMURL=http://localhost:8080\n"
        "PLATFORMENDPOINT=localhost:8080\n"
        "KASURL=http://localhost:8080/kas\n"
        "KCFULLURL=http://localhost:8888/auth/realms/opentdf\n"
        "CLIENTID=opentdf\n"
        "CLIENTSECRET=secret\n"
    )
    dist_dir = tmp_path / "sdk" / sdk_lang / "dist" / "test"
    dist_dir.mkdir(parents=True)
    cli_sh = dist_dir / "cli.sh"
    shutil.copy2(_XTEST_ROOT / "sdk" / sdk_lang / "cli.sh", cli_sh)
    return cli_sh, dist_dir


class TestCliShimSessionEncryptionMechanism:
    """Offline tests for backward-compatible session-encryption-mechanism routing in cli.sh."""

    @pytest.mark.parametrize(
        ("supports_new_flag", "expected_flag"),
        [
            (True, "--session-encryption-mechanism"),
            (False, "--session-key-algorithm"),
        ],
    )
    def test_go_shim_routes_flag_and_guards_values(
        self, tmp_path: Path, supports_new_flag: bool, expected_flag: str
    ):
        cli_sh, dist_dir = _setup_shim_workspace(tmp_path, "go")
        flag_help = (
            "--session-encryption-mechanism (rsa:2048, rsa:4096, mlkem:1024)"
            if supports_new_flag
            else "--session-key-algorithm (rsa:2048, mlkem:768, mlkem:1024)"
        )
        args_file = tmp_path / "go-args.txt"
        _write_executable(
            dist_dir / "otdfctl",
            "#!/usr/bin/env bash\n"
            'if [[ "$1" == "help" && "$2" == "decrypt" ]]; then\n'
            f"  echo '{flag_help}'\n"
            "  exit 0\n"
            "fi\n"
            'if [[ "$1" == "--version" ]]; then\n'
            '  echo \'{"supported_features":["session-key-mlkem","session-encryption-mechanism-default-mlkem","session-key-rsa4096"]}\'\n'
            "  exit 0\n"
            "fi\n"
            f'printf "%s\\n" "$@" > "{args_file}"\n',
        )

        env = dict(os.environ)
        env["XT_WITH_SESSION_ENCRYPTION_MECHANISM"] = "mlkem:1024"
        res = subprocess.run(
            [str(cli_sh), "decrypt", "in.tdf", "out.txt", "ztdf"],
            env=env,
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, res.stderr
        captured = args_file.read_text().splitlines()
        assert expected_flag in captured
        assert captured[captured.index(expected_flag) + 1] == "mlkem:1024"

        # Pre-flight guard rejects algorithms not listed in `help decrypt`.
        env["XT_WITH_SESSION_ENCRYPTION_MECHANISM"] = "hpqt:xwing"
        bad = subprocess.run(
            [str(cli_sh), "decrypt", "in.tdf", "out.txt", "ztdf"],
            env=env,
            capture_output=True,
            text=True,
        )
        assert bad.returncode != 0
        assert "does not list session encryption mechanism" in bad.stderr

        # Supports probes check --version --json supported_features.
        for feat in (
            "session-key-mlkem",
            "session-encryption-mechanism-default-mlkem",
            "session-key-rsa4096",
        ):
            sup = subprocess.run(
                [str(cli_sh), "supports", feat], capture_output=True, text=True
            )
            assert sup.returncode == 0, f"expected {feat} supported: {sup.stderr}"

    def test_go_shim_legacy_session_key_mlkem_falls_back_to_help(self, tmp_path: Path):
        cli_sh, dist_dir = _setup_shim_workspace(tmp_path, "go")
        _write_executable(
            dist_dir / "otdfctl",
            "#!/usr/bin/env bash\n"
            'if [[ "$1" == "--version" ]]; then\n'
            '  echo \'{"sdk_version":"0.36.0"}\'\n'
            "  exit 0\n"
            "fi\n"
            'if [[ "$1" == "help" && "$2" == "decrypt" ]]; then\n'
            "  echo '--session-key-algorithm (rsa:2048, mlkem:768, mlkem:1024)'\n"
            "  exit 0\n"
            "fi\n",
        )
        assert (
            subprocess.run([str(cli_sh), "supports", "session-key-mlkem"]).returncode
            == 0
        )
        assert (
            subprocess.run(
                [str(cli_sh), "supports", "session-encryption-mechanism-default-mlkem"]
            ).returncode
            != 0
        )
        assert (
            subprocess.run([str(cli_sh), "supports", "session-key-rsa4096"]).returncode
            != 0
        )

    def test_java_shim_routes_flag_per_jar_and_delegates_supports(self, tmp_path: Path):
        cli_sh, dist_dir = _setup_shim_workspace(tmp_path, "java")
        args_file = tmp_path / "java-args.txt"
        fake_bin = tmp_path / "bin"
        _write_executable(
            fake_bin / "java",
            "#!/usr/bin/env bash\n"
            'jar="$2"\n'
            "shift 2\n"  # drop -jar <jar>
            'if [[ "$1" == "help" && "$2" == "decrypt" ]]; then\n'
            '  cat "$jar"\n'
            "  exit 0\n"
            "fi\n"
            'if [[ "$1" == "help" ]]; then\n'
            "  echo '--verbose'\n"
            "  exit 0\n"
            "fi\n"
            'if [[ "$1" == "supports" ]]; then\n'
            '  [[ "$2" == "session-key-mlkem" || "$2" == "session-encryption-mechanism-default-mlkem" || "$2" == "session-key-rsa4096" ]]\n'
            "  exit $?\n"
            "fi\n"
            f'printf "%s\\n" "$@" > "{args_file}"\n',
        )

        env = dict(os.environ)
        env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
        env["TMPDIR"] = str(tmp_path)
        env["XT_WITH_SESSION_ENCRYPTION_MECHANISM"] = "rsa:4096"

        legacy_dir = dist_dir.parent / "legacy"
        shutil.copytree(dist_dir, legacy_dir)
        for install, flag in (
            (dist_dir, "--session-encryption-mechanism"),
            (legacy_dir, "--rewrap-key-type"),
        ):
            jar = install / "cmdline.jar"
            jar.write_text(f"kas-allowlist {flag}\n")
            os.utime(jar, (1700000000, 1700000000))  # same mtime and shared TMPDIR
            res = subprocess.run(
                [str(install / "cli.sh"), "decrypt", "in.tdf", "out.txt", "ztdf"],
                cwd=tmp_path,
                env=env,
                capture_output=True,
                text=True,
            )
            assert res.returncode == 0, res.stderr
            assert f"{flag}=rsa:4096" in args_file.read_text().splitlines()

        for feat in (
            "session-key-mlkem",
            "session-encryption-mechanism-default-mlkem",
            "session-key-rsa4096",
        ):
            sup = subprocess.run(
                [str(cli_sh), "supports", feat], env=env, capture_output=True, text=True
            )
            assert sup.returncode == 0, f"expected {feat} supported: {sup.stderr}"

    @pytest.mark.parametrize(
        ("supports_new_flag", "expected_flag"),
        [
            (True, "--session-encryption-mechanism"),
            (False, "--rewrapKeyType"),
        ],
    )
    def test_js_shim_routes_flag_and_checks_supported_features(
        self, tmp_path: Path, supports_new_flag: bool, expected_flag: str
    ):
        cli_sh, dist_dir = _setup_shim_workspace(tmp_path, "js")
        src_tdf = tmp_path / "in.tdf"
        src_tdf.write_bytes(b"tdf")
        args_file = tmp_path / "js-args.txt"
        help_flag = (
            "--session-encryption-mechanism" if supports_new_flag else "--rewrapKeyType"
        )
        _write_executable(
            dist_dir / "node_modules" / ".bin" / "opentdf",
            "#!/usr/bin/env bash\n"
            'if [[ "$1" == "--version" ]]; then\n'
            '  echo \'{"supportedFeatures":["session-key-mlkem","session-encryption-mechanism-default-mlkem","session-key-rsa4096"]}\'\n'
            "  exit 0\n"
            "fi\n"
            'if [[ "$1" == "decrypt" && "$2" == "--help" ]]; then\n'
            f"  echo '{help_flag}'\n"
            "  exit 0\n"
            "fi\n"
            'if [[ "$1" == "help" ]]; then\n'
            "  echo 'from \"/key-access-servers\" endpoint'\n"
            "  exit 0\n"
            "fi\n"
            f'printf "%s\\n" "$@" > "{args_file}"\n',
        )

        env = dict(os.environ)
        env["XT_WITH_SESSION_ENCRYPTION_MECHANISM"] = "rsa:4096"
        res = subprocess.run(
            [str(cli_sh), "decrypt", str(src_tdf), str(tmp_path / "out.txt"), "ztdf"],
            env=env,
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, res.stderr
        captured = args_file.read_text().splitlines()
        assert expected_flag in captured
        assert captured[captured.index(expected_flag) + 1] == "rsa:4096"

        for feat in (
            "session-key-mlkem",
            "session-encryption-mechanism-default-mlkem",
            "session-key-rsa4096",
        ):
            sup = subprocess.run(
                [str(cli_sh), "supports", feat], capture_output=True, text=True
            )
            assert sup.returncode == 0, f"expected {feat} supported: {sup.stderr}"

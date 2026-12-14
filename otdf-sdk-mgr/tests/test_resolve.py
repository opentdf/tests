"""Tests for resolve.py — mocks git.Git to avoid network calls."""

import urllib.error
from typing import cast
from unittest.mock import MagicMock, patch

import pytest

from otdf_sdk_mgr.resolve import (
    ResolveResult,
    _try_resolve_js_npm,
    is_resolve_error,
    is_resolve_success,
    resolve,
    resolve_all,
    strip_tag_infix,
)

SHA40 = "a" * 40
SHA64 = "b" * 64
SHA7 = "c" * 7


# A realistic ls_remote output (tab-separated "sha\tref" per line)
def make_ls_remote(*entries):
    """Build a ls_remote string from (sha, ref) pairs."""
    return "\n".join(f"{sha}\t{ref}" for sha, ref in entries)


def patch_git(ls_remote_output):
    mock_git = MagicMock()
    mock_git.ls_remote.return_value = ls_remote_output
    return patch("otdf_sdk_mgr.resolve.Git", return_value=mock_git)


# ---------------------------------------------------------------------------
# Type guards
# ---------------------------------------------------------------------------


class TestTypeGuards:
    def test_is_resolve_error(self):
        err = cast(ResolveResult, {"sdk": "go", "alias": "x", "err": "oops"})
        assert is_resolve_error(err) is True
        assert is_resolve_success(err) is False

    def test_is_resolve_success(self):
        ok = cast(ResolveResult, {"sdk": "go", "alias": "x", "sha": SHA40, "tag": "v1.0.0"})
        assert is_resolve_success(ok) is True
        assert is_resolve_error(ok) is False


# ---------------------------------------------------------------------------
# resolve() — "main"
# ---------------------------------------------------------------------------


class TestResolveMain:
    def test_main_returns_head(self):
        ls = make_ls_remote((SHA40, "refs/heads/main"))
        with patch_git(ls):
            result = resolve("go", "main", None)
        assert is_resolve_success(result)
        assert result.get("head") is True
        assert result.get("source") == "platform"
        assert result["tag"] == "main"
        assert result["sha"] == SHA40

    def test_refs_heads_main_alias(self):
        ls = make_ls_remote((SHA40, "refs/heads/main"))
        with patch_git(ls):
            result = resolve("go", "refs/heads/main", None)
        assert is_resolve_success(result)
        assert result["tag"] == "main"

    def test_refs_heads_non_main_branch(self):
        ls = make_ls_remote(
            (SHA40, "refs/heads/release/sdk-v0.17"),
            (SHA40, "refs/heads/main"),
        )
        with patch_git(ls):
            result = resolve("js", "refs/heads/release/sdk-v0.17", None)
        assert is_resolve_success(result)
        assert "head" in result and result["head"] is True
        assert result["tag"] == "release--sdk-v0.17"
        assert result["sha"] == SHA40

    def test_branch_by_name_flattens_slashes(self):
        # Same flattening the SHA path applies, and for the same reason: the
        # tag is one path component under dist/ and src/. Reached by name
        # rather than by SHA, which is the shape a workflow_dispatch input
        # arrives in.
        ls = make_ls_remote(
            (SHA40, "refs/heads/feat/DSPX-2604-createtdf-chunked"),
            ("d" * 40, "refs/heads/main"),
        )
        with patch_git(ls):
            result = resolve("go", "feat/DSPX-2604-createtdf-chunked", None)
        assert is_resolve_success(result)
        assert result.get("head") is True
        assert result["tag"] == "feat--DSPX-2604-createtdf-chunked"
        assert result["alias"] == "feat/DSPX-2604-createtdf-chunked"
        assert result["sha"] == SHA40


# ---------------------------------------------------------------------------
# resolve() — SHA inputs
# ---------------------------------------------------------------------------


class TestResolveSHA:
    def test_sha_no_matches_returns_sha_as_tag(self):
        ls = make_ls_remote(("d" * 40, "refs/heads/other"))
        with patch_git(ls):
            result = resolve("go", SHA7, None)
        assert is_resolve_success(result)
        assert result["sha"] == SHA7
        assert result["tag"] == SHA7

    def test_sha1_short_matches(self):
        ls = make_ls_remote((SHA40, "refs/tags/v1.0.0"))
        with patch_git(ls):
            result = resolve("go", SHA7, None)
        # SHA7 = "ccc..." but SHA40 = "aaa..." so no match; override for this test
        ls2 = make_ls_remote((SHA7 + "0" * 33, "refs/tags/v1.0.0"))
        with patch_git(ls2):
            result = resolve("go", SHA7, None)
        assert is_resolve_success(result)
        assert result["tag"] == "v1.0.0"

    def test_sha1_full_matches(self):
        ls = make_ls_remote((SHA40, "refs/tags/v2.0.0"))
        with patch_git(ls):
            result = resolve("go", SHA40, None)
        assert is_resolve_success(result)
        assert result["tag"] == "v2.0.0"

    def test_sha256_full_matches(self):
        ls = make_ls_remote((SHA64, "refs/tags/v3.0.0"))
        with patch_git(ls):
            result = resolve("go", SHA64, None)
        assert is_resolve_success(result)
        assert result["tag"] == "v3.0.0"

    def test_single_match_strips_refs_tags(self):
        ls = make_ls_remote((SHA40, "refs/tags/v1.2.3"))
        with patch_git(ls):
            result = resolve("go", SHA40, None)
        assert is_resolve_success(result)
        assert result["tag"] == "v1.2.3"

    def test_multiple_matches_pr_takes_priority(self):
        ls = make_ls_remote(
            (SHA40, "refs/pull/99/head"),
            (SHA40, "refs/heads/some-branch"),
        )
        with patch_git(ls):
            result = resolve("go", SHA40, None)
        assert is_resolve_success(result)
        assert result["tag"] == "pull-99"

    def test_multiple_matches_merge_queue(self):
        mq_ref = f"refs/heads/gh-readonly-queue/main/pr-42-{SHA40}"
        ls = make_ls_remote(
            (SHA40, mq_ref),
            (SHA40, "refs/heads/main"),
        )
        with patch_git(ls):
            result = resolve("go", SHA40, None)
        assert is_resolve_success(result)
        assert result["tag"] == "mq-main-42"
        assert result.get("pr") == "42"

    def test_multiple_matches_branch_only(self):
        ls = make_ls_remote(
            (SHA40, "refs/heads/feature/my-branch"),
            (SHA40, "refs/heads/main"),
        )
        with patch_git(ls):
            result = resolve("go", SHA40, None)
        assert is_resolve_success(result)
        assert result.get("head") is True
        assert result["tag"] == "feature--my-branch"

    def test_single_match_merge_queue(self):
        # A merge-queue commit is usually pointed at by exactly one ref (the
        # gh-readonly-queue branch). It must still flatten to an mq tag and be
        # flagged as a head so the caller builds it from source.
        mq_ref = f"refs/heads/gh-readonly-queue/main/pr-3630-{SHA40}"
        ls = make_ls_remote((SHA40, mq_ref))
        with patch_git(ls):
            result = resolve("go", SHA40, None)
        assert is_resolve_success(result)
        assert result["tag"] == "mq-main-3630"
        assert result.get("pr") == "3630"
        assert result.get("head") is True

    def test_single_match_branch_flagged_head(self):
        # A SHA that points at a single branch ref must flatten slashes and be
        # flagged as a head (it has no released artifact to install).
        ls = make_ls_remote((SHA40, "refs/heads/feature/my-branch"))
        with patch_git(ls):
            result = resolve("go", SHA40, None)
        assert is_resolve_success(result)
        assert result.get("head") is True
        assert result["tag"] == "feature--my-branch"

    def test_head_and_branch_prefers_branch(self):
        # On a push to main the tip SHA is listed by ls-remote as both the
        # symbolic HEAD and refs/heads/main. Prefer the branch so the dist tag
        # is "main" (built as a head), not the useless "HEAD".
        ls = make_ls_remote(
            (SHA40, "HEAD"),
            (SHA40, "refs/heads/main"),
        )
        with patch_git(ls):
            result = resolve("go", SHA40, None)
        assert is_resolve_success(result)
        assert result["tag"] == "main"
        assert result.get("head") is True

    def test_branch_preferred_over_tag(self):
        # A commit-under-test that is both a branch tip and a release tag must
        # resolve to the branch so it gets head=True (and a source build),
        # rather than a tag that would not be built.
        ls = make_ls_remote(
            (SHA40, "refs/tags/otdfctl/v0.33.0"),
            (SHA40, "refs/heads/main"),
        )
        with patch_git(ls):
            result = resolve("go", SHA40, None)
        assert is_resolve_success(result)
        assert result["tag"] == "main"
        assert result.get("head") is True


# ---------------------------------------------------------------------------
# resolve() — refs/pull/NNN
# ---------------------------------------------------------------------------


class TestResolvePR:
    def test_pr_found(self):
        # The code filters rows where r.endswith(version), so the ref must end with "refs/pull/123"
        ls = make_ls_remote((SHA40, "refs/pull/123"))
        with patch_git(ls):
            result = resolve("go", "refs/pull/123", None)
        assert is_resolve_success(result)
        assert result.get("pr") == "123"
        assert result["tag"] == "pull-123"
        assert result.get("head") is True

    def test_pr_not_found(self):
        ls = make_ls_remote((SHA40, "refs/heads/main"))
        with patch_git(ls):
            result = resolve("go", "refs/pull/999", None)
        assert is_resolve_error(result)


# ---------------------------------------------------------------------------
# resolve() — branch name
# ---------------------------------------------------------------------------


class TestResolveBranch:
    def test_exact_branch_match(self):
        ls = make_ls_remote(
            (SHA40, "refs/heads/my-feature"),
            (SHA40, "refs/heads/main"),
        )
        with patch_git(ls):
            result = resolve("go", "my-feature", None)
        assert is_resolve_success(result)
        assert result.get("head") is True
        assert result["tag"] == "my-feature"


# ---------------------------------------------------------------------------
# resolve() — version tags
# ---------------------------------------------------------------------------


class TestResolveVersionTags:
    def test_exact_stable_version(self):
        ls = make_ls_remote(
            (SHA40, "refs/tags/v0.3.5"),
            ("0" * 40, "refs/tags/v0.3.4"),
        )
        with patch_git(ls):
            result = resolve("go", "v0.3.5", None)
        assert is_resolve_success(result)
        assert result["tag"] == "v0.3.5"
        assert result["sha"] == SHA40

    def test_pre_release_version_fallback(self):
        ls = make_ls_remote(
            (SHA40, "refs/tags/v0.3.5-beta.1"),
        )
        with patch_git(ls):
            result = resolve("go", "v0.3.5-beta.1", None)
        assert is_resolve_success(result)
        assert result["tag"] == "v0.3.5-beta.1"

    def test_minor_line_picks_highest_stable_patch(self):
        ls = make_ls_remote(
            ("1" * 40, "refs/tags/service/v0.25.2"),
            ("2" * 40, "refs/tags/service/v0.25.10"),
            ("3" * 40, "refs/tags/service/v0.25.6"),
            ("4" * 40, "refs/tags/service/v0.25.11-rc.1"),
            ("5" * 40, "refs/tags/service/v0.26.0"),
        )
        with patch_git(ls):
            result = resolve("platform", "0.25.x", "service")
        assert is_resolve_success(result)
        assert result["tag"] == "v0.25.10"
        assert result["sha"] == "2" * 40
        assert result.get("release") == "service/v0.25.10"

    def test_minor_line_accepts_v_prefix(self):
        ls = make_ls_remote(("1" * 40, "refs/tags/service/v0.11.7"))
        with patch_git(ls):
            result = resolve("platform", "v0.11.x", "service")
        assert is_resolve_success(result)
        assert result["tag"] == "v0.11.7"

    def test_minor_line_missing_returns_error(self):
        ls = make_ls_remote(("1" * 40, "refs/tags/service/v0.26.0"))
        with patch_git(ls):
            result = resolve("platform", "0.25.x", "service")
        assert is_resolve_error(result)

    def test_lts_single_line_resolves_via_resolve(self):
        ls = make_ls_remote(
            ("1" * 40, "refs/tags/v0.18.0"),
            ("2" * 40, "refs/tags/v0.18.2"),
            ("3" * 40, "refs/tags/v0.19.0"),
        )
        with patch_git(ls):
            result = resolve("java", "lts", None)
        assert is_resolve_success(result)
        assert result["alias"] == "lts"
        assert result["tag"] == "v0.18.2"
        assert result["sha"] == "2" * 40

    def test_lts_multi_line_resolve_direct_returns_error(self):
        result = resolve("platform", "lts", "service")
        assert is_resolve_error(result)
        assert "resolve_all()" in result["err"]

    def test_lts_unknown_sdk_raises(self):
        # SDK not in SDK_GIT_URLS → ResolveError
        result = resolve("unknownsdk", "lts", None)
        assert is_resolve_error(result)


class TestResolveAll:
    def test_platform_lts_expands_all_supported_lines(self):
        ls = make_ls_remote(
            ("1" * 40, "refs/tags/service/v0.11.6"),
            ("2" * 40, "refs/tags/service/v0.11.7"),
            ("3" * 40, "refs/tags/service/v0.25.5"),
            ("4" * 40, "refs/tags/service/v0.25.6"),
            ("5" * 40, "refs/tags/service/v0.32.0"),
        )
        with patch_git(ls):
            results = resolve_all("platform", "lts", "service")
        assert len(results) == 2
        assert all(is_resolve_success(r) for r in results)
        assert [r["tag"] for r in results if is_resolve_success(r)] == ["v0.11.7", "v0.25.6"]
        assert [r["sha"] for r in results if is_resolve_success(r)] == ["2" * 40, "4" * 40]
        assert [r["alias"] for r in results] == ["lts", "lts"]

    def test_go_lts_spans_archive_and_monorepo(self):
        platform_tags = make_ls_remote(
            ("1" * 40, "refs/tags/otdfctl/v0.27.0"),
            ("2" * 40, "refs/tags/otdfctl/v0.36.0"),
            ("3" * 40, "refs/tags/otdfctl/v0.36.2"),
        )
        archive_tags = make_ls_remote(
            ("1" * 40, "refs/tags/v0.27.0"),
        )
        mock_git = MagicMock()
        # 0.27.x hits platform (pre-0.31.0 -> falls back to archive), 0.36.x hits platform only
        mock_git.ls_remote.side_effect = [platform_tags, archive_tags, platform_tags]
        with patch("otdf_sdk_mgr.resolve.Git", return_value=mock_git):
            results = resolve_all("go", "lts", None)
        assert len(results) == 2
        first, second = results
        assert is_resolve_success(first) and is_resolve_success(second)
        assert first["tag"] == "v0.27.0"
        assert first.get("source") == "otdfctl"
        assert first["alias"] == "lts"
        assert second["tag"] == "v0.36.2"
        assert second.get("source") == "platform"
        assert second["alias"] == "lts"

    def test_js_lts_skips_npm_for_minor_line_and_keeps_exact_pin(self):
        ls = make_ls_remote(
            ("1" * 40, "refs/tags/sdk/v0.4.0"),
            ("2" * 40, "refs/tags/sdk-v0.4.1"),
            ("3" * 40, "refs/tags/sdk-v0.22.0"),
            ("4" * 40, "refs/tags/sdk-v0.22.3"),
        )
        npm_404 = urllib.error.HTTPError("https://registry.npmjs.org/x", 404, "", MagicMock(), None)
        with (
            patch_git(ls),
            patch("otdf_sdk_mgr.registry.fetch_json", side_effect=npm_404),
        ):
            results = resolve_all("js", "lts", "sdk")
        assert len(results) == 2
        assert all(is_resolve_success(r) for r in results)
        assert [r["tag"] for r in results if is_resolve_success(r)] == ["v0.4.0", "v0.22.3"]
        assert [r["alias"] for r in results] == ["lts", "lts"]

    def test_non_lts_wraps_single_result(self):
        ls = make_ls_remote((SHA40, "refs/tags/service/v0.32.0"))
        with patch_git(ls):
            results = resolve_all("platform", "latest", "service")
        assert len(results) == 1
        assert is_resolve_success(results[0])
        assert results[0]["tag"] == "v0.32.0"

    def test_cli_versions_resolve_flattens_and_deduplicates(self, capsys):
        import json

        from otdf_sdk_mgr.cli_versions import resolve_versions

        ls = make_ls_remote(
            ("1" * 40, "refs/tags/service/v0.11.7"),
            ("2" * 40, "refs/tags/service/v0.25.6"),
            ("3" * 40, "refs/tags/service/v0.32.0"),
        )
        with patch_git(ls):
            resolve_versions("platform", ["latest", "lts", "v0.25.6"])
        out = json.loads(capsys.readouterr().out)
        assert [row["tag"] for row in out] == ["v0.32.0", "v0.11.7", "v0.25.6"]
        assert [row["alias"] for row in out] == ["latest", "lts", "lts"]


# ---------------------------------------------------------------------------
# resolve() — "latest"
# ---------------------------------------------------------------------------


class TestResolveLatest:
    def test_non_java_returns_last_stable(self):
        # For go, "latest" routes to the platform monorepo (otdfctl/ infix).
        ls = make_ls_remote(
            ("1" * 40, "refs/tags/otdfctl/v0.31.0"),
            ("2" * 40, "refs/tags/otdfctl/v0.32.0"),
            ("3" * 40, "refs/tags/otdfctl/v0.33.0"),
        )
        with patch_git(ls):
            result = resolve("go", "latest", None)
        assert is_resolve_success(result)
        assert result["tag"] == "v0.33.0"

    def test_js_latest_spans_both_tag_forms(self):
        # web-sdk tagged sdk/v0.4.0, then sdk-v0.4.1 onward. The bare v2.0.0 is
        # a legacy client tag outside the sdk namespace and must not win.
        ls = make_ls_remote(
            ("1" * 40, "refs/tags/sdk/v0.4.0"),
            ("2" * 40, "refs/tags/sdk-v0.4.1"),
            ("3" * 40, "refs/tags/sdk-v0.22.0"),
            ("4" * 40, "refs/tags/sdk-v0.21.0"),
            ("5" * 40, "refs/tags/v2.0.0"),
        )
        with patch_git(ls):
            result = resolve("js", "latest", "sdk")
        assert is_resolve_success(result)
        assert result["tag"] == "v0.22.0"
        assert result["sha"] == "3" * 40
        # The tag as git names it: install_js_release and the run summary's
        # release link both use it.
        assert result.get("release") == "sdk-v0.22.0"

    def test_platform_release_keeps_slash_infix(self):
        ls = make_ls_remote(
            ("1" * 40, "refs/tags/service/v0.28.0"),
            ("2" * 40, "refs/tags/service/v0.29.0"),
            ("3" * 40, "refs/tags/protocol/go/v0.42.0"),
        )
        with patch_git(ls):
            result = resolve("platform", "latest", "service")
        assert is_resolve_success(result)
        assert result["tag"] == "v0.29.0"
        assert result.get("release") == "service/v0.29.0"

    def test_java_returns_last_stable_as_release(self):
        # No GitHub Release cmdline.jar lookup: the installer builds the CLI
        # against Maven Central, so latest is a release row, not a head.
        ls = make_ls_remote(
            ("1" * 40, "refs/tags/v0.1.0"),
            ("2" * 40, "refs/tags/v0.2.0"),
        )
        with patch_git(ls):
            result = resolve("java", "latest", None)
        assert is_resolve_success(result)
        assert result["tag"] == "v0.2.0"
        assert result.get("release") == "v0.2.0"
        assert "head" not in result


# ---------------------------------------------------------------------------
# _try_resolve_js_npm()
# ---------------------------------------------------------------------------


class TestResolveGo:
    """resolve() — go uses the archive for pre-migration releases."""

    def test_main_resolves_against_platform(self):
        ls = make_ls_remote((SHA40, "refs/heads/main"))
        with patch_git(ls):
            result = resolve("go", "main", None)
        assert is_resolve_success(result)
        assert result.get("head") is True

    def test_prefixed_tag_resolves_in_platform(self):
        ls = make_ls_remote((SHA40, "refs/tags/otdfctl/v0.32.0"))
        with patch_git(ls):
            result = resolve("go", "otdfctl/v0.32.0", None)
        assert is_resolve_success(result)
        assert result["tag"] == "v0.32.0"
        assert result.get("source") == "platform"

    def test_platform_miss_falls_back_to_archive(self):
        # Tags not present in opentdf/platform (e.g. pre-v0.31.0 releases)
        # fall back to the archived opentdf/otdfctl repo.
        ls = make_ls_remote((SHA40, "refs/tags/v0.24.0"))
        with patch_git(ls):
            result = resolve("go", "v0.24.0", None)
        assert is_resolve_success(result)
        assert result["tag"] == "v0.24.0"
        assert result.get("source") == "otdfctl"

    @pytest.mark.parametrize("version", ["v0.24.0", "otdfctl/v0.24.0", "0.24.x"])
    def test_mirrored_old_platform_tag_uses_archive(self, version):
        platform_tags = make_ls_remote((SHA40, "refs/tags/otdfctl/v0.24.0"))
        archive_tags = make_ls_remote((SHA40, "refs/tags/v0.24.0"))
        mock_git = MagicMock()
        mock_git.ls_remote.side_effect = [platform_tags, archive_tags]
        with patch("otdf_sdk_mgr.resolve.Git", return_value=mock_git):
            result = resolve("go", version, None)
        assert is_resolve_success(result)
        assert result["tag"] == "v0.24.0"
        assert result.get("release") == "v0.24.0"
        assert result.get("source") == "otdfctl"


class TestResolveJsGitTags:
    """resolve() — js versions the CLI was never published to npm for."""

    def npm_404(self):
        return patch(
            "otdf_sdk_mgr.registry.fetch_json",
            side_effect=urllib.error.HTTPError(
                "https://registry.npmjs.org/x", 404, "", MagicMock(), None
            ),
        )

    def test_explicit_version_found_by_dash_tag(self):
        ls = make_ls_remote((SHA40, "refs/tags/sdk-v0.22.0"))
        with patch_git(ls), self.npm_404():
            result = resolve("js", "v0.22.0", "sdk")
        assert is_resolve_success(result)
        assert result["tag"] == "v0.22.0"
        assert result.get("release") == "sdk-v0.22.0"

    def test_infixed_version_accepted_in_either_form(self):
        ls = make_ls_remote((SHA40, "refs/tags/sdk-v0.22.0"), ("0" * 40, "refs/tags/sdk/v0.4.0"))
        with patch_git(ls), self.npm_404():
            dash = resolve("js", "sdk-v0.22.0", "sdk")
            slash = resolve("js", "sdk/v0.4.0", "sdk")
        assert is_resolve_success(dash) and dash.get("release") == "sdk-v0.22.0"
        assert is_resolve_success(slash) and slash.get("release") == "sdk/v0.4.0"


class TestStripTagInfix:
    def test_slash(self):
        assert strip_tag_infix("service/v0.29.0", "service") == "v0.29.0"

    def test_dash(self):
        assert strip_tag_infix("sdk-v0.22.0", "sdk") == "v0.22.0"

    def test_outside_namespace(self):
        assert strip_tag_infix("v2.0.0", "sdk") is None
        assert strip_tag_infix("protocol/go/v0.42.0", "service") is None

    def test_prefix_only(self):
        # Substring matches used to count; a tag must start with the infix.
        assert strip_tag_infix("lib/sdk/v1.0.0", "sdk") is None


class TestTryResolveJsNpm:
    def test_npm_concrete_version(self):
        tags = [(SHA40, "v1.2.3"), ("0" * 40, "v1.2.2")]
        with patch("otdf_sdk_mgr.registry.fetch_json", return_value={"version": "1.2.3"}):
            result = _try_resolve_js_npm("js", "1.2.3", "1.2.3", tags, None)
        assert result is not None
        assert result["tag"] == "1.2.3"
        assert result["sha"] == SHA40

    def test_npm_dist_tag_resolved(self):
        tags = [(SHA40, "v0.9.0")]
        with patch("otdf_sdk_mgr.registry.fetch_json", return_value={"version": "0.9.0"}):
            result = _try_resolve_js_npm("js", "next", "next", tags, None)
        assert result is not None
        assert result["tag"] == "0.9.0"
        assert result["sha"] == SHA40

    def test_npm_raises_returns_none(self):
        with patch(
            "otdf_sdk_mgr.registry.fetch_json", side_effect=urllib.error.URLError("network error")
        ):
            result = _try_resolve_js_npm("js", "1.2.3", "1.2.3", [], None)
        assert result is None

    def test_unknown_sdk_returns_none(self):
        result = _try_resolve_js_npm("go", "1.2.3", "1.2.3", [], None)
        assert result is None

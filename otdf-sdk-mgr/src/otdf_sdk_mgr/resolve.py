"""Version resolution for SDK tags/branches/SHAs."""

from __future__ import annotations

import re
from typing import Literal, NotRequired, TypedDict, TypeGuard

import git.exc
from git import Git

from otdf_sdk_mgr.config import (
    GO_MODULE_PATH_STANDALONE,
    JAVA_PLATFORM_BRANCH_MAP,
    LTS_VERSIONS,
    SDK_GIT_URLS,
    SDK_NPM_PACKAGES,
    go_module_for_tag,
)
from otdf_sdk_mgr.refs import git_ls_remote


class ResolveSuccess(TypedDict):
    sdk: str
    alias: str
    env: NotRequired[str]
    head: NotRequired[bool]
    pr: NotRequired[str]
    release: NotRequired[str]
    sha: str
    source: NotRequired[Literal["platform", "otdfctl"]]
    tag: str


class ResolveError(TypedDict):
    sdk: str
    alias: str
    err: str


ResolveResult = ResolveSuccess | ResolveError


def is_resolve_error(val: ResolveResult) -> TypeGuard[ResolveError]:
    """Check if the given value is a ResolveError type."""
    return "err" in val


def is_resolve_success(val: ResolveResult) -> TypeGuard[ResolveSuccess]:
    """Check if the given value is a ResolveSuccess type."""
    return "err" not in val and "sha" in val and "tag" in val


MERGE_QUEUE_REGEX = (
    r"^refs/heads/gh-readonly-queue/(?P<branch>[^/]+)/pr-(?P<pr_number>\d+)-(?P<sha>[a-f0-9]{40})$"
)

SHA_REGEX = r"^[a-f0-9]{7,64}$"

MINOR_LINE_REGEX = r"^v?(?P<major>\d+)\.(?P<minor>\d+)\.x$"


def strip_tag_infix(tag: str, infix: str) -> str | None:
    """Return the version part of an ``<infix>/vX.Y.Z`` or ``<infix>-vX.Y.Z`` tag.

    Returns None for a tag outside the ``infix`` namespace. Both separators
    occur in practice: web-sdk tagged ``sdk/v0.4.0``, then release-please moved
    it to ``sdk-v0.4.1`` and every release since. Matching ``/`` alone left js
    ``latest`` pinned to 0.4.0.
    """
    for sep in ("/", "-"):
        if tag.startswith(f"{infix}{sep}"):
            return tag.removeprefix(f"{infix}{sep}")
    return None


def _ref_specificity(ref: str) -> int:
    """Sort key for refs that share a SHA, lowest wins.

    PR head, then merge-queue, then a branch, then a tag, then anything else
    (e.g. the symbolic ``HEAD`` that ``ls-remote`` lists alongside the branch
    it points at — never a useful dist tag on its own). A branch is preferred
    over a tag because the SHA path resolves a commit-under-test: the branch
    case flags it as a ``head`` so it is built from source, whereas a tag that
    happens to point at the same commit would not be.
    """
    if ref.startswith("refs/pull/"):
        return 0
    if re.match(MERGE_QUEUE_REGEX, ref):
        return 1
    if ref.startswith("refs/heads/"):
        return 2
    if ref.startswith("refs/tags/"):
        return 3
    return 4


def _classify_sha_match(
    sdk: str,
    version: str,
    sha: str,
    ref: str,
    infix: str | None,
) -> ResolveSuccess:
    """Turn a single (sha, ref) pair matched by a SHA lookup into a result.

    Normalizes the ref into a filesystem-safe ``tag`` (slashes flattened to
    ``--``) and flags branch-like refs (PR heads, merge-queue refs, branches)
    as ``head`` so callers know to build from source rather than fetch a
    released artifact. Shared by both single- and multi-match SHA lookups so a
    merge-queue commit pointed at by only one ref is handled the same as one
    pointed at by several.
    """
    if ref.startswith("refs/pull/"):
        pr_number = ref.split("/")[2]
        return {
            "sdk": sdk,
            "alias": version,
            "head": True,
            "pr": pr_number,
            "sha": sha,
            "tag": f"pull-{pr_number}",
        }

    mq_match = re.match(MERGE_QUEUE_REGEX, ref)
    if mq_match:
        # Both named groups are required by MERGE_QUEUE_REGEX, so a match
        # guarantees they are non-empty.
        return {
            "sdk": sdk,
            "alias": version,
            "head": True,
            "pr": mq_match.group("pr_number"),
            "sha": sha,
            "tag": f"mq-{mq_match.group('branch')}-{mq_match.group('pr_number')}",
        }

    if ref.startswith("refs/heads/"):
        branch = ref.removeprefix("refs/heads/")
        return {
            "sdk": sdk,
            "alias": version,
            "head": True,
            "sha": sha,
            "tag": branch.replace("/", "--"),
        }

    tag = ref.removeprefix("refs/tags/")
    if infix:
        tag = strip_tag_infix(tag, infix) or tag
    return {
        "sdk": sdk,
        "alias": version,
        "sha": sha,
        # Flatten any slashes left in a namespaced tag (no-op for plain semver)
        # so it can't reintroduce a nested dist/<tag>/ path.
        "tag": tag.replace("/", "--"),
    }


def _try_resolve_js_npm(
    sdk: str,
    version: str,
    alias: str,
    infix_stripped_tags: list[tuple[str, str]],
    infix: str | None,
) -> ResolveSuccess | None:
    """Try to resolve a JS version from the npm registry.

    Returns a ResolveSuccess if the version exists on npm, None otherwise.
    The sha is populated from git tags on a best-effort basis (empty string if not found),
    since it is only needed for source checkouts which are skipped for artifact installs.
    """
    from otdf_sdk_mgr.registry import fetch_json

    package = SDK_NPM_PACKAGES.get(sdk)
    if not package:
        return None

    npm_version = version.lstrip("v")
    try:
        data = fetch_json(f"https://registry.npmjs.org/{package}/{npm_version}")
    except (OSError, ValueError):  # network/HTTP errors, or a non-JSON body
        return None

    # npm may resolve a dist-tag (e.g. "next") to a concrete version
    resolved_version = data.get("version", npm_version)
    tag = resolved_version

    # Look up SHA from git tags (best-effort; not required for artifact installs)
    sha = ""
    candidates = {resolved_version, f"v{resolved_version}"}
    for s, t in infix_stripped_tags:
        if t in candidates:
            sha = s
            break

    release = f"{infix}/{tag}" if infix else tag
    return {
        "sdk": sdk,
        "alias": alias,
        "release": release,
        "sha": sha,
        "tag": tag,
    }


def lookup_additional_options(sdk: str, version: str) -> str | None:
    """Look up additional build options for a given SDK version."""
    if sdk != "java":
        return None
    version = version.removeprefix("v")
    branch = JAVA_PLATFORM_BRANCH_MAP.get(version)
    if branch:
        return f"PLATFORM_BRANCH={branch}"
    return None


def resolve_all(
    sdk: str,
    version: str,
    infix: str | None,
) -> list[ResolveResult]:
    """Resolve a version spec to one or more concrete SHAs and tags.

    Most specs resolve to a single result. The ``lts`` alias expands to every
    release line configured in ``LTS_VERSIONS[sdk]`` (for example,
    ``("0.11.x", "0.25.x")`` for ``platform``), preserving configured order and
    recording ``alias="lts"`` on each result.
    """
    if version == "lts":
        if sdk not in SDK_GIT_URLS:
            return [{"sdk": sdk, "alias": version, "err": f"unknown SDK: {sdk}"}]
        specs = LTS_VERSIONS.get(sdk)
        if not specs:
            return [
                {
                    "sdk": sdk,
                    "alias": version,
                    "err": (
                        f"No LTS version defined for SDK '{sdk}'. "
                        f"Add it to LTS_VERSIONS in config.py."
                    ),
                }
            ]
        results: list[ResolveResult] = []
        for spec in specs:
            res = resolve(sdk, spec, infix)
            res["alias"] = version
            results.append(res)
        return results
    return [resolve(sdk, version, infix)]


def resolve(
    sdk: str,
    version: str,
    infix: str | None,
) -> ResolveResult:
    """Resolve a single version spec to a concrete SHA and tag.

    Supports branches, tags, SHAs, ``refs/pull/N``, ``main``, ``latest``,
    minor-line selectors (``X.Y.x`` -> newest stable patch ``vX.Y.<max>``),
    and single-entry ``lts`` configs. When ``lts`` expands to multiple release
    lines for ``sdk``, call ``resolve_all()`` instead.

    For sdk='go', resolution targets the platform monorepo's otdfctl/ subtree
    (tags `otdfctl/vX.Y.Z`). Older release tags can exist there while pointing
    to a tree without otdfctl/, so they resolve against the archived
    opentdf/otdfctl repo. The `infix` argument is ignored for go.
    """
    if version == "lts":
        if sdk not in SDK_GIT_URLS:
            return {"sdk": sdk, "alias": version, "err": f"unknown SDK: {sdk}"}
        specs = LTS_VERSIONS.get(sdk, ())
        if len(specs) == 0:
            return {
                "sdk": sdk,
                "alias": version,
                "err": (
                    f"No LTS version defined for SDK '{sdk}'. Add it to LTS_VERSIONS in config.py."
                ),
            }
        if len(specs) > 1:
            lines = ", ".join(specs)
            return {
                "sdk": sdk,
                "alias": version,
                "err": (
                    f"Alias 'lts' expands to multiple versions for '{sdk}' ({lines}); "
                    f"use resolve_all() or pass an explicit minor line."
                ),
            }
        res = resolve(sdk, specs[0], infix)
        res["alias"] = version
        return res

    if sdk == "go":
        result = _resolve_against("go", version, "otdfctl", SDK_GIT_URLS["platform"])
        if is_resolve_success(result) and (
            "release" not in result or go_module_for_tag(result["tag"]) != GO_MODULE_PATH_STANDALONE
        ):
            result["source"] = "platform"
            return result
        archive_version = strip_tag_infix(version, "otdfctl") or version
        result = _resolve_against("go", archive_version, None, SDK_GIT_URLS["go"])
        if is_resolve_success(result):
            result["source"] = "otdfctl"
        return result

    try:
        sdk_url = SDK_GIT_URLS[sdk]
    except KeyError:
        return {"sdk": sdk, "alias": version, "err": f"unknown SDK: {sdk}"}
    return _resolve_against(sdk, version, infix, sdk_url)


def _resolve_against(
    sdk: str,
    version: str,
    infix: str | None,
    sdk_url: str,
) -> ResolveResult:
    """Run ls-remote-based resolution against a specific git URL."""
    try:
        repo = Git()
        version = version.removeprefix("refs/heads/")
        if version == "main":
            all_heads = [
                r.split("\t") for r in git_ls_remote(repo, sdk_url, heads=True).split("\n")
            ]
            try:
                sha, _ = next(tag for tag in all_heads if "refs/heads/main" in tag)
            except StopIteration:
                return {"sdk": sdk, "alias": version, "err": f"main branch not found in {sdk_url}"}
            return {
                "sdk": sdk,
                "alias": version,
                "head": True,
                "sha": sha,
                "tag": "main",
            }

        if re.match(SHA_REGEX, version):
            ls_remote = [r.split("\t") for r in git_ls_remote(repo, sdk_url).split("\n")]
            matching_tags = [(sha, tag) for (sha, tag) in ls_remote if sha.startswith(version)]
            if not matching_tags:
                return {
                    "sdk": sdk,
                    "alias": version[:7],
                    "sha": version,
                    "tag": version,
                }
            # A SHA can be pointed at by several refs at once — e.g. a merge-queue
            # commit that is both a branch tip and a `gh-readonly-queue` ref.
            # Prefer the most specific (PR > merge-queue > branch/tag) so the dist
            # tag is meaningful and source-built refs get flagged as heads.
            sha, ref = min(matching_tags, key=lambda st: _ref_specificity(st[1]))
            return _classify_sha_match(sdk, version, sha, ref, infix)

        if version.startswith("refs/pull/"):
            merge_heads = [
                r.split("\t")
                for r in git_ls_remote(repo, sdk_url).split("\n")
                if r.endswith(version)
            ]
            pr_number = version.split("/")[2]
            if not merge_heads:
                return {
                    "sdk": sdk,
                    "alias": version,
                    "err": f"pull request {pr_number} not found in {sdk_url}",
                }
            sha, _ = merge_heads[0]
            return {
                "sdk": sdk,
                "alias": version,
                "head": True,
                "pr": pr_number,
                "sha": sha,
                "tag": f"pull-{pr_number}",
            }

        remote_tags = [r.split("\t") for r in git_ls_remote(repo, sdk_url).split("\n")]
        all_listed_tags = [
            (sha, tag.split("refs/tags/")[-1]) for (sha, tag) in remote_tags if "refs/tags/" in tag
        ]

        all_listed_branches = {
            tag.split("refs/heads/")[-1]: sha
            for (sha, tag) in remote_tags
            if tag.startswith("refs/heads/")
        }

        if version in all_listed_branches:
            sha = all_listed_branches[version]
            return {
                "sdk": sdk,
                "alias": version,
                "head": True,
                "sha": sha,
                # Flattened the same way _classify_sha_match flattens a branch
                # it reached by SHA: the tag becomes a single dist/<tag>/ and
                # src/<tag>/ path component. A slash here nests those
                # directories, and every consumer walks them one level deep --
                # xtest's all_versions_of() lists dist/*/ and the go Makefile
                # finds src/*/, so "feat/x" is discovered as a "feat" build
                # with no cli.sh in it.
                "tag": version.replace("/", "--"),
            }

        if infix:
            version = strip_tag_infix(version, infix) or version

        listed_tags: list[tuple[str, str]] = all_listed_tags
        # Infix-stripped version -> the tag as git names it, for `release`.
        git_tags: dict[str, str] = {}
        if infix:
            listed_tags = []
            for sha, tag in all_listed_tags:
                stripped = strip_tag_infix(tag, infix)
                if stripped is not None:
                    listed_tags.append((sha, stripped))
                    git_tags[stripped] = tag

        minor_match = re.match(MINOR_LINE_REGEX, version)

        # For JS: explicit version refs resolve via npm first so that pre-release and
        # dist-tag refs (e.g. "0.9.0-beta.84", "next") work without a matching git tag.
        # Minor-line selectors ("X.Y.x") resolve from git tags like "latest".
        if sdk in SDK_NPM_PACKAGES and version not in ("latest", "lts") and not minor_match:
            npm_result = _try_resolve_js_npm(sdk, version, version, listed_tags, infix)
            if npm_result is not None:
                return npm_result

        semver_regex = r"^v?\d+\.\d+\.\d+$"
        stable_tags = [(sha, tag) for (sha, tag) in listed_tags if re.search(semver_regex, tag)]
        stable_tags.sort(key=lambda item: list(map(int, item[1].strip("v").split("."))))
        alias = version
        matching_tags = []
        if version == "latest":
            # The newest semver tag, for every SDK. For java this holds even
            # when the release has no cmdline.jar asset: the installer builds
            # the CLI against the sdk on Maven Central instead.
            matching_tags = stable_tags[-1:]
        elif minor_match:
            target_major = int(minor_match.group("major"))
            target_minor = int(minor_match.group("minor"))
            matching_tags = [
                (sha, tag)
                for (sha, tag) in stable_tags
                if tuple(map(int, tag.strip("v").split(".")[:2])) == (target_major, target_minor)
            ]
        else:
            matching_tags = [
                (sha, tag) for (sha, tag) in stable_tags if tag in [version, f"v{version}"]
            ]
            # If not found in stable tags, also search all tags (supports pre-release versions)
            if not matching_tags:
                matching_tags = [
                    (sha, tag) for (sha, tag) in listed_tags if tag in [version, f"v{version}"]
                ]
        if not matching_tags:
            raise ValueError(f"Tag [{version}] not found in [{sdk_url}]")
        sha, tag = matching_tags[-1]
        release = git_tags.get(tag, tag)
        return {
            "sdk": sdk,
            "alias": alias,
            "release": release,
            "sha": sha,
            "tag": tag,
        }
    except (git.exc.GitCommandError, ValueError) as e:
        return {
            "sdk": sdk,
            "alias": version,
            "err": f"Error resolving version {version} for {sdk}: {e}",
        }

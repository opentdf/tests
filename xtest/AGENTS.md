# xtest - Agent Guide

The cross-client integration test suite. pytest with custom options that
fan out tests across SDK CLIs (`go`, `java`, `js`) and TDF container types.

For env-variable setup, audit-log details, and common-failure recipes,
see the root `AGENTS.md`. This guide focuses on test authoring and the
fixture system.

## Layout

| Path | Contents |
|------|----------|
| `test_*.py` | Test modules. One per concern: `test_tdfs.py` (core roundtrip), `test_tdf_assertions.py` (assertions), `test_abac.py` (ABAC), `test_legacy.py` (golden TDFs), `test_policytypes.py`, `test_self.py`, `test_audit_logs.py`, `test_pqc.py`. |
| `conftest.py` | `pytest_addoption` + the encrypt/decrypt SDK parametrization. Defines `--sdks`, `--sdks-encrypt`, `--sdks-decrypt`, `--containers`, `--no-audit-logs`. |
| `fixtures/` | Module-scoped pytest fixtures: `attributes.py`, `keys.py`, `audit.py`, `assertions.py`, `kas.py`, `encryption.py`, `obligations.py`. |
| `tdfs.py` | SDK abstraction layer — wraps the `cli.sh` shims under `sdk/<lang>/dist/<version>/`. |
| `streamharness.py` | Bounded streaming I/O for large runs (DSPX-5108): position-derivable plaintext generator, FIFO adapters, counted TDF sink, per-SDK route probe. Live controls in `test_streaming.py` (`harness` at 5 MiB, `zip64` at `--sizes medium`). |
| `perf/` | Paired A/B performance regression benchmarks (opt-in via `--bench`). **Read `perf/README.md` before changing anything in here** — the design decisions fail silently when undone. |
| `sdk/{go,java,js}/dist/<version>/` | SDK CLI builds. Installed by `otdf-sdk-mgr install` (see `../otdf-sdk-mgr/AGENTS.md`). |
| `test.env` | Default endpoint and client-credential env vars. Source with `set -a && source test.env && set +a`. |

## Test Tiers

CI selects tests by marker, not by file name, so adding a module never means
editing a workflow. Every test needs exactly one tier; collection fails
otherwise, because an untiered test would match no CI step and silently never
run. Declare it once per module:

```python
pytestmark = pytest.mark.core
```

| Tier | Needs | Run by |
|------|-------|--------|
| `units` | Nothing: no platform, no SDK builds. Implied by a `*_units.py` file name. | `check.yml`, every PR |
| `harness` | Platform (+ SDKs); serial (no `pytest-xdist`), for harness self-tests and resource-sampled controls. | `xtest.yml` helper step |
| `core` | Platform + SDKs, platform's own KAS. | `xtest.yml` standard step |
| `legacy` | Golden TDFs and their keys. Decrypt-only. | `xtest.yml` legacy step |
| `multikas` | KAS alpha..delta and km1..km3. | `xtest.yml` ABAC step |
| `benchmark`, `sparse`, `zip64` | `--bench` / `--sparse` / `--sizes medium` (serial, `/mnt` scratch). | nightly, weekly, or dispatch jobs |

Pick the tier by what the test needs, not by topic: `test_pqc.py` is
`multikas` because of its KAS fixtures, not because PQC is about ABAC.

## Custom pytest Options (defined in `conftest.py`)

| Option | Purpose |
|--------|---------|
| `--sdks "go java js"` | Which SDKs to use for both encrypt and decrypt. |
| `--sdks-encrypt`, `--sdks-decrypt` | Asymmetric encrypt/decrypt SDK selection (use when reproducing cross-SDK interop bugs). |
| `--containers ztdf` | Which TDF container types to exercise. |
| `--no-audit-logs` | Skip audit-log assertions for this run. CLI equivalent of `DISABLE_AUDIT_ASSERTIONS=1`. |
| `--sparse 100GiB+112KiB` | Run `test_sparse_partial_decrypt.py` (DSPX-5545): each SDK encrypts that much generated plaintext once into a store keeping only planned extents, then every SDK partially decrypts them through an NFS mount. `--sparse-segment-size`, `--sparse-timeout`, `--sparse-seed`, `--sparse-report` tune it. Not collected without it, and a run where no encrypt or no decrypt passes fails. |
| `--sizes small,chunky` | Which payload sizes to parametrize over (`small` 128 B, `chunky` 5 MiB, `medium` 2.1 GiB, `large` 5 GiB). Defaults to `small`. Every extra size fans out every test taking `pt_file`. `--large` is a deprecated alias for `small,large`. |

## Environment Variables

Beyond the repo-wide ones in `../AGENTS.md`:

| Variable | Purpose |
|----------|---------|
| `XT_TMP_DIR` | Root for generated fixtures and ciphertexts (default `tmp/`). Point at a large volume for `medium`/`large` runs. |
| `XT_FORCE_SUPPORTS` | Comma-separated features to treat as supported, bypassing the `cli.sh supports` gate. For evaluating a fix before it releases — see `../AGENTS.md`. Unknown names raise, as do platform-only ones (`PLATFORM_ONLY_FEATURES` in `tdfs.py`). |
| `XT_STREAM_MAX_RSS`, `XT_STREAM_MAX_SCRATCH` | Per-invocation memory and scratch caps (`2GiB` style suffixes) for `streamharness` controls; both are recorded either way, and set to fail over a limit. Timeouts scale automatically with payload size alongside a 120s I/O stall watchdog. |
| `XT_FORCE_PLATFORM_SUPPORTS` | Comma-separated platform features to treat as supported. Independent of SDK overrides; does not enable service configuration. Unknown names raise. |

## Authoring a New Test

1. Pick the right module — group by concern, not by SDK.
2. Use the existing fixtures wherever possible — they're already parametrized
   by `--sdks` / `--containers`. Add a new fixture in `fixtures/` only if
   the data is reused across modules.
3. If your test needs to skip in certain SDK combos, use
   `pytest.skip(...)` with a clear reason — the parametrization will run
   it once per combo, so the skip message tells the next reader why.
   When the reason is a missing feature, gate with
   `sdk.skip_if_unsupported(...)` / `pfs.skip_if_unsupported(...)` instead:
   the skip then quotes the probe's own explanation and is listed in the
   end-of-run "capability gaps" section (and the Actions step summary), so
   an SDK silently dropping out of a module is visible.
4. Audit-log assertions are **on by default**. If your test does not
   exercise KAS, mark it with the existing `no_audit_logs` pattern; do
   not silently drop the fixture.

## Audit-Log Fixture Quick Reference

`audit_logs` (in `fixtures/audit.py`) reads KAS log files (paths from
`PLATFORM_LOG_FILE` / `KAS_*_LOG_FILE` env vars, or auto-discovered under
`../platform/logs/`). It fails setup loudly if the logs aren't reachable.

- **Local dev, no services**: pass `--no-audit-logs` on the pytest command line.
- **CI without services**: set `DISABLE_AUDIT_ASSERTIONS=1` (preferred over
  the flag in CI configs because it survives shell wrappers).
- **Real integration runs**: leave both unset. Failure to find logs is a
  real signal that the local env is misconfigured.

## SDK CLI Abstraction (`tdfs.py`)

Every SDK exposes the same operations (`encrypt`, `decrypt`, etc.) via
`tdfs.py`. When a test fails for one SDK but not another, the divergence
is usually in either the CLI shim (`sdk/<lang>/dist/<version>/cli.sh`) or
the SDK's manifest emission, not the test. Reproduce manually with:

```bash
echo "hello" > /tmp/in.txt
sdk/go/dist/main/cli.sh encrypt /tmp/in.txt /tmp/out.tdf --attr https://example.com/attr/foo/value/bar
sdk/go/dist/main/cli.sh decrypt /tmp/out.tdf /tmp/out.txt
```

## Before Committing

```bash
uv run ruff check .
uv run ruff format .
uv run pyright
```

See the root `AGENTS.md` ("Before Committing Python Changes") for why
`uvx` is the wrong invocation for pyright.

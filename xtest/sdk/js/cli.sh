#!/usr/bin/env bash
#
# Common shell wrapper used to interface to SDK implementation.
#
# Usage: ./cli.sh <encrypt | decrypt> <src-file> <dst-file> <fmt>
#
# Extended Utilities:
#
# ./cli.sh supports <feature>
#   Check if the SDK supports a specific feature.
#
# Extended Configuration:
#  XT_WITH_ECDSA_BINDING [boolean] - Use ECDSA binding for encryption
#  XT_WITH_VERIFY_ASSERTIONS [boolean] - Verify assertions during decryption
#  XT_WITH_ASSERTIONS [string] - Path to assertions file, or JSON encoded as string
#  XT_WITH_ASSERTION_VERIFICATION_KEYS [string] - Path to assertion verification private key file
#  XT_WITH_ATTRIBUTES [string] - Attributes to be used for encryption
#  XT_WITH_MIME_TYPE [string] - MIME type for the encrypted file
#  XT_WITH_TARGET_MODE [string] - Target spec mode for the encrypted file
#  XT_WITH_PLAINTEXT_RANGE [string] - <offset>:<length> plaintext bytes to decrypt; empty length means to the end
#  XT_WITH_DPOP [string] - Enable DPoP token binding; value selects algorithm (ES256, ES384, ES512 or RS256)
#  XT_WITH_DPOP_KEY [string] - Path to PEM-encoded PKCS8 private key for DPoP signing; must match XT_WITH_DPOP
#  XT_WITH_SESSION_KEY_ALGORITHM [string] - Rewrap session key algorithm for decryption (e.g. mlkem:768)
#  CLIENTID [string] - Override OIDC client ID (default: opentdf)
#  CLIENTSECRET [string] - Override OIDC client secret (default: secret)
#  XT_CLI_LOG [string] - File to append diagnostics to, such as the SDK command line (default: stderr)
#
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" &>/dev/null && pwd)

# Diagnostics go to $XT_CLI_LOG, or stderr, so error output is the SDK's alone.
xtlog() {
  if [[ -n "$XT_CLI_LOG" ]]; then
    echo "$@" >>"$XT_CLI_LOG"
  else
    echo "$@" >&2
  fi
}

# Every @opentdf/ctl and @opentdf/cli release names its bin `opentdf`. Run it
# directly, not through npx: when the local install is missing, npx fetches
# the registry's latest and runs that instead -- testing the wrong build.
CLI="$SCRIPT_DIR/node_modules/.bin/opentdf"
if [[ ! -x "$CLI" ]]; then
  echo "No CLI at $CLI; reinstall this SDK version" >&2
  exit 1
fi

if [[ "$1" == "supports" ]]; then
  if ! cd "$SCRIPT_DIR"; then
    echo "failed: [cd $SCRIPT_DIR]"
    exit 1
  fi
  case "$2" in
    assertions)
      set -o pipefail
      "$CLI" help | grep assertions
      exit $?
      ;;
    assertion_verification)
      set -o pipefail
      "$CLI" help | grep assertionVerificationKeys
      exit $?
      ;;
    assertion_selected_key_only)
      # DSPX-4686: @opentdf/sdk v0.23.0 is the latest release before the fix
      # (opentdf/web-sdk#1137, merged); require the check on every later
      # release to prevent regressions. Force the gate for branch builds that
      # contain the fix but still report 0.23.0.
      set -o pipefail
      "$CLI" --version | jq -re '.["@opentdf/sdk"]' | awk -F. '{ if ($1 > 0 || ($1 == 0 && $2 > 23) || ($1 == 0 && $2 == 23 && $3 > 0)) exit 0; else exit 1; }'
      exit $?
      ;;
    autoconfigure | ns_grants)
      set -o pipefail
      "$CLI" help | grep autoconfigure
      exit $?
      ;;
    kasallowlist)
      set -o pipefail
      "$CLI" help | grep 'from "/key-access-servers" endpoint'
      exit $?
      ;;
    ecwrap)
      set -o pipefail
      if "$CLI" help | grep encapKeyType; then
        # Claims to support ecwrap, but maybe with old salt? Look up version
        "$CLI" --version | jq -re '.["@opentdf/sdk"]' | awk -F. '{ if ($1 > 0 || ($1 == 0 && $2 > 4)) exit 0; else exit 1; }'
        exit $?
      else
        echo "ecwrap not supported"
        exit 1
      fi
      ;;
    hexless)
      set -o pipefail
      "$CLI" --version | jq -re .tdfSpecVersion | awk -F. '{ if ($1 > 4 || ($1 == 4 && $2 > 2) || ($1 == 4 && $2 == 3 && $3 >= 0)) exit 0; else exit 1; }'
      exit $?
      ;;
    hexaflexible)
      set -o pipefail
      "$CLI" help | grep tdfSpecVersion
      exit $?
      ;;
    key_management)
      # Advanced key management from SDK version >= 0.8.0
      set -o pipefail
      "$CLI" --version | jq -re '.["@opentdf/sdk"]' | awk -F. '{ if ($1 > 0 || ($1 == 0 && $2 > 7)) exit 0; else exit 1; }'
      exit $?
      ;;
    obligations)
      # Obligations support from SDK version >= 0.6.0
      set -o pipefail
      "$CLI" --version | jq -re '.["@opentdf/sdk"]' | awk -F. '{ if ($1 > 0 || ($1 == 0 && $2 >= 6)) exit 0; else exit 1; }'
      exit $?
      ;;
    attribute_traversal)
      # Attribute traversal support from web-sdk version >= 0.9.0
      set -o pipefail
      "$CLI" --version | jq -re '.["@opentdf/sdk"]' | awk -F. '{ if ($1 > 0 || ($1 == 0 && $2 >= 9)) exit 0; else exit 1; }'
      exit $?
      ;;
    mechanism-mlkem)
      set -o pipefail
      "$CLI" encrypt --help | grep -i 'mlkem:768'
      exit $?
      ;;
    reject_empty_key_access)
      # DSPX-1561: @opentdf/sdk v0.23.0 rejects an empty keyAccess only when
      # merging zero key splits, without the required malformed-TDF error.
      # Force the gate for branch builds that contain the fix but still report
      # the last released version.
      set -o pipefail
      "$CLI" --version | jq -re '.["@opentdf/sdk"]' | awk -F. '{ if ($1 > 0 || ($1 == 0 && $2 > 23) || ($1 == 0 && $2 == 23 && $3 > 0)) exit 0; else exit 1; }'
      exit $?
      ;;
    gmac_root_rejected)
      # DSPX-4703: does decrypt refuse a manifest downgraded to
      # `rootSignature.alg: GMAC`? Unanswerable here, and always no. The check
      # runs inside root-signature validation, which needs the unwrapped
      # payload key and so happens after the KAS rewrap -- there is no flag,
      # subcommand or version field to grep for.
      #
      # test_root_signature forges a root and watches the reader instead, and
      # only consults this as an escape hatch: XT_FORCE_SUPPORTS=gmac_root_rejected
      # runs the exploit cases unconditionally, turning a vulnerable build's
      # skip into a red repro.
      #
      # Explicit rather than falling through to "Unknown feature" so that a
      # typo'd feature name in tdfs.py cannot pass for a known-missing one.
      echo "gmac_root_rejected is not probeable: the fix adds no CLI surface"
      exit 1
      ;;
    segment_layout_verified)
      # DSPX-5219: no CLI surface to ask. XT_FORCE_SUPPORTS=segment_layout_verified
      # runs the relabel cases in test_partial_decrypt.py.
      echo "segment_layout_verified is not probeable"
      exit 1
      ;;
    multikao)
      # Tolerate a KAO array where the same KAS wraps the same split more than
      # once (DSPX-3379). Shipped in web-sdk >= 0.20.0.
      set -o pipefail
      "$CLI" --version | jq -re '.["@opentdf/sdk"]' | awk -F. '{ if ($1 > 0 || ($1 == 0 && $2 >= 20)) exit 0; else exit 1; }'
      exit $?
      ;;
    session-key-mlkem)
      # --rewrapKeyType has long accepted "mlkem:768" as a choice (it shares
      # PUBLIC_KEY_ALGORITHMS with --encapKeyType, used for KAS-managed-key
      # mechanisms), so grepping --help for it would false-positive on builds
      # that predate decryptStreamFrom() actually forwarding the requested
      # algorithm to unwrapKey(). Use the explicit supportedFeatures list from
      # --version instead, which is hardcoded and scoped to this capability.
      set -o pipefail
      "$CLI" --version | jq -e '.supportedFeatures | index("session-key-mlkem")' >/dev/null
      exit $?
      ;;
    mechanism-xwing)
      # The --encapKeyType choices are web-sdk's KEY_ALGORITHMS, the list it
      # can wrap a KAS key for. No release has X-Wing yet.
      set -o pipefail
      "$CLI" help | grep -i 'hpqt:xwing'
      exit $?
      ;;
    mechanism-secpmlkem)
      # As mechanism-xwing. web-sdk#1049 adds both secp+ML-KEM hybrids to
      # KEY_ALGORITHMS, which turns this on without an edit here.
      set -o pipefail
      "$CLI" help | grep -i 'hpqt:secp256r1-mlkem768'
      exit $?
      ;;
    dpop | dpop_nonce_challenge)
      # Ask the CLI. web-sdk#991 adds `opentdf supports <feature>` alongside
      # `--dpop=ALG` and `--dpopKey`, and its yargs `choices` reject any name
      # the build does not implement -- so a build with DPoP but without the
      # DPoP-Nonce retry (web-sdk#993) answers no for dpop_nonce_challenge
      # instead of inheriting the dpop answer.
      #
      # Every release before #991 has only a bare boolean `--dpop`: no DPoP
      # proof on the token request, and an RSA key whatever was asked for.
      # Look for the subcommand in `help` rather than calling it blind, since
      # an older yargs may answer an unknown command with help and exit 0.
      if ! "$CLI" help | grep 'supports <feature>' >/dev/null; then
        echo "$2 unsupported: this CLI predates \`opentdf supports\` and --dpop=ALG (web-sdk#991)"
        exit 1
      fi
      if "$CLI" supports "$2"; then
        exit 0
      fi
      # Exit 1 whatever the CLI returned: 2 means "no such case" in this shim.
      echo "$2 unsupported: \`opentdf supports $2\` said no"
      exit 1
      ;;
    dpop_post_htm)
      echo "dpop_post_htm unsupported: the js CLI signs the request's method"
      exit 1
      ;;
    dpop_path_htu)
      # No released CLI sends a DPoP proof at all; web-sdk#991 signs full URLs.
      echo "dpop_path_htu unsupported: the js CLI never signs path-only proofs"
      exit 1
      ;;
    chunky)
      # web-sdk omits a segment's sizes when they equal the manifest defaults
      # and defaults them back on read. Both halves predate any version we
      # test. See DSPX-4591.
      exit 0
      ;;
    http_range_source | partial_decrypt)
      # Shipped together in web-sdk#1093 (DSPX-5116).
      set -o pipefail
      "$CLI" help | grep -- '--offset'
      exit $?
      ;;
    zip64-at-2gib)
      # web-sdk writes the ZIP64 sentinel unconditionally, so it is trivially
      # on the right side of the 2 GiB switch point. Predates any version we
      # test. See DSPX-4591.
      exit 0
      ;;
    *)
      echo "Unknown feature: $2"
      exit 2
      ;;
  esac
fi

XTEST_DIR=$SCRIPT_DIR
while [[ "$XTEST_DIR" != "/" ]]; do
  if [[ -f "$XTEST_DIR/pyproject.toml" ]] && grep -q 'name = "xtest"' "$XTEST_DIR/pyproject.toml"; then
    break
  fi
  XTEST_DIR=$(dirname "$XTEST_DIR")
done

if [[ "$XTEST_DIR" = "/" ]]; then
  echo "xtest root (pyproject.toml with name = \"xtest\") not found."
  exit 1
fi

# Capture any caller-set overrides before test.env unconditionally resets them.
_pre_clientid="${CLIENTID:-}"
_pre_clientsecret="${CLIENTSECRET:-}"

# shellcheck disable=SC1091
source "$XTEST_DIR"/test.env

# Restore caller overrides (e.g. from pytest monkeypatch for DPoP client).
[[ -n "$_pre_clientid" ]] && CLIENTID="$_pre_clientid"
[[ -n "$_pre_clientsecret" ]] && CLIENTSECRET="$_pre_clientsecret"

if [[ "$2" =~ ^https?:// ]]; then
  src_file="$2"
else
  src_file=$(realpath "$2")
fi
dst_file=$(realpath "$(dirname "$3")")/$(basename "$3")

args=(
  --output "$dst_file"
  --kasEndpoint "$KASURL"
  --oidcEndpoint "$KCFULLURL"
  --auth "${CLIENTID:-opentdf}:${CLIENTSECRET:-secret}"
)

# web-sdk#991: --dpop takes an optional algorithm and generates an ephemeral key
# of that type, so XT_WITH_DPOP=ES256 is what makes the proof EC. Attach it
# with `=`, the form the CLI documents.
if [[ -n "$XT_WITH_DPOP" ]]; then
  args+=("--dpop=$XT_WITH_DPOP")
fi
if [[ -n "$XT_WITH_DPOP_KEY" ]]; then
  if [[ ! -f "$XT_WITH_DPOP_KEY" ]]; then
    echo "Invalid or missing DPoP key file: $XT_WITH_DPOP_KEY"
    exit 1
  fi
  # Resolved now: the CLI runs from $SCRIPT_DIR.
  args+=(--dpopKey "$(realpath "$XT_WITH_DPOP_KEY")")
fi

args+=(--containerType tdf3)

if [[ -n "$XT_WITH_ATTRIBUTES" ]]; then
  attributes="$XT_WITH_ATTRIBUTES"
  if [[ -f "$attributes" ]]; then
    attributes=$(realpath "$attributes")
    xtlog "Attributes are a file: $attributes"
    args+=(--attributes "$attributes")
  else
    # Attributes are a comma separated list
    xtlog "Attributes are: $attributes"
    args+=(--attributes "$attributes")
  fi
fi

if [[ -n "$XT_WITH_ASSERTIONS" ]]; then
  assertions="$XT_WITH_ASSERTIONS"
  if [[ -f "$assertions" ]]; then
    assertions=$(realpath "$assertions")
    xtlog "Assertions are a file: $assertions"
    args+=(--assertions "$assertions")
  elif [[ "$(echo "$assertions" | jq -e . >/dev/null 2>&1 && echo valid || echo invalid)" == "valid" ]]; then
    # Assertions are plain json
    xtlog "Assertions are plain json: $assertions"
    args+=(--assertions "$assertions")
  else
    echo "Invalid or missing assertion file: $assertions"
    exit 1
  fi
fi

if [[ -n "$XT_WITH_ASSERTION_VERIFICATION_KEYS" ]]; then
  verification_keys="$XT_WITH_ASSERTION_VERIFICATION_KEYS"
  if [[ -f "$verification_keys" ]]; then
    verification_keys=$(realpath "$verification_keys")
    xtlog "Verification keys are a file: $verification_keys"
    args+=(--assertionVerificationKeys "$verification_keys")
  else
    echo "Invalid or missing verification keys file: $verification_keys"
    exit 1
  fi
fi

if ! cd "$SCRIPT_DIR"; then
  echo "failed: [cd $SCRIPT_DIR]"
  exit 1
fi

# Log a CLI invocation with the --auth secret masked, so test logs never capture
# client credentials. The real (unmasked) args are still used for execution.
xtlog_redacted() {
  local out=() a mask_next=0
  for a in "$@"; do
    if [[ "$mask_next" == 1 ]]; then
      out+=("${a%%:*}:***")
      mask_next=0
    elif [[ "$a" == "--auth" ]]; then
      out+=("$a")
      mask_next=1
    else
      out+=("$a")
    fi
  done
  xtlog "${out[@]}"
  return 0
}

if [[ "$1" == "encrypt" ]]; then
  if "$CLI" help | grep -q autoconfigure; then
    args+=(--policyEndpoint "$PLATFORMURL" --autoconfigure true)
  fi
  if [[ "$XT_WITH_ECDSA_BINDING" == "true" ]]; then
    args+=(--policyBinding ecdsa)
  fi
  if [[ "$XT_WITH_PLAINTEXT_POLICY" == "true" ]]; then
    args+=(--policyType plaintext)
  fi
  if [[ -n "$XT_WITH_TARGET_MODE" ]]; then
    args+=(--tdfSpecVersion "$XT_WITH_TARGET_MODE")
  fi

  xtlog_redacted "$CLI" encrypt "$src_file" "${args[@]}"
  "$CLI" encrypt "$src_file" "${args[@]}"
elif [[ "$1" == "decrypt" ]]; then
  if [[ "$XT_WITH_VERIFY_ASSERTIONS" == 'false' ]]; then
    args+=(--noVerifyAssertions)
  fi
  if [[ -n "$XT_WITH_SESSION_KEY_ALGORITHM" ]]; then
    args+=(--rewrapKeyType "$XT_WITH_SESSION_KEY_ALGORITHM")
  fi
  if [[ -n "$XT_WITH_KAS_ALLOW_LIST" ]]; then
    args+=(--allowList "$XT_WITH_KAS_ALLOW_LIST")
  fi
  if [[ "$XT_WITH_IGNORE_KAS_ALLOWLIST" == "true" ]]; then
    args+=(--ignoreAllowList)
  fi
  if [[ -n "$XT_WITH_PLAINTEXT_RANGE" ]]; then
    args+=(--offset "${XT_WITH_PLAINTEXT_RANGE%%:*}")
    range_length="${XT_WITH_PLAINTEXT_RANGE#*:}"
    if [[ -n "$range_length" ]]; then
      args+=(--length "$range_length")
    fi
  fi
  # only ignore allowlist if the kas allowlist fetching from kas registry has not been implemented
  if "$CLI" help | grep -q 'from "/key-access-servers" endpoint'; then
    args+=(--policyEndpoint "$PLATFORMURL")
  else
    args+=(--ignoreAllowList)
  fi

  xtlog_redacted "$CLI" decrypt "$src_file" "${args[@]}"
  "$CLI" decrypt "$src_file" "${args[@]}"
else
  echo "Incorrect argument provided"
  exit 1
fi

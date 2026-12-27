#!/usr/bin/env bash
# Publish a verified in-repo Homebrew formula to an existing tap checkout.
#
# The caller clones the tap and supplies push credentials. This script never
# clones, creates repositories, or handles tokens: it copies the already
# verified formula into the local tap checkout, commits it, and pushes the
# tap's main branch. The tap's own version decides whether to update, so a
# re-run repairs a stale tap and a delayed older release cannot overwrite a
# newer one.
set -euo pipefail

TAP_DIR=""
FORMULA=""
VERSION=""

usage() {
  cat <<'EOF'
Usage: scripts/publish-homebrew-tap.sh --tap-dir DIR --formula FILE --version X.Y.Z

Copy a verified Formula/gramps-web-mcp.rb into an existing tap checkout,
commit it, and push it to the tap's main branch.

Options:
  --tap-dir DIR      Existing git checkout of the Homebrew tap
  --formula FILE     Verified formula file to publish
  --version X.Y.Z    Final release version being published
  -h, --help         Show this help

The tap's own version decides whether to update: a tap that already carries a
newer version is left untouched, and identical content is a no-op.
EOF
}

require_value() {
  if [[ $# -lt 2 || -z "${2:-}" ]]; then
    printf '%s requires a value\n' "$1" >&2
    usage >&2
    exit 2
  fi
}

while (($#)); do
  case "$1" in
    --tap-dir) require_value "$@"; TAP_DIR="$2"; shift 2 ;;
    --formula) require_value "$@"; FORMULA="$2"; shift 2 ;;
    --version) require_value "$@"; VERSION="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ -z "$TAP_DIR" || -z "$FORMULA" || -z "$VERSION" ]]; then
  printf '%s\n' '--tap-dir, --formula, and --version are required' >&2
  usage >&2
  exit 2
fi

if [[ ! "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  printf 'version must be a final X.Y.Z release: %s\n' "$VERSION" >&2
  exit 2
fi

if [[ ! -d "$TAP_DIR" ]] \
  || ! git -C "$TAP_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  printf 'tap directory is not a git work tree: %s\n' "$TAP_DIR" >&2
  exit 2
fi

if [[ ! -f "$FORMULA" || ! -r "$FORMULA" ]]; then
  printf 'formula file is not readable: %s\n' "$FORMULA" >&2
  exit 2
fi

# Make the source formula path absolute before changing into the tap checkout.
if [[ "$FORMULA" != /* ]]; then
  FORMULA="$(cd "$(dirname "$FORMULA")" && pwd)/$(basename "$FORMULA")"
fi

formula_version() {
  local line url
  while IFS= read -r line; do
    if [[ "$line" =~ ^[[:space:]]*version[[:space:]]+\"([^\"]+)\" ]]; then
      printf '%s\n' "${BASH_REMATCH[1]}"
      return 0
    fi
    if [[ "$line" =~ ^[[:space:]]*url[[:space:]]+\"([^\"]+)\" ]]; then
      url="${BASH_REMATCH[1]}"
      if [[ "$url" =~ gramps_web_mcp-([^/]+)\.tar\.gz ]]; then
        printf '%s\n' "${BASH_REMATCH[1]}"
        return 0
      fi
      if [[ "$url" =~ /v([^/]+)\.tar\.gz ]]; then
        printf '%s\n' "${BASH_REMATCH[1]}"
        return 0
      fi
    fi
  done < "$1"
}

# The caller names the release being published; the formula content must
# actually be that release. This keeps a stale or prerelease formula from
# being published under a final --version on the manual backfill path.
source_version="$(formula_version "$FORMULA")"
if [[ -z "$source_version" ]]; then
  printf 'source formula has no version field or recognizable version in url: %s\n' "$FORMULA" >&2
  exit 2
fi
if [[ "$source_version" != "$VERSION" ]]; then
  printf 'source formula version %s does not match --version %s: %s\n' \
    "$source_version" "$VERSION" "$FORMULA" >&2
  exit 2
fi

cd "$TAP_DIR"

tap_formula="Formula/gramps-web-mcp.rb"
tap_version=""
if [[ -f "$tap_formula" ]]; then
  tap_version="$(formula_version "$tap_formula")"
fi

if [[ -n "$tap_version" && "$tap_version" != "$VERSION" ]]; then
  newest="$(printf '%s\n%s\n' "$tap_version" "$VERSION" | sort -V | tail -n 1)"
  if [[ "$newest" == "$tap_version" ]]; then
    printf 'Tap formula version %s is newer than %s; leaving it unchanged.\n' \
      "$tap_version" "$VERSION"
    exit 0
  fi
fi

mkdir -p "$(dirname "$tap_formula")"
cp "$FORMULA" "$tap_formula"

# Respect an identity the caller already configured; only fill in the
# github-actions[bot] identity when the checkout has none.
if ! git config user.name >/dev/null; then
  git config user.name "github-actions[bot]"
fi
if ! git config user.email >/dev/null; then
  git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
fi

git add -- "$tap_formula"
# Keep both the no-op check and the commit path-limited so an unrelated file
# that is already staged in the supplied checkout is never committed or
# pushed to the public tap.
if git diff --cached --quiet -- "$tap_formula"; then
  printf 'Tap formula is already current for %s.\n' "$VERSION"
  exit 0
fi

git commit -m "Refresh Homebrew formula for ${VERSION}" -- "$tap_formula"
git push origin HEAD:main
printf 'Published Homebrew formula for %s to tap commit %s.\n' \
  "$VERSION" "$(git rev-parse HEAD)"
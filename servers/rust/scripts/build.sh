#!/bin/bash -e

function usage() {
  echo "Usage: $0 [--litecore <dir> | --ref <git-ref>] [--debug]"
  echo
  echo "Builds the Rust LiteCore test server. LiteCore comes from vendor/litecore, which is:"
  echo "  --litecore <dir>   a symlink to an existing TouchDB5 (Rust LiteCore) checkout, or"
  echo "  --ref <git-ref>    a fresh clone of $LITECORE_REPO at that ref."
  echo "If neither is given, an existing vendor/litecore is used as-is; if there is none, main is cloned."
  exit 1
}

LITECORE_REPO="https://github.com/couchbaselabs/TouchDB5.git"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" &>/dev/null && pwd)"
CRATE_DIR="${SCRIPT_DIR}/.."
VENDOR_LITECORE="${CRATE_DIR}/vendor/litecore"

LITECORE_DIR=""
REF=""
PROFILE="release"
while [ "$#" -gt 0 ]; do
  case "$1" in
    --litecore)
      LITECORE_DIR="$2"
      shift 2
      ;;
    --ref)
      REF="$2"
      shift 2
      ;;
    --debug)
      PROFILE="dev"
      shift
      ;;
    *) usage ;;
  esac
done
if [ -n "$LITECORE_DIR" ] && [ -n "$REF" ]; then
  usage
fi

mkdir -p "${CRATE_DIR}/vendor"
if [ -n "$LITECORE_DIR" ]; then
  rm -rf "$VENDOR_LITECORE"
  ln -s "$(cd "$LITECORE_DIR" && pwd)" "$VENDOR_LITECORE"
elif [ -n "$REF" ] || [ ! -e "$VENDOR_LITECORE" ]; then
  rm -rf "$VENDOR_LITECORE"
  git clone --depth 1 --branch "${REF:-main}" "$LITECORE_REPO" "$VENDOR_LITECORE"
fi
if [ ! -f "${VENDOR_LITECORE}/ffi/Cargo.toml" ]; then
  echo "Error: ${VENDOR_LITECORE} is not a TouchDB5 (Rust LiteCore) checkout"
  exit 1
fi

cd "$CRATE_DIR"
cargo build --profile "$PROFILE"
if [ "$PROFILE" = "dev" ]; then
  echo "Built ${CRATE_DIR}/target/debug/testserver"
else
  echo "Built ${CRATE_DIR}/target/release/testserver"
fi

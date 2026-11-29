#!/usr/bin/env bash
set -euo pipefail

sigil_sha=1b77e84b5364f6ee4273d6de901e38dbb967716e
rust_version=1.100.0
repo_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT

sigil_root=${SIGIL_SOURCE:-"$scratch/sigil"}
if [[ -z ${SIGIL_SOURCE:-} ]]; then
  git init -q "$sigil_root"
  git -C "$sigil_root" fetch --no-tags --depth=1 https://github.com/goodnasubi/sigil.git "$sigil_sha"
  git -C "$sigil_root" checkout --quiet --detach FETCH_HEAD
fi
if [[ $(git -C "$sigil_root" rev-parse HEAD) != "$sigil_sha" ]] ||
   [[ -n $(git -C "$sigil_root" status --porcelain --untracked-files=all) ]]; then
  printf 'SIGIL_SOURCE must be a clean checkout of %s.\n' "$sigil_sha" >&2
  exit 1
fi

export CARGO_TARGET_DIR=${CARGO_TARGET_DIR:-"$scratch/target"}
CARGO_TARGET_DIR=$(mkdir -p -- "$CARGO_TARGET_DIR" && cd -- "$CARGO_TARGET_DIR" && pwd)
rustup toolchain install "$rust_version" --profile minimal
cargo +"$rust_version" build --locked --manifest-path "$sigil_root/Cargo.toml" --bin sigil
sigil="$CARGO_TARGET_DIR/debug/sigil"

root="$repo_root/sigil"
entry="$root/stage1_test.sigil"
"$sigil" fmt --check "$root"/*.sigil
"$sigil" check --root "$root" "$entry"
"$sigil" build --root "$root" "$entry" main -o "$scratch/stage1-test"
evaluator=$("$sigil" run --root "$root" "$entry" main)
native=$("$scratch/stage1-test")
if [[ $evaluator != 0 || $native != 0 ]]; then
  printf 'Stage 1 case number (0 means pass): evaluator=%s native=%s\n' "$evaluator" "$native" >&2
  exit 1
fi
printf 'Stage 1 tests passed in the SIR evaluator and native executable.\n'

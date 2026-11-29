#!/usr/bin/env bash
set -euo pipefail

sigil_sha=1b77e84b5364f6ee4273d6de901e38dbb967716e
sigil_db_sha=9483e36f08c35bfc62b3beeb008a531887506037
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

sigil_db_root=${SIGIL_DB_SOURCE:-"$scratch/sigil-db"}
if [[ -z ${SIGIL_DB_SOURCE:-} ]]; then
  git init -q "$sigil_db_root"
  git -C "$sigil_db_root" fetch --no-tags --depth=1 https://github.com/goodnasubi/sigil-db.git "$sigil_db_sha"
  git -C "$sigil_db_root" checkout --quiet --detach FETCH_HEAD
fi
if [[ $(git -C "$sigil_db_root" rev-parse HEAD) != "$sigil_db_sha" ]] ||
   [[ -n $(git -C "$sigil_db_root" status --porcelain --untracked-files=all) ]]; then
  printf 'SIGIL_DB_SOURCE must be a clean checkout of %s.\n' "$sigil_db_sha" >&2
  exit 1
fi

export CARGO_TARGET_DIR=${CARGO_TARGET_DIR:-"$scratch/target"}
CARGO_TARGET_DIR=$(mkdir -p -- "$CARGO_TARGET_DIR" && cd -- "$CARGO_TARGET_DIR" && pwd)
rustup toolchain install "$rust_version" --profile minimal
cargo +"$rust_version" build --locked --manifest-path "$sigil_root/Cargo.toml" --bin sigil
sigil="$CARGO_TARGET_DIR/debug/sigil"

root="$repo_root/sigil"
"$sigil" fmt --check "$root"/*.sigil

# Prepare isolated compilation root with sigil-db dependency
stage_root="$scratch/src_root"
mkdir -p "$stage_root"
cp -r "$root"/* "$stage_root/"
cp -r "$sigil_db_root/db" "$stage_root/"

# Stage 1: DAG, dispatching, and mock execution
"$sigil" check --root "$stage_root" "$stage_root/stage1_test.sigil"
"$sigil" build --root "$stage_root" "$stage_root/stage1_test.sigil" main -o "$scratch/stage1-test"
evaluator=$("$sigil" run --root "$stage_root" "$stage_root/stage1_test.sigil" main)
native=$("$scratch/stage1-test")
if [[ $evaluator != 0 || $native != 0 ]]; then
  printf 'Stage 1 case number (0 means pass): evaluator=%s native=%s\n' "$evaluator" "$native" >&2
  exit 1
fi
printf 'Stage 1 tests passed in the SIR evaluator and native executable.\n'

# Stage 2: sigil-db persistence, crash recovery, and durability
"$sigil" check --root "$stage_root" "$stage_root/stage2_persistence_test.sigil"
"$sigil" build --root "$stage_root" "$stage_root/stage2_persistence_test.sigil" main -o "$scratch/stage2-test"
native2_output=$(ORCHESTRA_TEST_DB="$scratch/stage2_db" "$scratch/stage2-test")
native2=$(printf '%s\n' "$native2_output" | tail -n 1)
if [[ $native2 != 0 ]]; then
  printf 'Stage 2 test failed with output:\n%s\n' "$native2_output" >&2
  exit 1
fi
printf 'Stage 2 persistence tests passed.\n'

# Stage 2: Process force-kill durability test
python3 "$repo_root/tests/stage2_durability.py" "$scratch/stage2-test"
printf 'Stage 2 durability tests passed.\n'

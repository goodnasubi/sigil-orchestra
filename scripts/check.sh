#!/usr/bin/env bash
set -euo pipefail

server_output=
if [[ $# != 0 ]]; then
  if [[ $# != 2 || $1 != --build-server || -z $2 ]]; then
    printf 'Usage: %s [--build-server output]\n' "$0" >&2
    exit 2
  fi
  server_output=$2
fi

sigil_sha=d7ac5a98e76057e943217a30375a18b1468c2496
# 更新時の注意: sigil/orchestra_process.sigil の stop_component は Container の内部キー "restart:<id>" を直接削除する。
# container_sha を更新したらキー形式と公開の消去 API の有無を再確認すること。
container_sha=6d42183935ffce211e2841da4c175ff58abee8d0
herald_sha=c02dd0db5c52d3f5fe455d975c9c11d824b4de42
summon_sha=54d2781bfe7c3e7e05956552611c3a2c8456f45d
argus_sha=113aeed4932d841d752d752e77dc767ed6b4c886
rune_sha=1aa36a7b571dd6ef1c211edb9514d6398c7d593d
sigix_sha=430b484b4f8d35f313a857974f7d1d63ad06cad3
sigil_db_sha=9483e36f08c35bfc62b3beeb008a531887506037
rust_version=1.100.0
repo_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT

pinned_source() {
  local repo=$1 sha=$2 dir=$3
  if [[ ! -d $dir ]]; then
    git init -q "$dir"
    git -C "$dir" fetch --no-tags --depth=1 "https://github.com/goodnasubi/$repo.git" "$sha" >&2
    git -C "$dir" checkout --quiet --detach FETCH_HEAD
  fi
  if [[ $(git -C "$dir" rev-parse HEAD) != "$sha" ]] ||
     [[ -n $(git -C "$dir" status --porcelain --untracked-files=all) ]]; then
    printf '%s must be a clean checkout of %s.\n' "$dir" "$sha" >&2
    return 1
  fi
  printf '%s\n' "$dir"
}

sigil_root=$(pinned_source sigil "$sigil_sha" "${SIGIL_SOURCE:-"$scratch/sigil"}")
sigil_db_root=$(pinned_source sigil-db "$sigil_db_sha" "${SIGIL_DB_SOURCE:-"$scratch/sigil-db"}")
container_root=$(pinned_source sigil-container "$container_sha" "$scratch/container")
herald_root=$(pinned_source sigil-herald-queue "$herald_sha" "$scratch/herald")
summon_root=$(pinned_source sigil-summon-functions "$summon_sha" "$scratch/summon")
argus_root=$(pinned_source sigil-argus-observe "$argus_sha" "$scratch/argus")

rune_root=$(pinned_source sigil-rune-auth "$rune_sha" "$scratch/rune")
sigix_root=$(pinned_source sigix "$sigix_sha" "$scratch/sigix")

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

cp -r "$container_root/container" "$stage_root/"
cp "$herald_root"/herald_{client,persistence,queue,server,wire}.sigil "$stage_root/"
cp "$summon_root"/sigil/summon_{core,entrance,execution,observe}.sigil "$stage_root/"
cp "$argus_root"/argus_observe.sigil "$stage_root/"
cp "$rune_root/sigil/rune_auth.sigil" "$stage_root/"
cp "$argus_root"/argus_{collect,health,query,receive}.sigil "$stage_root/"
cp -r "$sigix_root/sigix" "$stage_root/"

if [[ -n $server_output ]]; then
  "$sigil" build --root "$stage_root" "$stage_root/orchestra_server.sigil" main -o "$server_output"
  exit
fi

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

# Stage 3: boundaries against the pinned components
"$sigil" check --root "$stage_root" "$stage_root/stage3_test.sigil"
"$sigil" build --root "$stage_root" "$stage_root/stage3_test.sigil" main -o "$scratch/stage3-test"
native3=$(ORCHESTRA_TEST_QUEUE_DB="$scratch/stage3_db" "$scratch/stage3-test" | tail -n 1)
if [[ $native3 != 0 ]]; then
  printf 'Stage 3 test failed with case %s.\n' "$native3" >&2
  exit 1
fi
printf 'Stage 3 component boundary and restart policy tests passed.\n'

# Stage 4: HTTP authentication, dashboard and Argus outage recovery
"$sigil" check --root "$stage_root" "$stage_root/stage4_test.sigil"
"$sigil" build --root "$stage_root" "$stage_root/stage4_test.sigil" main -o "$scratch/stage4-test"
native4=$(ORCHESTRA_TEST_DB="$scratch/stage4_db" "$scratch/stage4-test" | tail -n 1)
if [[ $native4 != 0 ]]; then
  printf 'Stage 4 test failed with case %s.\n' "$native4" >&2
  exit 1
fi
printf 'Stage 4 HTTP, dashboard and telemetry tests passed.\n'

"$sigil" build --root "$stage_root" "$stage_root/orchestra_server.sigil" main -o "$scratch/orchestra-server"
"$sigil" build --root "$stage_root" "$stage_root/stage4_argus_test_server.sigil" main -o "$scratch/argus-test-server"
"$sigil" build --root "$sigix_root" "$sigix_root/main.sigil" main -o "$scratch/sigix-server"
python3 "$repo_root/tests/stage4_http.py" "$scratch/orchestra-server" "$scratch/sigix-server" "$scratch/argus-test-server"
printf 'Stage 4 sigix and Argus integration passed.\n'

# Stage 5: workflow resource boundaries and history retention
"$sigil" check --root "$stage_root" "$stage_root/stage5_boundaries_test.sigil"
"$sigil" build --root "$stage_root" "$stage_root/stage5_boundaries_test.sigil" main -o "$scratch/stage5-boundaries"
boundary_case=$("$scratch/stage5-boundaries")
if [[ $boundary_case != 0 ]]; then
  printf 'Stage 5 boundary test failed with case %s.\n' "$boundary_case" >&2
  exit 1
fi

"$sigil" check --root "$stage_root" "$stage_root/stage5_purge_test.sigil"
"$sigil" build --root "$stage_root" "$stage_root/stage5_purge_test.sigil" main -o "$scratch/stage5-purge"
purge_case=$(ORCHESTRA_TEST_DB="$scratch/stage5_db" "$scratch/stage5-purge" | tail -n 1)
if [[ $purge_case != 0 ]]; then
  printf 'Stage 5 history purge test failed with case %s.\n' "$purge_case" >&2
  exit 1
fi

"$sigil" check --root "$stage_root" "$stage_root/stage5_capacity_test.sigil"
"$sigil" build --root "$stage_root" "$stage_root/stage5_capacity_test.sigil" main -o "$scratch/stage5-capacity"
capacity_case=$(ORCHESTRA_TEST_DB="$scratch/stage5_capacity_db" "$scratch/stage5-capacity" | tail -n 1)
if [[ $capacity_case != 0 ]]; then
  printf 'Stage 5 restored-run capacity test failed with case %s.\n' "$capacity_case" >&2
  exit 1
fi
printf 'Stage 5 resource boundary, restored-run capacity and history purge tests passed.\n'

# Short, seed-fixed parser mutation run for ADR 0020 G2.
"$sigil" build --root "$stage_root" "$stage_root/stage5_boundaries_test.sigil" workflow_fuzz_digest -o "$scratch/stage5-fuzz"
fuzz_native=$("$scratch/stage5-fuzz")
fuzz_evaluator=$("$sigil" run --root "$stage_root" "$stage_root/stage5_boundaries_test.sigil" workflow_fuzz_digest)
if [[ ! $fuzz_native =~ ^[0-9]+$ || $fuzz_native != "$fuzz_evaluator" ]]; then
  printf 'Stage 5 workflow fuzz seed 7291 failed: evaluator=%s native=%s.\n' "$fuzz_evaluator" "$fuzz_native" >&2
  exit 1
fi
fuzz_golden=$(tr -d '[:space:]' < "$repo_root/docs/fuzz-golden-digest.txt")
if [[ $fuzz_native != "$fuzz_golden" ]]; then
  printf 'Stage 5 fuzz digest changed: golden=%s actual=%s. Review the parser change, then update docs/fuzz-golden-digest.txt.\n' "$fuzz_golden" "$fuzz_native" >&2
  exit 1
fi
printf 'Stage 5 workflow fuzz passed in the SIR evaluator and native executable and matches the golden digest.\n'

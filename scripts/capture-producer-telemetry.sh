#!/usr/bin/env bash
# Regenerate tests/fixtures/producers/*.jsonl from the real producers.
#
# Fetches each producer at the commit pinned in producer_capture/producers.json
# (the same commits agents-platform-bicep deploys), installs it in its own
# virtual environment and runs its own code with telemetry switched on:
#   ops-eval, rag-assistant  their test suites (their fakes stand in for AKS,
#                            ACR and Foundry; the emitting code is the real one)
#   ci-repair                its CLI in demo mode, scenarios S01-S05, one
#                            approval and one rejection
# No producer file is modified and nothing is patched. Requires git, python3.11+.
#
# Usage: scripts/capture-producer-telemetry.sh [WORK_DIR]
set -euo pipefail

repo="$(cd "$(dirname "$0")/.." && pwd)"
here="$repo/scripts/producer_capture"
work="${1:-$(mktemp -d)}"
out="$repo/tests/fixtures/producers"
python="${PYTHON:-python3}"
mkdir -p "$work" "$out"

pin() { "$python" -c 'import json,sys; print(json.load(open(sys.argv[1]))[sys.argv[2]][sys.argv[3]])' \
  "$here/producers.json" "$1" "$2"; }

fetch() {  # name -> $work/src/name at the pinned commit
  local name=$1 dir="$work/src/$1"
  rm -rf "$dir" && mkdir -p "$dir"
  git -C "$dir" init -q
  git -C "$dir" fetch -q --depth 1 "https://github.com/$(pin "$name" repository)" "$(pin "$name" ref)"
  git -C "$dir" checkout -q FETCH_HEAD
  "$python" -m venv "$work/venv-$name"
  "$work/venv-$name/bin/pip" install -q -e "$dir[dev]"
  if [[ -f "$dir/requirements-dev.txt" ]]; then
    "$work/venv-$name/bin/pip" install -q -r "$dir/requirements-dev.txt"
  fi
}

capture_tests() {  # name: run the producer's own test suite with the capture plugin
  local name=$1
  rm -rf "$work/out/$name"
  (cd "$work/src/$name" && CAPTURE_DIR="$work/out/$name" PYTHONPATH="$here:." \
    "$work/venv-$name/bin/python" -m pytest -q -p telemetry_capture -p no:cacheprovider)
}

for name in ops-eval rag-assistant ci-repair; do fetch "$name"; done
capture_tests ops-eval
capture_tests rag-assistant

ci="$work/out/ci-repair" && state="$work/ci-state" && rm -rf "$ci" "$state" && mkdir -p "$ci"
for scenario in S01 S02 S03 S04 S05; do
  (cd "$work/src/ci-repair" && AGENT_TELEMETRY_FILE="$ci/cli_run_$scenario.jsonl" \
    "$work/venv-ci-repair/bin/python" -m ci_repair.cli run --scenario "$scenario" --mode demo \
    --thread "t-$scenario" --output "$state" >/dev/null)
done
(cd "$work/src/ci-repair" && AGENT_TELEMETRY_FILE="$ci/cli_approve_S01.jsonl" \
  "$work/venv-ci-repair/bin/python" -m ci_repair.cli approve --thread t-S01 --output "$state" >/dev/null)
(cd "$work/src/ci-repair" && AGENT_TELEMETRY_FILE="$ci/cli_reject_S02.jsonl" \
  "$work/venv-ci-repair/bin/python" -m ci_repair.cli reject --thread t-S02 --output "$state" >/dev/null)

for name in ops-eval rag-assistant ci-repair; do
  "$python" "$here/build_fixture.py" "$work/out/$name" "$out/$name.jsonl"
done

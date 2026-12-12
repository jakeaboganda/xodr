#!/bin/sh
# Generates, runs and scores the corpus for each seed given, under
# target/eval/SEED. Run from the repository root: sh eval/run.sh 1 2 3
set -e
CARGO_PROFILE_RELEASE_OVERFLOW_CHECKS=true CARGO_PROFILE_RELEASE_DEBUG_ASSERTIONS=true \
  cargo build --release -p xodr-eval
for seed in "$@"; do
  out=target/eval/$seed
  rm -rf "$out"
  uv run eval/gen.py "$out" "$seed" tests/data/*.xodr
  uv run eval/run.py "$out"
  uv run eval/analyze.py "$out" > "$out/report.txt"
  echo "wrote $out/report.txt"
done

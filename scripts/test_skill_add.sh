#!/usr/bin/env bash
set -euo pipefail

echo "=== Testing npx skills add local ==="

output=$(npx skills add -l . 2>&1) || {
  echo "FAIL: npx skills add exited non-zero"
  exit 1
}

if echo "$output" | grep -q "Found 1 skill"; then
  echo "PASS: skill discovered"
else
  echo "FAIL: expected 'Found 1 skill' not found"
  exit 1
fi

if echo "$output" | grep -q "skill-distill"; then
  echo "PASS: skill-distill listed"
else
  echo "FAIL: skill-distill not listed"
  exit 1
fi

echo "=== All checks passed ==="
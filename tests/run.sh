#!/usr/bin/env bash
# 跑完 tests/ 底下所有 t_*.py。用 repo 裡的 venv，不需要額外安裝東西。
cd "$(dirname "$0")/.." || exit 1
fail=0
for t in tests/t_*.py; do
  out=$(venv/bin/python "$t" 2>&1)
  if [ $? -eq 0 ]; then
    printf '%-22s ✅ %s\n' "$(basename "$t")" "$(echo "$out" | grep -oE '（[0-9]+/[0-9]+）' | tail -1)"
  else
    printf '%-22s ❌\n' "$(basename "$t")"; echo "$out" | tail -15; fail=1
  fi
done
exit $fail

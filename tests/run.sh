#!/usr/bin/env bash
# 跑完 tests/ 底下所有 t_*.py。用 repo 裡的 venv，不需要額外安裝東西。
cd "$(dirname "$0")/.." || exit 1
fail=0

# 先做靜態檢查。用錯模組別名、同名類別互相覆蓋這種錯，跑到 Discord 上才發現
# 的代價是「使用者點了按鈕沒反應」——實測就發生過一次。
if venv/bin/python -m pyflakes --version >/dev/null 2>&1; then
  issues=$(venv/bin/python -m pyflakes ./*.py 2>&1 \
    | grep -vE "imported but unused|f-string is missing|unable to detect undefined")
  if [ -n "$issues" ]; then
    printf '%-22s ❌\n' "pyflakes"; echo "$issues"; fail=1
  else
    printf '%-22s ✅\n' "pyflakes"
  fi
fi

for t in tests/t_*.py; do
  out=$(venv/bin/python "$t" 2>&1)
  if [ $? -eq 0 ]; then
    printf '%-22s ✅ %s\n' "$(basename "$t")" "$(echo "$out" | grep -oE '（[0-9]+/[0-9]+）' | tail -1)"
  else
    printf '%-22s ❌\n' "$(basename "$t")"; echo "$out" | tail -15; fail=1
  fi
done
exit $fail

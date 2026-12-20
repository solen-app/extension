#!/usr/bin/env bash
# 禁止使用注释或警告过滤器压制静态检查与测试警告。
set -euo pipefail

found=0

check() {
  local status=0
  "${@:2}" || status=$?
  case $status in
    0)
      echo "以上位置$1" >&2
      found=1
      ;;
    1) ;;
    *)
      echo "查找失败（退出码 ${status}）" >&2
      exit "$status"
      ;;
  esac
}

check "用了注释压制检查" git grep --untracked -niE \
  -e '#[[:space:]]*((ruff|flake8)[[:space:]]*:[[:space:]]*)?noqa' \
  -e '#[[:space:]]*type[[:space:]]*:[[:space:]]*ignore' \
  -e '#[[:space:]]*(pyright|mypy)[[:space:]]*:' \
  -e '#[[:space:]]*(fmt[[:space:]]*:[[:space:]]*(off|skip)|isort[[:space:]]*:[[:space:]]*skip)' -- \
  'scripts/' 'tests/'

check "在 JS 中用了注释压制检查" git grep --untracked -niE \
  -e 'eslint-disable' \
  -e '@ts-(ignore|expect-error|nocheck)' \
  -e 'biome-ignore' -- \
  'src/'

check "压掉了警告" git grep --untracked -nE \
  -e '(mark|warnings)\.(filterwarnings|simplefilter)[[:space:]]*\(' -- \
  'scripts/' 'tests/'

exit "$found"

#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

required_files=(
  "scripts/extract_and_ocr.py"
  "scripts/ocr_vision.swift"
  "scripts/log_contract.py"
  "scripts/log_probe.py"
  ".log-contract.json"
  "test.sh"
)

for file in "${required_files[@]}"; do
  if [[ ! -f "$file" ]]; then
    echo "缺少必要文件: $file" >&2
    exit 1
  fi
done

python3 -m py_compile scripts/*.py

if [[ -n "${EXAM_VIDEO_SOLVER_INSTALL_DIR:-}" ]]; then
  install_dir="$EXAM_VIDEO_SOLVER_INSTALL_DIR"
  mkdir -p "$install_dir"
  cp -R scripts vendor SKILL.md README.md LICENSE THIRD_PARTY_NOTICES.md "$install_dir"/
  echo "已同步技能包到 $install_dir"
else
  echo "exam-video-solver 是本地 macOS 技能包，无需服务部署；已完成文件与语法校验。"
fi

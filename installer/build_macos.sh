#!/usr/bin/env bash
# ============================================================================
# 蛋蛋助手 macOS 打包脚本（在 macOS 上执行；同机产出 Intel 或 Apple Silicon 包，
# 跨架构需分别在对应机器/CI 上构建）
#
#   pip install pyinstaller
#   bash installer/build_macos.sh
#
# 产出：dist/蛋蛋助手.app 与 dist/蛋蛋助手-<arch>.dmg
# ============================================================================
set -euo pipefail
cd "$(dirname "$0")/.."

ARCH="$(uname -m)"

python -m PyInstaller --noconfirm --clean \
  --name 蛋蛋助手 \
  --windowed \
  --icon assets/logo.svg \
  --osx-bundle-identifier "com.dandanzhushou.app" \
  --collect-all PySide6 \
  --collect-data dandanzhushou \
  main.py

DMG="dist/蛋蛋助手-${ARCH}.dmg"
rm -f "$DMG"
hdiutil create -volname "蛋蛋助手" -srcfolder dist/蛋蛋助手.app \
  -ov -format UDZO "$DMG"
echo "完成：$DMG"
echo "分发前请使用 Apple Developer 证书进行 codesign 与 notarize（企业分发）。"

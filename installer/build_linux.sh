#!/usr/bin/env bash
# ============================================================================
# 蛋蛋助手 Linux (Ubuntu 20.04+ x86_64) 打包脚本
#
#   pip install pyinstaller
#   # 可选：下载 appimagetool 到 PATH 以生成 AppImage
#   bash installer/build_linux.sh
#
# 产出：dist/蛋蛋助手/（绿色目录），若存在 appimagetool 则额外生成 .AppImage
# 静默安装（AppImage 无需安装）；目录版可直接 cp 到 /opt 并放置 .desktop：
#   sudo cp -r dist/蛋蛋助手 /opt/ && sudo cp installer/dandanzhushou.desktop \
#       /usr/share/applications/
# ============================================================================
set -euo pipefail
cd "$(dirname "$0")/.."

python -m PyInstaller --noconfirm --clean \
  --name 蛋蛋助手 \
  --windowed \
  --icon assets/logo.svg \
  --collect-all PySide6 \
  --collect-data dandanzhushou \
  main.py

if command -v appimagetool >/dev/null 2>&1; then
  APPDIR="dist/AppDir"
  rm -rf "$APPDIR"
  mkdir -p "$APPDIR/usr"
  cp -r dist/蛋蛋助手 "$APPDIR/usr/"
  cp installer/dandanzhushou.desktop "$APPDIR/"
  cp assets/logo.png "$APPDIR/dandanzhushou.png"
  ln -sf usr/蛋蛋助手/蛋蛋助手 "$APPDIR/AppRun" 2>/dev/null || true
  printf '#!/bin/sh\ncd "$(dirname "$0")/usr/蛋蛋助手" && ./蛋蛋助手 "$@"\n' \
    > "$APPDIR/AppRun"
  chmod +x "$APPDIR/AppRun"
  appimagetool "$APPDIR" dist/蛋蛋助手-x86_64.AppImage
  echo "完成：dist/蛋蛋助手-x86_64.AppImage"
else
  echo "未找到 appimagetool，已生成绿色目录：dist/蛋蛋助手"
fi

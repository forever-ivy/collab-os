#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ARCH="$(uname -m)"
OUT_NAME="collab-os-linux-${ARCH}"

cd "$ROOT_DIR"

if [ ! -x ".venv/bin/pyinstaller" ] || ! .venv/bin/python -c 'from PySide6 import QtCore, QtGui, QtWidgets'; then
  echo "缺少 PyInstaller 或 Qt，先执行 .venv/bin/pip install -e '.[dev,ui]'" >&2
  exit 1
fi

rm -rf "build" "dist/${OUT_NAME}"

.venv/bin/pyinstaller \
  --noconfirm \
  --clean \
  --onedir \
  --name "collab-os" \
  --paths "src" \
  --hidden-import "collab_os.ui.codex_window" \
  --hidden-import "PySide6.QtCore" \
  --hidden-import "PySide6.QtGui" \
  --hidden-import "PySide6.QtWidgets" \
  --hidden-import "Xlib.support.unix_connect" \
  --hidden-import "Xlib.ext.shape" \
  --hidden-import "Xlib.ext.xfixes" \
  --hidden-import "Xlib.ext.composite" \
  --hidden-import "Xlib.ext.xtest" \
  --hidden-import "Xlib.keysymdef.latin1" \
  --hidden-import "Xlib.keysymdef.miscellany" \
  --hidden-import "Xlib.keysymdef.xkb" \
  --hidden-import "uvicorn.logging" \
  --hidden-import "uvicorn.loops.auto" \
  --hidden-import "uvicorn.protocols.http.auto" \
  --hidden-import "uvicorn.lifespan.on" \
  --collect-submodules "mcp.server" \
  --collect-submodules "mcp.shared" \
  --collect-submodules "mcp.types" \
  --exclude-module "mcp.cli" \
  --collect-submodules "starlette" \
  --collect-submodules "anyio" \
  src/collab_os/app.py

mv "dist/collab-os" "dist/${OUT_NAME}"
mkdir -p "dist/${OUT_NAME}/dsh"
cp "dsh/collab_os.patch.yml" "dist/${OUT_NAME}/dsh/collab_os.patch.yml"
cp "README.md" "dist/${OUT_NAME}/README.md"

echo "=== 打包完成 ==="
echo "架构: ${ARCH}"
echo "产物: ${ROOT_DIR}/dist/${OUT_NAME}"
ls -lh "dist/${OUT_NAME}/collab-os"
du -sh "dist/${OUT_NAME}"

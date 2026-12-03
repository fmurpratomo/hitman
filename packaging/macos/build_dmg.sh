#!/usr/bin/env bash
# Build Hitman.app and wrap it in a drag-to-Applications disk image.
#
#   packaging/macos/build_dmg.sh
#
# Produces dist/Hitman.app and dist/Hitman-<version>-<arch>.dmg. Everything the
# build installs goes into build/macos-venv, never into the project's .venv.
#
# HITMAN_BUILD_PYTHON       Python to bundle, when uv is available (default 3.12)
# HITMAN_CODESIGN_IDENTITY  a Developer ID to sign with instead of ad hoc
set -euo pipefail

cd "$(dirname "$0")/../.."
ROOT=$(pwd)
VENV="$ROOT/build/macos-venv"
WORK="$ROOT/build/macos"
VERSION=$(sed -n 's/^version = "\(.*\)"/\1/p' pyproject.toml | head -n 1)
ARCH=$(uname -m)
DMG="$ROOT/dist/Hitman-$VERSION-$ARCH.dmg"

if [[ "$(uname)" != "Darwin" ]]; then
  echo "Hitman.app can only be built on macOS." >&2
  exit 1
fi

echo "==> Build environment ($VENV)"
if command -v uv >/dev/null 2>&1; then
  [[ -x "$VENV/bin/python" ]] || uv venv --quiet --python "${HITMAN_BUILD_PYTHON:-3.12}" "$VENV"
  uv pip install --quiet --python "$VENV/bin/python" \
    -r requirements.txt -r packaging/macos/requirements.txt
else
  [[ -x "$VENV/bin/python" ]] || python3 -m venv "$VENV"
  "$VENV/bin/python" -m pip install --quiet --upgrade pip
  "$VENV/bin/python" -m pip install --quiet \
    -r requirements.txt -r packaging/macos/requirements.txt
fi
echo "    $("$VENV/bin/python" --version)"

echo "==> Icon"
"$VENV/bin/python" packaging/macos/make_icon.py "$WORK/Hitman.icns"

echo "==> Hitman.app"
HITMAN_ICON="$WORK/Hitman.icns" "$VENV/bin/python" -m PyInstaller \
  --noconfirm --clean --log-level WARN \
  --workpath "$WORK/pyinstaller" --distpath "$ROOT/dist" \
  packaging/macos/Hitman.spec
codesign --verify --deep --strict "$ROOT/dist/Hitman.app"

echo "==> Disk image"
STAGE="$WORK/dmg"
rm -rf "$STAGE"
mkdir -p "$STAGE"
ditto "$ROOT/dist/Hitman.app" "$STAGE/Hitman.app"
ln -s /Applications "$STAGE/Applications"
hdiutil create -quiet -ov -fs HFS+ -format UDZO \
  -volname "Hitman $VERSION" -srcfolder "$STAGE" "$DMG"

echo
echo "Built $DMG ($(du -h "$DMG" | cut -f1 | xargs))"

# PyInstaller spec for Hitman.app. Run through build_dmg.sh, which supplies
# the icon and the output folders; see the README's "macOS app" section.
# -*- mode: python -*-

import os
import re
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

HERE = Path(SPECPATH)
ROOT = HERE.parent.parent
VERSION = re.search(
    r'^version = "([^"]+)"', (ROOT / "pyproject.toml").read_text(), re.MULTILINE
).group(1)

a = Analysis(
    [str(HERE / "launcher.py")],
    pathex=[str(ROOT)],
    datas=[
        # Found through Path(__file__) at run time, so they keep their place
        # next to the hitman.web package.
        (str(ROOT / "hitman" / "web" / "templates"), "hitman/web/templates"),
        (str(ROOT / "hitman" / "web" / "static"), "hitman/web/static"),
    ],
    # uvicorn picks its event loop and protocols by name at run time, where
    # PyInstaller's import scan cannot see them.
    hiddenimports=collect_submodules("uvicorn"),
    excludes=["tkinter", "pytest", "IPython"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Hitman",
    console=False,
    argv_emulation=False,
    # None signs ad hoc, which Apple silicon requires of every binary. Set
    # HITMAN_CODESIGN_IDENTITY to a Developer ID to sign for distribution.
    codesign_identity=os.environ.get("HITMAN_CODESIGN_IDENTITY"),
)

coll = COLLECT(exe, a.binaries, a.datas, name="Hitman")

app = BUNDLE(
    coll,
    name="Hitman.app",
    icon=os.environ.get("HITMAN_ICON"),
    bundle_identifier="local.hitman",
    version=VERSION,
    info_plist={
        "CFBundleName": "Hitman",
        "CFBundleDisplayName": "Hitman",
        "CFBundleShortVersionString": VERSION,
        "CFBundleVersion": VERSION,
        "LSApplicationCategoryType": "public.app-category.developer-tools",
        "LSMinimumSystemVersion": "11.0",
        "NSHighResolutionCapable": True,
        "NSHumanReadableCopyright": "A local API testing client.",
        # The window loads the app from http://127.0.0.1. Loopback addresses
        # are already exempt from App Transport Security; this says so outright.
        "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},
    },
)

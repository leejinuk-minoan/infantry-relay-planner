# -*- mode: python ; coding: utf-8 -*-

from PyInstaller.utils.hooks import collect_all
from importlib.util import find_spec
from pathlib import Path


datas = [("src/relay_planner/static", "relay_planner/static")]
binaries = []
hiddenimports = []
for package in ("rasterio", "pyproj", "mgrs"):
    package_datas, package_binaries, package_hiddenimports = collect_all(package)
    datas += package_datas
    binaries += package_binaries
    hiddenimports += package_hiddenimports

# The mgrs wheel loads its ctypes extension from site-packages root rather
# than from inside the Python package, so collect_all() does not see it.
mgrs_package = Path(find_spec("mgrs").origin).resolve().parent
mgrs_libraries = list(mgrs_package.parent.glob("libmgrs*.pyd"))
if not mgrs_libraries:
    raise RuntimeError("libmgrs native extension was not found")
binaries.append((str(mgrs_libraries[0]), "."))

a = Analysis(
    ["src/relay_planner/desktop.py"],
    pathex=["src"],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest"],
    noarchive=False,
    optimize=1,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="InfantryRelayPlanner",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="InfantryRelayPlanner",
)

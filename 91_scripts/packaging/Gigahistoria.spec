# -*- mode: python ; coding: utf-8 -*-

from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules


scripts_root = Path(SPECPATH).resolve().parent
ui_dist = scripts_root / "ui" / "dist"
if not (ui_dist / "index.html").is_file():
    raise SystemExit("ui/dist is missing; run npm run build before PyInstaller")

common_hidden = (
    collect_submodules("uvicorn")
    + collect_submodules("fastapi")
    + collect_submodules("pydantic")
)
version_file = scripts_root / "packaging" / "VERSION"
if not version_file.is_file():
    raise SystemExit("packaging/VERSION is missing; use build-windows.ps1")
common_datas = [(str(ui_dist), "ui/dist"), (str(version_file), ".")]

ui_analysis = Analysis(
    [str(scripts_root / "gigahistoria_ui.py")],
    pathex=[str(scripts_root)],
    binaries=[],
    datas=common_datas,
    hiddenimports=common_hidden,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "pytest"],
    noarchive=False,
    optimize=1,
)
ui_pyz = PYZ(ui_analysis.pure)
ui_exe = EXE(
    ui_pyz,
    ui_analysis.scripts,
    [],
    exclude_binaries=True,
    name="Gigahistoria",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=True,
    disable_windowed_traceback=False,
)

doctor_analysis = Analysis(
    [str(scripts_root / "gigahistoria_doctor.py")],
    pathex=[str(scripts_root)],
    binaries=[],
    datas=[(str(version_file), ".")],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "pytest"],
    noarchive=False,
    optimize=1,
)
doctor_pyz = PYZ(doctor_analysis.pure)
doctor_exe = EXE(
    doctor_pyz,
    doctor_analysis.scripts,
    [],
    exclude_binaries=True,
    name="GigahistoriaDoctor",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=True,
    disable_windowed_traceback=False,
)

bundle = COLLECT(
    ui_exe,
    doctor_exe,
    ui_analysis.binaries,
    ui_analysis.datas,
    doctor_analysis.binaries,
    doctor_analysis.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="GigahistoriaPlatform",
)

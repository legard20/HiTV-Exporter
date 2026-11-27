# -*- mode: python ; coding: utf-8 -*-
import importlib.util
from PyInstaller.utils.hooks import collect_data_files
from PyInstaller.utils.hooks import collect_submodules

datas = [('assets/hitv_exporter.ico', 'assets')]
hiddenimports = [
    'PySide6.QtCore', 'PySide6.QtGui', 'PySide6.QtWidgets',
    'webrtcvad', '_webrtcvad', 'auditok', 'srt', 'chardet',
    'numpy', 'numpy.fft', 'pysubs2', 'rich', 'tqdm', 'ffmpeg',
    'audio_matcher', 'auto_namer', 'season_identifier',
]
if importlib.util.find_spec('scipy') is not None:
    hiddenimports += collect_submodules('scipy.signal')
datas += collect_data_files('ffsubsync')
hiddenimports += collect_submodules('ffsubsync')
hiddenimports += collect_submodules('rich')


a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=[('tools/adb.exe', 'tools'), ('tools/AdbWinApi.dll', 'tools'), ('tools/AdbWinUsbApi.dll', 'tools'), ('tools/ffmpeg.exe', 'tools'), ('tools/ffprobe.exe', 'tools')],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='HiTV_Exporter',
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
    icon=['assets/hitv_exporter.ico'],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='HiTV_Exporter',
)

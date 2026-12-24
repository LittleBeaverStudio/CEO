# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_dynamic_libs
from PyInstaller.utils.hooks import collect_submodules
from PyInstaller.utils.hooks import collect_all

datas = [('D:\\python\\首席执行官\\index.html', '.'), ('D:\\python\\首席执行官\\assets', 'assets'), ('D:\\python\\首席执行官\\app.ico', '.'), ('D:\\python\\首席执行官\\backend\\word_pdf_bridge.ps1', 'backend'), ('D:\\python\\首席执行官\\backend\\bank_flows\\extensions', 'backend/bank_flows/extensions')]
binaries = []
hiddenimports = ['onnxruntime', 'fitz', 'pypdf', 'backend', 'backend.api_server', 'openpyxl', 'xlrd', 'backend.etax.runner', 'backend.etax.tasks', 'backend.etax.helpers', 'backend.etax.session', 'backend.bank_sync_runner', 'backend.bank_sync', 'backend.bank_sync_import', 'backend.bank_job', 'backend.bank_sync_boc', 'backend.bank_sync_recording', 'backend.bank_flows', 'backend.bank_flows.browser', 'backend.bank_flows.boc', 'backend.bank_flows.bocd', 'backend.bank_flows.icbc', 'win32cred', 'pywintypes', 'pdfplumber', 'pdfminer', 'pdfminer.high_level', 'pdfminer.pdfparser', 'pdfminer.pdfdocument']
binaries += collect_dynamic_libs('onnxruntime')
hiddenimports += collect_submodules('backend')
hiddenimports += collect_submodules('pystray')
tmp_ret = collect_all('rapidocr_onnxruntime')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('pypdfium2')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('pypdfium2_raw')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('playwright')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('webview')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('pythonnet')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('clr_loader')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]


a = Analysis(
    ['D:\\python\\首席执行官\\desktop_launcher.py'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['onnxruntime.tools', 'onnxruntime.quantization', 'onnxruntime.transformers', 'matplotlib', 'scipy', 'pandas', 'IPython'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='首席执行官',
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
    version='D:\\python\\首席执行官\\build\\version_info.txt',
    icon=['D:\\python\\首席执行官\\app.ico'],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='首席执行官',
)

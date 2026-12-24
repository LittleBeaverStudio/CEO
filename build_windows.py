"""首席执行官 —— Windows 打包脚本（照小河狸系列既有形态）。

用法：
    python build_windows.py            # 生成 dist/首席执行官/单目录版
    python build_windows.py --onedir   # 同上（显式）
    python build_windows.py --installer# 追加调用 Inno Setup（installer.iss）生成安装包

打包内容：desktop_launcher.py（入口）+ backend/* + index.html + assets/ + app.ico
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
APP_NAME = "首席执行官"
APP_VERSION = "1.4.6"
ENTRY = "desktop_launcher.py"
BUILD_DIR = ROOT / "build"
VERSION_FILE = BUILD_DIR / "version_info.txt"


def write_version_file() -> None:
    """v1.2.5：给 exe 写入版本资源。

    没有版本资源时，任务栏/文件属性的产品名是空的，Windows 只能显示文件名；
    固定到任务栏后还容易抓到宿主的旧图标。这里显式写 CompanyName / ProductName。
    """
    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    major, minor, patch = (int(part) for part in APP_VERSION.split("."))
    VERSION_FILE.write_text(
        f"""VSVersionInfo(
  ffi=FixedFileInfo(
    filevers=({major}, {minor}, {patch}, 0),
    prodvers=({major}, {minor}, {patch}, 0),
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable(
        '080404B0',
        [
          StringStruct('CompanyName', '小河狸工作室'),
          StringStruct('FileDescription', '{APP_NAME}'),
          StringStruct('FileVersion', '{APP_VERSION}'),
          StringStruct('InternalName', '{APP_NAME}'),
          StringStruct('OriginalFilename', '{APP_NAME}.exe'),
          StringStruct('ProductName', '{APP_NAME}'),
          StringStruct('ProductVersion', '{APP_VERSION}')
        ]
      )
    ]),
    VarFileInfo([VarStruct('Translation', [2052, 1200])])
  ]
)""",
        encoding="utf-8",
    )


def pyinstaller_env() -> dict[str, str]:
    """剔除 PATH 里的 MiKTeX：PyInstaller 会顺着 PATH 把它的 api-ms-win-*.dll 和旧
    ucrtbase.dll 当成依赖收进包，安全软件会把这种文件当 DLL 劫持拦截，导致安装报
    “MoveFile 失败；错误代码 5，拒绝访问”。"""
    env = os.environ.copy()
    env["PATH"] = os.pathsep.join(
        part for part in env.get("PATH", "").split(os.pathsep) if "miktex" not in part.lower()
    )
    return env


def purge_stray_system_dlls(app_dist: Path) -> None:
    """兜底：删掉 _internal 下不应随包分发的系统 API Set 垫片与旧 UCRT。"""
    internal = app_dist / "_internal"
    if not internal.is_dir():
        return
    removed = 0
    for pattern in ("api-ms-win-*.dll", "ucrtbase.dll"):
        for stray in internal.rglob(pattern):
            try:
                stray.unlink()
                removed += 1
            except OSError:
                pass
    if removed:
        print(f"已清理 {removed} 个随包系统垫片 DLL（api-ms-win-*/ucrtbase）")


def build(onedir: bool = True) -> int:
    write_version_file()
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean",
        "--name", APP_NAME,
        "--icon", str(ROOT / "app.ico"),
        "--version-file", str(VERSION_FILE),
        "--add-data", f"{ROOT / 'index.html'};.",
        "--add-data", f"{ROOT / 'assets'};assets",
        "--add-data", f"{ROOT / 'app.ico'};.",
        "--add-data", f"{ROOT / 'backend' / 'word_pdf_bridge.ps1'};backend",
        # v1.4.6 网银同步：工行 CFCA 安全控件浏览器扩展随包携带（浏览器启动时 --load-extension）
        "--add-data", f"{ROOT / 'backend' / 'bank_flows' / 'extensions'};backend/bank_flows/extensions",
        "--collect-all", "rapidocr_onnxruntime",
        "--collect-binaries", "onnxruntime",
        "--hidden-import", "onnxruntime",
        # Only inference is used. The model authoring tools otherwise pull in
        # unrelated training/video/scientific stacks from the build machine.
        "--exclude-module", "onnxruntime.tools",
        "--exclude-module", "onnxruntime.quantization",
        "--exclude-module", "onnxruntime.transformers",
        "--collect-all", "pypdfium2",
        "--collect-all", "pypdfium2_raw",
        "--hidden-import", "fitz",
        "--hidden-import", "pypdf",
        "--hidden-import", "backend",
        "--hidden-import", "backend.api_server",
        "--collect-submodules", "backend",
        # v1.0.4：openpyxl / xlrd 在 bank_parsers 里是"函数内延迟导入"，PyInstaller
        # 静态分析看不到，打包版会缺包导致导入 xlsx/xls 报 ImportError，必须显式声明。
        "--hidden-import", "openpyxl",
        "--hidden-import", "xlrd",
        "--collect-submodules", "pystray",
        # v1.2.4 电子税务局同步：Playwright 的 driver 目录（node.exe + package）
        # 必须整体打进 _internal/playwright，否则采集子进程启动即报
        # "Executable doesn't exist"。未压缩约 +100MB，压缩后 +35~40MB。
        "--collect-all", "playwright",
        "--hidden-import", "backend.etax.runner",
        "--hidden-import", "backend.etax.tasks",
        "--hidden-import", "backend.etax.helpers",
        "--hidden-import", "backend.etax.session",
        # v1.4.6 网银同步（自资金助手 1.8.7 移植）：子进程入口与内置流程；win32cred 为函数内
        # 延迟导入，PyInstaller 静态分析看不到，需显式声明（Windows 凭据管理器存网银凭据）。
        "--hidden-import", "backend.bank_sync_runner",
        "--hidden-import", "backend.bank_sync",
        "--hidden-import", "backend.bank_sync_import",
        "--hidden-import", "backend.bank_job",
        "--hidden-import", "backend.bank_sync_boc",
        "--hidden-import", "backend.bank_sync_recording",
        "--hidden-import", "backend.bank_flows",
        "--hidden-import", "backend.bank_flows.browser",
        "--hidden-import", "backend.bank_flows.boc",
        "--hidden-import", "backend.bank_flows.bocd",
        "--hidden-import", "backend.bank_flows.icbc",
        "--hidden-import", "win32cred",
        "--hidden-import", "pywintypes",
        # v1.2.4 申报表解析：pdfplumber 在 tax_filing_importer 里是函数内延迟导入，
        # 静态分析看不到；它的依赖链（pdfminer.six / pypdfium2）也需显式带入。
        "--hidden-import", "pdfplumber",
        "--hidden-import", "pdfminer",
        "--hidden-import", "pdfminer.high_level",
        "--hidden-import", "pdfminer.pdfparser",
        "--hidden-import", "pdfminer.pdfdocument",
        # v1.0.6：原生窗口（WebView2）。pywebview 靠 pythonnet(clr) 调 WinForms，
        # 缺 DLL 会静默回退 Edge，所以这里必须收全。
        "--collect-all", "webview",
        "--collect-all", "pythonnet",
        "--collect-all", "clr_loader",
        # OCR 需要 numpy / onnxruntime，保留它们；排除与本产品无关的分析库。
        "--exclude-module", "matplotlib",
        "--exclude-module", "scipy",
        "--exclude-module", "pandas",
        "--exclude-module", "IPython",
        # v1.0.4：窗口化打包，双击不再弹控制台黑窗
        "--noconsole",
    ]
    if onedir:
        cmd.append("--onedir")
    else:
        cmd.append("--onefile")
    cmd.append(str(ROOT / ENTRY))
    print(" ".join(cmd))
    code = subprocess.call(cmd, cwd=str(ROOT), env=pyinstaller_env())
    if code == 0 and onedir:
        purge_stray_system_dlls(ROOT / "dist" / APP_NAME)
    return code


def build_installer() -> int:
    iscc_candidates = [Path(r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe"),
                       Path(r"C:\Program Files\Inno Setup 6\ISCC.exe")]
    iscc = next((p for p in iscc_candidates if p.is_file()), None)
    if iscc is None:
        print("未找到 Inno Setup 6（ISCC.exe），跳过安装包生成")
        return 1
    return subprocess.call([str(iscc), str(ROOT / "installer.iss")], cwd=str(ROOT))


if __name__ == "__main__":
    args = sys.argv[1:]
    code = build(onedir="--onefile" not in args)
    if code == 0 and "--installer" in args:
        code = build_installer()
    sys.exit(code)

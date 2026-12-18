"""隔离调用用户安装的 Microsoft Word；不安装 Office、不复用用户窗口。"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

WORD_TIMEOUT = 45
_last_failure = 0.0


class WordUnavailable(RuntimeError):
    pass


def word_installed():
    if sys.platform != 'win32':
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, 'Word.Application'):
            return True
    except OSError:
        return False


def _cleanup_worker_word(pid_file, started):
    """只终止本次 worker 明确登记、且本次才启动的 WINWORD。"""
    try:
        pid = int(pid_file.read_text().strip())
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        handle = kernel.OpenProcess(0x1001, False, pid)
        if not handle:
            return
        try:
            name = ctypes.create_unicode_buffer(32768); size = wintypes.DWORD(len(name))
            created, exited, system, user = (wintypes.FILETIME() for _ in range(4))
            if not kernel.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(size)):
                return
            if not kernel.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(system), ctypes.byref(user)):
                return
            timestamp = ((created.dwHighDateTime << 32) | created.dwLowDateTime) / 10000000 - 11644473600
            if Path(name.value).name.lower() == 'winword.exe' and timestamp >= started - 1:
                kernel.TerminateProcess(handle, 1)
        finally:
            kernel.CloseHandle(handle)
    except (OSError, ValueError, ImportError):
        pass


def convert_pdf(raw: bytes):
    global _last_failure
    if not word_installed():
        raise WordUnavailable('未检测到本机 Microsoft Word，已改用内置 PDF / OCR 识别。')
    if time.monotonic() - _last_failure < 60:
        raise WordUnavailable('本机 Word 暂不可用，已改用内置 PDF / OCR 识别；稍后可重试 Word 模式。')
    script = Path(__file__).with_name('word_pdf_bridge.ps1')
    if not script.is_file():
        raise WordUnavailable('Word 转换组件缺失，已改用内置 PDF / OCR 识别。')
    started = time.time()
    with tempfile.TemporaryDirectory(prefix='contract_word_') as tmp:
        folder = Path(tmp)
        source, target, pid = folder/'source.pdf', folder/'converted.docx', folder/'word.pid'
        source.write_bytes(raw)
        try:
            result = subprocess.run([
                'powershell.exe', '-NoProfile', '-NonInteractive', '-STA', '-ExecutionPolicy', 'Bypass',
                '-File', str(script), '-InputPath', str(source), '-OutputPath', str(target), '-PidPath', str(pid)
            ], capture_output=True, timeout=WORD_TIMEOUT, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            if result.returncode or not target.is_file():
                _last_failure = time.monotonic()
                raise WordUnavailable('本机 Word 无法完成转换，已改用内置 PDF / OCR 识别；可能存在 Office 弹窗或文件格式问题。')
            if target.stat().st_size > 80 * 1024 * 1024:
                raise WordUnavailable('Word 转换结果过大，已改用内置 PDF / OCR 识别。')
            return target.read_bytes()
        except subprocess.TimeoutExpired as exc:
            _last_failure = time.monotonic()
            raise WordUnavailable('本机 Word 转换超过 45 秒，已停止本次转换并改用内置 PDF / OCR 识别。') from exc
        except OSError as exc:
            _last_failure = time.monotonic()
            raise WordUnavailable('无法启动本机 Word 转换，已改用内置 PDF / OCR 识别。') from exc
        finally:
            _cleanup_worker_word(pid, started)

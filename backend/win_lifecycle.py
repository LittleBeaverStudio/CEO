"""隐藏顶层窗口：接收 Windows 的关闭 / 结束会话 / 更新 quiesce 通知。

打包成 MSIX 的桌面应用在商店更新、卸载、注销/关机时，系统会向进程的顶层窗口
发送 WM_QUERYENDSESSION / WM_ENDSESSION / WM_CLOSE，等待应用自行退出；超时
不退出会被强制结束，并在事件日志里记为 Application Hang（Hang Type: Quiesce），
在商店健康报告里就是一条 hang 事件。

本程序是托盘常驻的 windowed 程序：主线程阻塞在服务线程的 join 上，没有消息
循环；唯一有窗口的 pystray 托盘线程又把未登记的窗口消息一律返回 0（等于拒绝
结束会话，WM_CLOSE / WM_ENDSESSION 则直接忽略）。所以这里自建一个隐藏顶层
窗口 + 独立消息循环：收到关闭请求立即回调，由调用方在 1～2 秒内完成退出。

注意：on_close 回调在窗口过程里执行，必须非阻塞（只做登记或起线程）。
"""
from __future__ import annotations

import ctypes
import sys
import threading

WM_CLOSE = 0x0010
WM_QUERYENDSESSION = 0x0011
WM_QUIT = 0x0012
WM_ENDSESSION = 0x0016
_WS_POPUP = 0x80000000


def install_tray_close_handlers(icon, on_close) -> None:
    """给 pystray 的隐藏托盘窗口补上系统关闭类消息的处理。

    pystray（Windows 后端）的窗口过程只登记了 WM_DISPLAYCHANGE / WM_STOP /
    WM_NOTIFY / WM_TASKBARCREATED，其余消息全部 `return 0`：
      - WM_QUERYENDSESSION 返回 0 = 不同意结束会话（会挡住商店更新/关机）；
      - WM_CLOSE、WM_ENDSESSION 被忽略，窗口不销毁、进程不退出。
    这里把三个消息按数值直接登记进 icon._message_handlers，让托盘窗口同意
    结束会话并触发统一退出。on_close 必须非阻塞。
    """
    handlers = getattr(icon, "_message_handlers", None)
    if not isinstance(handlers, dict):
        return

    def _on_query_end_session(wparam, lparam):
        # 返回 TRUE(1)：允许结束会话；同时立即走退出流程。
        # 商店更新 quiesce 只发查询、不等 WM_ENDSESSION，所以在这里就开始退出。
        on_close()
        return 1

    def _on_end_session(wparam, lparam):
        if wparam:
            on_close()
        return 0

    def _on_close(wparam, lparam):
        on_close()
        return 0

    handlers[WM_QUERYENDSESSION] = _on_query_end_session
    handlers[WM_ENDSESSION] = _on_end_session
    handlers[WM_CLOSE] = _on_close


class LifecycleWindow(threading.Thread):
    """隐藏顶层窗口线程。收到系统关闭请求时调用 on_close(reason)。"""

    def __init__(self, on_close, name: str = "lifecycle-window") -> None:
        super().__init__(daemon=True, name=name)
        self._on_close = on_close
        self._ready = threading.Event()
        self._hwnd: int | None = None
        self._thread_id: int | None = None
        self._class_name = f"LittleBeaverLifecycle_{id(self)}"
        self._wndproc = None
        self._user32 = None

    @property
    def hwnd(self) -> int | None:
        return self._hwnd

    def wait_ready(self, timeout: float = 3.0) -> bool:
        return self._ready.wait(timeout)

    def stop(self) -> None:
        """结束消息循环（测试或正常收尾用）。"""
        if sys.platform != "win32" or not self._thread_id:
            return
        try:
            ctypes.windll.user32.PostThreadMessageW(int(self._thread_id), WM_QUIT, 0, 0)
        except Exception:
            pass

    def _notify(self, reason: str) -> None:
        try:
            self._on_close(reason)
        except Exception:
            pass

    def run(self) -> None:
        if sys.platform != "win32":
            self._ready.set()
            return
        try:
            from ctypes import wintypes

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            self._user32 = user32
            wndproc_type = ctypes.WINFUNCTYPE(
                ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
            )

            user32.DefWindowProcW.restype = ctypes.c_ssize_t
            user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            kernel32.GetModuleHandleW.restype = wintypes.HMODULE
            kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
            kernel32.GetCurrentThreadId.restype = wintypes.DWORD

            def _dispatch(hwnd, msg, wparam, lparam):
                if msg == WM_QUERYENDSESSION:
                    self._notify("query_end_session")
                    return 1
                if msg == WM_ENDSESSION:
                    if wparam:
                        self._notify("end_session")
                    return 0
                if msg == WM_CLOSE:
                    self._notify("close")
                    return 0
                return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

            self._wndproc = wndproc_type(_dispatch)

            class WNDCLASSEXW(ctypes.Structure):
                _fields_ = [
                    ("cbSize", wintypes.UINT),
                    ("style", wintypes.UINT),
                    ("lpfnWndProc", wndproc_type),
                    ("cbClsExtra", ctypes.c_int),
                    ("cbWndExtra", ctypes.c_int),
                    ("hInstance", wintypes.HINSTANCE),
                    ("hIcon", wintypes.HICON),
                    ("hCursor", wintypes.HANDLE),
                    ("hbrBackground", wintypes.HBRUSH),
                    ("lpszMenuName", wintypes.LPCWSTR),
                    ("lpszClassName", wintypes.LPCWSTR),
                    ("hIconSm", wintypes.HICON),
                ]

            user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
            user32.RegisterClassExW.restype = wintypes.ATOM
            user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
            user32.UnregisterClassW.restype = wintypes.BOOL
            user32.CreateWindowExW.restype = wintypes.HWND
            user32.CreateWindowExW.argtypes = [
                wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
            ]
            user32.DestroyWindow.argtypes = [wintypes.HWND]
            user32.GetMessageW.restype = ctypes.c_int
            user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
            user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
            user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
            user32.DispatchMessageW.restype = ctypes.c_ssize_t

            hinst = kernel32.GetModuleHandleW(None)
            wc = WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
            wc.lpfnWndProc = self._wndproc
            wc.hInstance = hinst
            wc.lpszClassName = self._class_name
            atom = user32.RegisterClassExW(ctypes.byref(wc))
            if not atom:
                return
            hwnd = user32.CreateWindowExW(
                0, self._class_name, "LittleBeaverLifecycle", _WS_POPUP,
                0, 0, 0, 0, None, None, hinst, None,
            )
            if not hwnd:
                user32.UnregisterClassW(self._class_name, hinst)
                return
            self._hwnd = int(hwnd)
            self._thread_id = int(kernel32.GetCurrentThreadId())
            self._ready.set()
            msg = wintypes.MSG()
            try:
                while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
            finally:
                try:
                    user32.DestroyWindow(hwnd)
                    user32.UnregisterClassW(self._class_name, hinst)
                except Exception:
                    pass
        except Exception:
            pass
        finally:
            self._ready.set()
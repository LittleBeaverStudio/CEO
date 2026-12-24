"""Windows 关闭/更新 quiesce 通知处理：隐藏生命周期窗口与 pystray 消息表补丁。"""
from __future__ import annotations

import ctypes
import sys
import threading
import time
import unittest
from ctypes import wintypes

from backend import win_lifecycle
from backend.win_lifecycle import LifecycleWindow, install_tray_close_handlers


class _DummyTrayIcon:
    def __init__(self) -> None:
        self._message_handlers: dict = {}


@unittest.skipUnless(sys.platform == "win32", "Windows only")
class LifecycleWindowTests(unittest.TestCase):
    def _make(self):
        reasons: list[str] = []
        called = threading.Event()

        def on_close(reason: str) -> None:
            reasons.append(reason)
            called.set()

        win = LifecycleWindow(on_close)
        win.start()
        self.addCleanup(win.stop)
        self.assertTrue(win.wait_ready(3.0), "生命周期窗口未就绪")
        self.assertIsNotNone(win.hwnd)
        return win, reasons, called

    def test_query_end_session_returns_allow_and_notifies(self):
        win, reasons, called = self._make()
        user32 = ctypes.windll.user32
        user32.SendMessageTimeoutW.restype = ctypes.c_ssize_t
        user32.SendMessageTimeoutW.argtypes = [
            wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
            wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_ssize_t),
        ]
        result = ctypes.c_ssize_t(0)
        # 必须同步返回 TRUE(1)，否则系统视为应用拒绝结束会话（更新/关机卡住）
        sent = user32.SendMessageTimeoutW(
            win.hwnd, win_lifecycle.WM_QUERYENDSESSION, 0, 0, 0x0002, 2000, ctypes.byref(result)
        )
        self.assertNotEqual(sent, 0)
        self.assertEqual(result.value, 1)
        self.assertTrue(called.wait(1.0))
        self.assertEqual(reasons, ["query_end_session"])

    def test_close_notifies(self):
        win, reasons, called = self._make()
        user32 = ctypes.windll.user32
        user32.PostMessageW(argtypes=[wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM])
        user32.PostMessageW(win.hwnd, win_lifecycle.WM_CLOSE, 0, 0)
        self.assertTrue(called.wait(1.0))
        self.assertEqual(reasons, ["close"])

    def test_end_session_requires_nonzero_wparam(self):
        win, reasons, called = self._make()
        user32 = ctypes.windll.user32
        user32.PostMessageW(argtypes=[wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM])
        user32.PostMessageW(win.hwnd, win_lifecycle.WM_ENDSESSION, 0, 0)
        time.sleep(0.2)
        self.assertEqual(reasons, [])
        user32.PostMessageW(win.hwnd, win_lifecycle.WM_ENDSESSION, 1, 0)
        self.assertTrue(called.wait(1.0))
        self.assertEqual(reasons, ["end_session"])


class TrayHandlerTests(unittest.TestCase):
    def test_query_end_session_allows_and_calls_close(self):
        calls: list[int] = []
        icon = _DummyTrayIcon()
        install_tray_close_handlers(icon, lambda: calls.append(1))
        handlers = icon._message_handlers
        self.assertEqual(handlers[win_lifecycle.WM_QUERYENDSESSION](0, 0), 1)
        self.assertEqual(handlers[win_lifecycle.WM_CLOSE](0, 0), 0)
        self.assertEqual(handlers[win_lifecycle.WM_ENDSESSION](0, 0), 0)
        self.assertEqual(handlers[win_lifecycle.WM_ENDSESSION](1, 0), 0)
        self.assertEqual(len(calls), 3)

    def test_missing_handlers_is_ignored(self):
        install_tray_close_handlers(object(), lambda: None)


if __name__ == "__main__":
    unittest.main()
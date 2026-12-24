"""v1.4.7 回归：补齐资金助手 1.8.8 的桌面进程生命周期修复（商店更新/关机挂起）。

桌面启动器接入 `backend.win_lifecycle`：隐藏顶层窗口接收 WM_QUERYENDSESSION /
WM_ENDSESSION / WM_CLOSE，托盘窗口补上关闭类消息处理，统一退出入口带 2 秒强退兜底；
同时把回单业务去重键对齐资金助手 1.8.7 的占位符/短回单号细节。
"""
from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.environ.setdefault("CEO_APP_HOME", tempfile.mkdtemp(prefix="ceo_v147_"))

from backend.bank_sync_import import receipt_business_key
from backend.config import APP_VERSION


class VersionTests(unittest.TestCase):
    def test_app_version(self):
        self.assertEqual(APP_VERSION, "1.4.7")

    def test_desktop_launcher_wires_system_close_notifications(self):
        src = (ROOT / "desktop_launcher.py").read_text(encoding="utf-8")
        for token in (
            "install_tray_close_handlers",
            "LifecycleWindow",
            "request_exit",
            "FORCE_EXIT_SECONDS",
        ):
            self.assertIn(token, src)


class ReceiptBusinessKeyTests(unittest.TestCase):
    def test_txn_ref_preferred(self):
        key = receipt_business_key({"txn_ref": "2026122400001", "receipt_no": "R1", "amount": 100})
        self.assertEqual(key, "ref:2026122400001|100.00")

    def test_short_ref_falls_back_to_receipt_no(self):
        # 解析截断的交易流水号（<6）不可信，改用回单号（回单号不限长度）
        key = receipt_business_key({"txn_ref": "ASO", "receipt_no": "12345", "amount": 88.5})
        self.assertEqual(key, "no:12345|88.50")
        key_short_no = receipt_business_key({"txn_ref": "", "receipt_no": "123", "amount": 1})
        self.assertEqual(key_short_no, "no:123|1.00")

    def test_placeholder_values_ignored(self):
        for placeholder in ("-", "/", "无", "—"):
            key = receipt_business_key({"txn_ref": placeholder, "receipt_no": placeholder, "amount": 10})
            self.assertEqual(key, "", placeholder)

    def test_missing_amount_or_identifier(self):
        self.assertEqual(receipt_business_key({"txn_ref": "1234567"}), "")
        self.assertEqual(receipt_business_key({"amount": 10}), "")
        self.assertEqual(receipt_business_key({}), "")


class LauncherTrayWiringTests(unittest.TestCase):
    def test_tray_icon_handles_system_query_end_session(self):
        import desktop_launcher
        from backend import win_lifecycle

        class _FakeIcon:
            def __init__(self, *args, **kwargs):
                self._message_handlers = {}

            def run(self):
                return None

        fake_pystray = types.ModuleType("pystray")
        fake_pystray.Icon = _FakeIcon
        fake_pystray.Menu = lambda *a, **k: None
        fake_pystray.MenuItem = lambda *a, **k: None

        old_module = sys.modules.get("pystray")
        old_image = desktop_launcher.get_tray_icon_image
        sys.modules["pystray"] = fake_pystray
        desktop_launcher.get_tray_icon_image = lambda: object()
        calls: list[int] = []
        try:
            icon = desktop_launcher.start_tray_icon(lambda: None, lambda: calls.append(1))
            self.assertIsNotNone(icon)
            handlers = icon._message_handlers
            # 返回 TRUE(1) 允许结束会话，并立即走统一退出入口
            self.assertEqual(handlers[win_lifecycle.WM_QUERYENDSESSION](0, 0), 1)
            self.assertEqual(calls, [1])
            self.assertEqual(handlers[win_lifecycle.WM_CLOSE](0, 0), 0)
        finally:
            desktop_launcher.get_tray_icon_image = old_image
            if old_module is None:
                sys.modules.pop("pystray", None)
            else:
                sys.modules["pystray"] = old_module


if __name__ == "__main__":
    unittest.main()
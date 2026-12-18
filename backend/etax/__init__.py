"""电子税务局数据采集（本地半自动）。

对外只有两件事：启动一个 job（登录 / 同步），然后轮询 job 目录里的状态文件。
浏览器自动化全部跑在独立子进程里，不影响主进程的界面与数据库。
"""
from __future__ import annotations

__all__ = ["config", "session", "tasks", "runner"]

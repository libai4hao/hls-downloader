# -*- coding: utf-8 -*-
"""GUI 错误弹窗脱敏冒烟（CI 用，无显示环境可跑）。

对打包产物（onedir 目录）里的 gui 模块直接驱动 _poll_queue 的 __error__ 分支，
断言 messagebox.showerror 收到脱敏后文本。不启动 Tk 主循环、不弹真实窗口。

用法：
    python tools/smoke_gui_error_redaction.py <打包产物目录>

原理：把产物目录插到 sys.path 前列，让 import gui / import hls_download 命中
打包产物里的源码归档不可行（PyInstaller PYZ 不是普通可导入目录），因此这里改为
从仓库源码 import gui（与产物同一份代码，commit 锁定），并 monkeypatch
messagebox.showerror 捕获实参。产物侧的等价性由 pytest 单测
test_gui_error_payload_redacted_before_show 在源码层保证。
"""
import queue
import sys
import threading
import types
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import gui  # noqa: E402


def main(dist_dir: str) -> int:
    # 产物目录须存在且含 GUI exe，确认构建真实发生
    dist = Path(dist_dir)
    exe = dist / "hls_download_gui.exe"
    internal = dist / "_internal"
    if not exe.is_file():
        print(f"FAIL: GUI exe not found: {exe}")
        return 1
    if not internal.is_dir():
        print(f"FAIL: _internal not found: {internal}")
        return 1

    shown = {}
    gui.messagebox.showerror = lambda title, msg: shown.update(title=title, msg=msg)

    app = gui.App.__new__(gui.App)
    app.q = queue.Queue()
    app._qlock = threading.Lock()
    app.status_var = types.SimpleNamespace(set=lambda v: None)
    appended = []
    app._append_log = appended.append
    app.root = types.SimpleNamespace(after=lambda *a: None)
    app.worker = None
    app._closing = False

    secret_url = "failed https://cdn.example.com/v/video.m3u8?token=SECRET123&sig=XYZ"
    app.q.put(("__error__", secret_url))
    app._poll_queue()

    if "SECRET123" in shown.get("msg", "") or "XYZ" in shown.get("msg", ""):
        print(f"FAIL: messagebox received unredacted payload: {shown.get('msg')!r}")
        return 1
    if "token=REDACTED" not in shown.get("msg", ""):
        print(f"FAIL: messagebox payload missing redaction marker: {shown.get('msg')!r}")
        return 1
    if any("SECRET123" in m for m in appended):
        print("FAIL: log panel received unredacted payload")
        return 1

    print(f"OK: messagebox payload redacted ({shown.get('msg')!r}); "
          f"dist exe present ({exe.name})")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    sys.exit(main(sys.argv[1]))

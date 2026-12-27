# -*- coding: utf-8 -*-
"""GUI 错误弹窗脱敏冒烟（CI 用，无显示环境可跑）。

对打包产物（onedir 目录，含 hls_download_gui.exe）里的**真实 GUI 程序**执行内置自检：
    hls_download_gui.exe --self-test-error-redaction <结果文件>
自检在 exe 内部把一条带 token 的错误推进过 _poll_queue 的 __error__ 分支，断言
messagebox.showerror 与日志面板收到的都是脱敏文本（不创建 Tk 窗口、不弹真实对话框）。
结果写入临时文件（windowed 程序没有 stdout），退出码 0=通过。

用法：
    python tools/smoke_gui_error_redaction.py <打包产物目录>
"""
import subprocess
import sys
import tempfile
from pathlib import Path


def main(dist_dir: str) -> int:
    dist = Path(dist_dir)
    exe = dist / "hls_download_gui.exe"
    internal = dist / "_internal"
    if not exe.is_file():
        print(f"FAIL: GUI exe not found: {exe}")
        return 1
    if not internal.is_dir():
        print(f"FAIL: _internal not found: {internal}")
        return 1

    with tempfile.TemporaryDirectory(prefix="hls_gui_selftest_") as td:
        result = Path(td) / "result.txt"
        try:
            proc = subprocess.run([str(exe), "--self-test-error-redaction", str(result)],
                                  timeout=120, capture_output=True)
        except subprocess.TimeoutExpired:
            print("FAIL: GUI exe self-test timed out after 120s")
            return 1
        detail = ""
        if result.is_file():
            detail = result.read_text(encoding="utf-8", errors="replace").strip()
        if proc.returncode != 0:
            print(f"FAIL: GUI exe self-test exited {proc.returncode}: {detail or '(no result file)'}")
            return 1
        if detail.startswith("OK"):
            print(f"{detail}; dist exe ran ({exe.name})")
            return 0
        print(f"FAIL: unexpected self-test result: {detail or '(empty)'}")
        return 1


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    sys.exit(main(sys.argv[1]))
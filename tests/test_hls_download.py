# -*- coding: utf-8 -*-
"""hls_download 核心行为回归测试（TDD：先失败，再实现）。"""
import argparse
import builtins
import io
import json
import os
import queue
import sys
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import hls_download as h


def _cookie_file(tmp_path, cookies):
    p = tmp_path / "cookies.json"
    p.write_text(json.dumps({"cookies": cookies}), encoding="utf-8")
    return str(p)


def _read_tmp_cookie(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    finally:
        os.remove(path)


def _load_gui():
    pytest.importorskip("tkinter")
    import gui
    return gui


# --- _as_bool：配置里的字符串布尔值 ---

def test_as_bool_treats_string_false_as_false():
    assert h._as_bool("false") is False


def test_as_bool_treats_string_true_as_true():
    assert h._as_bool("true") is True


def test_as_bool_uses_default_when_value_is_none():
    assert h._as_bool(None, default=False) is False
    assert h._as_bool(None) is True


# --- _convert_json_cookies：坏 expirationDate / 换行值 ---

def test_convert_json_cookies_non_numeric_expiry_does_not_crash(tmp_path):
    src = _cookie_file(tmp_path, [{
        "domain": "example.com", "name": "a", "value": "b",
        "expirationDate": "never",
    }])
    tmp = h._convert_json_cookies(src)
    assert tmp is not None
    fields = _read_tmp_cookie(tmp).splitlines()[-1].split("\t")
    assert fields[4] == "0"


def test_convert_json_cookies_sanitizes_newline_in_value(tmp_path):
    src = _cookie_file(tmp_path, [{
        "domain": "example.com", "name": "a", "value": "x\ny\tz",
    }])
    tmp = h._convert_json_cookies(src)
    assert tmp is not None
    content = _read_tmp_cookie(tmp)
    lines = [ln for ln in content.splitlines() if ln and not ln.startswith("#")]
    assert len(lines) == 1
    assert "\n" not in lines[0] and "\t" not in lines[0].split("\t", 6)[-1]


def test_convert_json_cookies_rejects_invalid_domain_and_sanitizes_path(tmp_path):
    src = _cookie_file(tmp_path, [
        {"domain": "example.com\tINJECT", "name": "bad", "value": "x"},
        {"domain": "example.com", "path": "/safe\nINJECT", "name": "ok", "value": "y"},
    ])
    tmp = h._convert_json_cookies(src)
    lines = _read_tmp_cookie(tmp).splitlines()
    assert len(lines) == 3
    assert lines[2].split("\t")[2] == "/"


def test_convert_json_cookies_removes_temp_file_on_write_failure(tmp_path, monkeypatch):
    src = _cookie_file(tmp_path, [{
        "domain": "example.com", "name": "a", "value": "b",
    }])
    created = []
    real_mkstemp = h.tempfile.mkstemp

    def track_mkstemp(*args, **kwargs):
        fd, path = real_mkstemp(*args, **kwargs)
        created.append(path)
        return fd, path

    def fail_fdopen(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(h.tempfile, "mkstemp", track_mkstemp)
    monkeypatch.setattr(h.os, "fdopen", fail_fdopen)
    with pytest.raises(OSError, match="disk full"):
        h._convert_json_cookies(src)
    assert len(created) == 1
    assert not os.path.exists(created[0])


def test_setup_ytdlp_missing_raises_runtime_error(tmp_path, monkeypatch):
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "yt_dlp":
            raise ImportError
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    monkeypatch.setattr(h, "FROZEN", True)
    monkeypatch.setattr(h, "RESOURCE_DIR", str(tmp_path))
    monkeypatch.setattr(h, "DATA_DIR", str(tmp_path))
    with pytest.raises(RuntimeError, match="找不到 yt_dlp"):
        h._setup_ytdlp()


# --- _format_history_line：签名 URL 脱敏 / 错误截断 ---

def test_format_history_line_redacts_signed_query():
    line = h._format_history_line({
        "status": "failed", "title": "t", "id": "i",
        "url": "https://example.com/hls/secret?token=ABC123&expires=9",
        "error": "HTTP 403 https://example.com/hls/secret?token=ABC123",
    })
    assert "token=ABC123" not in line
    assert "expires=9" not in line
    assert "<redacted>" in line


def test_format_history_line_truncates_long_error():
    line = h._format_history_line({
        "status": "failed", "error": "E" * 500,
    })
    assert len(line) <= 260


def test_format_history_line_marks_cancelled():
    line = h._format_history_line({"status": "cancelled", "error": "下载已停止"})
    assert "[取消]" in line
    assert "[失败]" not in line


def test_write_failed_list_redacts_signed_query(tmp_path):
    path = tmp_path / "failed_downloads.txt"
    assert h._write_failed_list(str(path), [
        ("https://example.com/video?token=SECRET", "clip"),
    ])
    content = path.read_text(encoding="utf-8")
    assert "SECRET" not in content
    assert "?<redacted> clip" in content


# --- _retry_pending：停止时丢弃未尝试条目 ---

def test_retry_pending_drops_unattempted_on_stop():
    stop = types.SimpleNamespace(is_set=lambda: True)
    calls = []

    def dl(url, name):
        calls.append(url)
        return "err"

    ok, pending = h._retry_pending(dl, [("u1", None), ("u2", None)], 3, stop)
    assert calls == []
    assert pending == []


def test_run_batch_pre_stop_skips_download(monkeypatch):
    stop = threading.Event()
    stop.set()
    monkeypatch.setattr(
        h, "_download_one",
        lambda *args, **kwargs: pytest.fail("download must not start"),
    )
    assert h._run_batch(
        [("http://example.com", None)], {}, "out", False, "history",
        False, 3, stop_evt=stop,
    ) == (0, 0, None)


def test_run_batch_logs_redacted_urls(monkeypatch):
    monkeypatch.setattr(h, "_download_one", lambda *a, **k: "boom")
    logs = []
    h._run_batch(
        [("https://example.com/v?token=SECRET", None)], {}, "out", False,
        "history", False, 0, log=logs.append,
    )
    joined = "\n".join(logs)
    assert "SECRET" not in joined
    assert "token=REDACTED" in joined


def test_run_batch_keeps_successes_when_cancelled_during_retry(monkeypatch):
    stop = threading.Event()
    attempts = []

    def fake_download(url, *args, **kwargs):
        attempts.append(url)
        if len(attempts) <= 2:
            return {}, "err"
        if len(attempts) == 3:
            return {}, None
        stop.set()
        raise h.DownloadCancelled("下载已停止")

    monkeypatch.setattr(h, "_download_one", fake_download)
    assert h._run_batch(
        [("u1", None), ("u2", None)], {}, "out", False, "history",
        False, 1, stop_evt=stop,
    ) == (1, 0, None)


# --- _move_to_final：覆盖与改名 ---

def test_move_to_final_overwrites_when_requested(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    src = staging / "a.mp4"
    src.write_bytes(b"new")
    (tmp_path / "a.mp4").write_bytes(b"old")
    result = h._move_to_final(str(src), str(tmp_path), True)
    assert os.path.basename(result) == "a.mp4"
    assert open(result, "rb").read() == b"new"


def test_move_to_final_adds_suffix_on_collision(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    src = staging / "a.mp4"
    src.write_bytes(b"new")
    (tmp_path / "a.mp4").write_bytes(b"old")
    result = h._move_to_final(str(src), str(tmp_path), False)
    assert os.path.basename(result) == "a (1).mp4"


def test_move_no_replace_is_exclusive(tmp_path):
    first = tmp_path / "first.mp4"
    second = tmp_path / "second.mp4"
    target = tmp_path / "a.mp4"
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    assert h._move_no_replace(str(first), str(target)) is True
    assert h._move_no_replace(str(second), str(target)) is False
    assert target.read_bytes() == b"first"
    assert second.exists()


def test_move_no_replace_publishes_complete_file_atomically(tmp_path, monkeypatch):
    source = tmp_path / "source.mp4"
    target = tmp_path / "a.mp4"
    source.write_bytes(b"complete")
    observed = []
    publish_name = "rename" if os.name == "nt" else "link"
    real_publish = getattr(os, publish_name)

    def publish_and_observe(src, dst):
        real_publish(src, dst)
        with open(dst, "rb") as f:
            observed.append(f.read())

    monkeypatch.setattr(h.os, publish_name, publish_and_observe)
    assert h._move_no_replace(str(source), str(target)) is True
    assert observed == [b"complete"]
    assert target.read_bytes() == b"complete"
    assert not source.exists()


@pytest.mark.skipif(os.name == "nt", reason="Windows 使用 rename 直接移动")
def test_move_no_replace_keeps_complete_target_when_unlink_fails(tmp_path, monkeypatch):
    source = tmp_path / "source.mp4"
    target = tmp_path / "a.mp4"
    source.write_bytes(b"complete")

    def fail_unlink(path):
        raise PermissionError("source is busy")

    monkeypatch.setattr(h.os, "unlink", fail_unlink)
    assert h._move_no_replace(str(source), str(target)) is True
    assert target.read_bytes() == b"complete"
    assert source.read_bytes() == b"complete"


def test_move_to_final_concurrent_collision_keeps_both(tmp_path):
    sources = []
    for value in (b"first", b"second"):
        staging = tmp_path / f"source-{len(sources)}"
        staging.mkdir()
        path = staging / "a.mp4"
        path.write_bytes(value)
        sources.append(path)
    barrier = threading.Barrier(2)

    def move(source):
        barrier.wait()
        return h._move_to_final(str(source), str(tmp_path), False)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(move, sources))
    assert {os.path.basename(path) for path in results} == {"a.mp4", "a (1).mp4"}
    assert {Path(path).read_bytes() for path in results} == {b"first", b"second"}


# --- main：批量失败必须以非零码退出 ---

def test_main_batch_failure_exits_nonzero(tmp_path, monkeypatch):
    out_dir = tmp_path / "out"
    args = argparse.Namespace(
        url=None, out_dir=str(out_dir), cookies=None, browser=None,
        user_agent=None, referer=None, proxy=None, output=None,
        overwrite=False, batch="fake.txt", retries=0, no_history=True,
        history_file=None,
    )
    monkeypatch.setattr(h, "_parse_args", lambda: args)
    monkeypatch.setattr(h, "_load_config", lambda: {})
    monkeypatch.setattr(h, "_setup_ytdlp", lambda: None)
    monkeypatch.setattr(h, "_find_ffmpeg_dir", lambda: "/fake/ffmpeg/bin")
    monkeypatch.setattr(h, "_read_batch_file", lambda p: [("http://x", None)])
    monkeypatch.setattr(h, "_run_batch", lambda *a, **k: (0, 1, None))
    with pytest.raises(SystemExit) as exc:
        h.main()
    assert exc.value.code == 1


def test_main_removes_temp_cookie_when_initialization_fails(tmp_path, monkeypatch):
    temp_cookie = tmp_path / "cookies.tmp"
    temp_cookie.write_text("secret", encoding="utf-8")
    args = argparse.Namespace(
        url="http://example.com", out_dir=None, cookies="cookies.json", browser=None,
        user_agent=None, referer=None, proxy=None, output=None,
        overwrite=False, batch=None, retries=0, no_history=True,
        history_file=None,
    )

    def bad_path(*args, **kwargs):
        raise RuntimeError("bad path")

    monkeypatch.setattr(h, "_parse_args", lambda: args)
    monkeypatch.setattr(h, "_load_config", lambda: {})
    monkeypatch.setattr(h, "_setup_ytdlp", lambda: None)
    monkeypatch.setattr(h, "_find_ffmpeg_dir", lambda: "/fake/ffmpeg/bin")
    monkeypatch.setattr(h, "_is_json_cookie_file", lambda path: True)
    monkeypatch.setattr(h, "_convert_json_cookies", lambda path: str(temp_cookie))
    monkeypatch.setattr(h, "_resolve_path", bad_path)
    with pytest.raises(RuntimeError, match="bad path"):
        h.main()
    assert not temp_cookie.exists()


# --- _download_one：输出名不得逃出 staging ---

def test_download_one_basename_keeps_file_in_staging(tmp_path, monkeypatch):
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    captured = {}

    class FakeYDL:
        def __init__(self, opts):
            captured["outtmpl"] = opts["outtmpl"]

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download):
            path = captured["outtmpl"]
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(b"x")
            return {"requested_downloads": [{"filepath": path}]}

    fake = types.ModuleType("yt_dlp")
    fake.YoutubeDL = FakeYDL
    monkeypatch.setitem(sys.modules, "yt_dlp", fake)

    absolute_escape = str(tmp_path / "escape.mp4")
    entry, err = h._download_one(
        "http://example.com", {}, str(out_dir), False,
        str(tmp_path / "history.log"), False, absolute_escape,
    )
    assert err is None
    assert os.path.basename(captured["outtmpl"]) == "escape.mp4"
    staging_dir = os.path.dirname(captured["outtmpl"])
    assert os.path.basename(staging_dir).startswith(".hls_staging_")
    assert os.path.dirname(staging_dir) == str(out_dir)


def test_download_one_fallback_scan_skips_part_files(tmp_path, monkeypatch):
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    captured = {}

    class FakeYDL:
        def __init__(self, opts):
            captured["outtmpl"] = opts["outtmpl"]

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download):
            # 成功返回但不报 requested_downloads，且 staging 留有残片
            staging = os.path.dirname(captured["outtmpl"])
            with open(os.path.join(staging, "leftover.part"), "wb") as f:
                f.write(b"partial")
            with open(os.path.join(staging, "clip.ytdl"), "wb") as f:
                f.write(b"state")
            return {}

    fake = types.ModuleType("yt_dlp")
    fake.YoutubeDL = FakeYDL
    monkeypatch.setitem(sys.modules, "yt_dlp", fake)
    entry, err = h._download_one(
        "http://example.com", {}, str(out_dir), False,
        str(tmp_path / "history.log"), False, "clip.mp4",
    )
    assert err is None
    assert [p.name for p in out_dir.iterdir()] == []  # 残片不得移入输出目录


def test_download_one_cancels_from_progress_hook(tmp_path, monkeypatch):
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    stop = threading.Event()

    class FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download):
            stop.set()
            self.opts["progress_hooks"][0]({"status": "downloading"})
            raise AssertionError("download should have been cancelled")

    fake = types.ModuleType("yt_dlp")
    fake.YoutubeDL = FakeYDL
    monkeypatch.setitem(sys.modules, "yt_dlp", fake)
    with pytest.raises(h.DownloadCancelled):
        h._download_one(
            "http://example.com", {}, str(out_dir), False,
            str(tmp_path / "history.log"), False, None, stop_evt=stop,
        )
    assert list(out_dir.iterdir()) == []


def test_download_one_stops_after_extract_before_promotion(tmp_path, monkeypatch):
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    stop = threading.Event()

    class FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download):
            path = self.opts["outtmpl"]
            with open(path, "wb") as f:
                f.write(b"complete")
            stop.set()
            return {"requested_downloads": [{"filepath": path}]}

    fake = types.ModuleType("yt_dlp")
    fake.YoutubeDL = FakeYDL
    monkeypatch.setitem(sys.modules, "yt_dlp", fake)
    with pytest.raises(h.DownloadCancelled):
        h._download_one(
            "http://example.com", {}, str(out_dir), False,
            str(tmp_path / "history.log"), False, "clip.mp4", stop_evt=stop,
        )
    assert list(out_dir.iterdir()) == []


@pytest.mark.parametrize("report_downloads", [True, False])
def test_download_one_stops_between_file_promotions(tmp_path, monkeypatch, report_downloads):
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    stop = threading.Event()
    downloaded = []

    class FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download):
            staging = os.path.dirname(self.opts["outtmpl"])
            for name in ("first.mp4", "second.mp4"):
                path = os.path.join(staging, name)
                with open(path, "wb") as f:
                    f.write(name.encode("ascii"))
                downloaded.append({"filepath": path})
            return {"requested_downloads": downloaded} if report_downloads else {}

    fake = types.ModuleType("yt_dlp")
    fake.YoutubeDL = FakeYDL
    monkeypatch.setitem(sys.modules, "yt_dlp", fake)
    real_move = h._move_to_final
    promoted = []

    def move_then_stop(src, destination, overwrite):
        result = real_move(src, destination, overwrite)
        promoted.append(result)
        stop.set()
        return result

    monkeypatch.setattr(h, "_move_to_final", move_then_stop)
    with pytest.raises(h.DownloadCancelled):
        h._download_one(
            "http://example.com", {}, str(out_dir), False,
            str(tmp_path / "history.log"), False, "clip.mp4", stop_evt=stop,
        )
    assert [os.path.basename(path) for path in promoted] == ["first.mp4"]
    assert [path.name for path in out_dir.iterdir()] == ["first.mp4"]


def test_run_single_stops_before_first_attempt(monkeypatch):
    stop = threading.Event()
    stop.set()
    monkeypatch.setattr(
        h, "_download_one",
        lambda *args, **kwargs: pytest.fail("download must not start"),
    )
    with pytest.raises(h.DownloadCancelled):
        h._run_single(
            "http://example.com", None, {}, "out", False, "history",
            False, 3, stop_evt=stop,
        )


def test_run_single_retry_log_redacts_url(monkeypatch):
    attempts = []
    logs = []

    def fake_download(url, *args, **kwargs):
        attempts.append(url)
        return "err"

    monkeypatch.setattr(h, "_download_one", fake_download)
    h._run_single(
        "https://example.com/v?token=SECRET", None, {}, "out", False,
        "history", False, 1, log=logs.append,
    )
    joined = "\n".join(logs)
    assert "SECRET" not in joined
    assert "token=REDACTED" in joined
    assert len(attempts) == 2  # 首次 + 1 次重试


# --- GUI：进度条分片计数单调不回跳 ---

def test_gui_progress_counts_seen_fragments_monotonically():
    gui = _load_gui()
    app = gui.App.__new__(gui.App)
    values = []

    class FakeProgress:
        value = 0

        def __setitem__(self, key, val):
            self.value = val
            values.append(val)

        def __getitem__(self, key):
            return self.value

    app.progress = FakeProgress()
    app._progress_title = None
    app._seen_fragments = set()
    app.status_var = types.SimpleNamespace(set=lambda v: None)

    # 16 并发乱序完成：3 → 1 → 7 → 3 → 12（4 个不同分片）
    for idx in (3, 1, 7, 3, 12):
        app._set_progress({"fragment_index": idx, "fragment_count": 20,
                           "status": "downloading"})
    assert values == sorted(values), f"进度回跳: {values}"
    assert values[-1] == pytest.approx(4 / 20 * 100)  # 去重后 4 个分片


def test_gui_progress_reset_clears_fragment_set():
    gui = _load_gui()
    app = gui.App.__new__(gui.App)

    class FakeProgress:
        def __setitem__(self, key, val):
            pass

    app.progress = FakeProgress()
    app._progress_title = "old"
    app._seen_fragments = {1, 2, 3}
    app.status_var = types.SimpleNamespace(set=lambda v: None)
    app._set_progress({"_reset": True})
    assert app._seen_fragments == set()
    assert app._progress_title is None


def test_gui_progress_live_stream_unaffected():
    gui = _load_gui()
    app = gui.App.__new__(gui.App)
    app.progress = types.SimpleNamespace()
    app._progress_title = "live"
    app._seen_fragments = set()
    shown = []
    app.status_var = types.SimpleNamespace(set=shown.append)
    app._set_progress({"downloaded_bytes": 5 * 1048576, "status": "downloading"})
    assert any("5.0 MB" in s for s in shown)


# --- GUI：配置目录、取消状态和关闭超时 ---

def test_gui_uses_configured_out_dir(tmp_path, monkeypatch):
    gui = _load_gui()
    monkeypatch.setattr(gui.h, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(gui.h, "_load_config", lambda: {"out_dir": "configured"})
    assert gui._configured_out_dir() == str(tmp_path / "configured")


def test_gui_reports_cancelled_download(tmp_path, monkeypatch):
    gui = _load_gui()
    app = gui.App.__new__(gui.App)
    app.q = queue.Queue()
    app._qlock = threading.Lock()
    app.stop_evt = threading.Event()
    app._tmp_cookie = None
    monkeypatch.setattr(gui, "_build_logger", lambda put: None)
    monkeypatch.setattr(gui.h, "_setup_ytdlp", lambda: None)
    monkeypatch.setattr(gui.h, "_find_ffmpeg_dir", lambda: "/fake/ffmpeg/bin")
    monkeypatch.setattr(gui.h, "_load_config", lambda: {})

    def cancel(*args, **kwargs):
        raise gui.h.DownloadCancelled("stopped")

    monkeypatch.setattr(gui.h, "_run_single", cancel)
    app._download(["http://example.com"], str(tmp_path), None, None, None, False)
    items = []
    while not app.q.empty():
        items.append(app.q.get_nowait())
    statuses = [it[1] for it in items if isinstance(it, tuple) and it[0] == "__status__"]
    assert statuses[-1] == "已停止"


def test_gui_removes_temp_cookie_when_initialization_fails(tmp_path, monkeypatch):
    gui = _load_gui()
    app = gui.App.__new__(gui.App)
    app.q = queue.Queue()
    app._qlock = threading.Lock()
    app.stop_evt = threading.Event()
    app._tmp_cookie = None
    temp_cookie = tmp_path / "cookies.tmp"
    temp_cookie.write_text("secret", encoding="utf-8")
    monkeypatch.setattr(gui, "_build_logger", lambda put: None)
    monkeypatch.setattr(gui.h, "_setup_ytdlp", lambda: None)
    monkeypatch.setattr(gui.h, "_find_ffmpeg_dir", lambda: "/fake/ffmpeg/bin")
    monkeypatch.setattr(gui.h, "_is_json_cookie_file", lambda path: True)
    monkeypatch.setattr(gui.h, "_convert_json_cookies", lambda path: str(temp_cookie))
    monkeypatch.setattr(gui.h, "_load_config", lambda: {})

    def bad_path(*args, **kwargs):
        raise RuntimeError("bad path")

    monkeypatch.setattr(gui.h, "_resolve_path", bad_path)
    app._download(["http://example.com"], str(tmp_path), None, "cookies.json", None, False)
    assert not temp_cookie.exists()


# --- GUI：错误弹窗与日志同等脱敏 / 队列淘汰不丢关键事件 ---

def test_gui_error_payload_redacted_before_show(monkeypatch):
    gui = _load_gui()
    app = gui.App.__new__(gui.App)
    shown = {}
    monkeypatch.setattr(gui.messagebox, "showerror", lambda title, msg: shown.update(msg=msg))
    app.status_var = types.SimpleNamespace(set=lambda v: None)
    appended = []
    monkeypatch.setattr(app, "_append_log", appended.append)
    app.q = queue.Queue()
    app._qlock = threading.Lock()
    app.q.put(("__error__", "failed https://x.com/v?token=SECRET"))
    root = types.SimpleNamespace(after=lambda *a: None)
    app.root = root
    app.worker = None
    app._closing = False
    app._poll_queue()
    assert shown["msg"] == "failed https://x.com/v?token=REDACTED"
    assert any("SECRET" not in m for m in appended)


def test_gui_queue_put_never_evicts_critical_for_log():
    gui = _load_gui()
    app = gui.App.__new__(gui.App)
    app.q = queue.Queue(maxsize=1)
    app._qlock = threading.Lock()
    app._queue_put(("__error__", "critical-first"))
    app._queue_put("plain log message")  # 队列满且只有关键事件：普通消息应被放弃
    assert app.q.qsize() == 1
    assert app.q.get_nowait() == ("__error__", "critical-first")


def test_gui_queue_put_critical_evicts_oldest_plain_log():
    gui = _load_gui()
    app = gui.App.__new__(gui.App)
    app.q = queue.Queue(maxsize=2)
    app._qlock = threading.Lock()
    app._queue_put("old log")
    app._queue_put("new log")
    app._queue_put(("__status__", "status"), critical=True)
    items = [app.q.get_nowait() for _ in range(2)]
    assert items == ["new log", ("__status__", "status")]  # 最旧普通日志被挤掉


def test_gui_queue_put_progress_evicted_before_status():
    gui = _load_gui()
    app = gui.App.__new__(gui.App)
    app.q = queue.Queue(maxsize=2)
    app._qlock = threading.Lock()
    app._queue_put(("__progress__", {}))
    app._queue_put(("__error__", "err"))
    app._queue_put(("__status__", "status"), critical=True)
    items = [app.q.get_nowait() for _ in range(2)]
    assert ("__error__", "err") in items and ("__status__", "status") in items


def test_gui_queue_put_preserves_order_of_survivors():
    gui = _load_gui()
    app = gui.App.__new__(gui.App)
    app.q = queue.Queue(maxsize=3)
    app._qlock = threading.Lock()
    app._queue_put("a")
    app._queue_put(("__status__", "s"))
    app._queue_put("b")
    app._queue_put(("__error__", "e"), critical=True)  # 满了：挤掉最旧普通日志 "a"
    items = [app.q.get_nowait() for _ in range(3)]
    assert items == [("__status__", "s"), "b", ("__error__", "e")]


def test_gui_close_waits_for_worker_without_deleting_live_cookie(monkeypatch):
    gui = _load_gui()
    app = gui.App.__new__(gui.App)
    app.q = queue.Queue()
    app._closing = True
    app._tmp_cookie = None
    app.worker = types.SimpleNamespace(is_alive=lambda: True)
    scheduled = []

    class FakeRoot:
        destroyed = False

        def destroy(self):
            self.destroyed = True

        def after(self, *args):
            scheduled.append(args)

    app.root = FakeRoot()
    app._poll_queue()
    assert app.root.destroyed is False
    assert scheduled


# --- _find_ffmpeg_dir：PATH 回退（Slim 版不带 ffmpeg 打包） ---

def test_find_ffmpeg_dir_falls_back_to_path(tmp_path, monkeypatch):
    monkeypatch.delenv("FFMPEG_LOCATION", raising=False)
    monkeypatch.setattr(h, "RESOURCE_DIR", str(tmp_path))
    monkeypatch.setattr(h, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(h, "ROOT", str(tmp_path))
    monkeypatch.setattr(h.shutil, "which", lambda name: str(tmp_path / "ffmpeg.exe"))
    assert h._find_ffmpeg_dir() == str(tmp_path)


def test_find_ffmpeg_dir_requires_both_ffmpeg_and_ffprobe_on_path(tmp_path, monkeypatch):
    monkeypatch.delenv("FFMPEG_LOCATION", raising=False)
    monkeypatch.setattr(h, "RESOURCE_DIR", str(tmp_path))
    monkeypatch.setattr(h, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(h, "ROOT", str(tmp_path))
    monkeypatch.setattr(h.shutil, "which", lambda name: str(tmp_path / "ffmpeg.exe") if name == "ffmpeg" else None)
    assert h._find_ffmpeg_dir() is None


def test_find_ffmpeg_dir_prefers_bundled_over_path(tmp_path, monkeypatch):
    monkeypatch.delenv("FFMPEG_LOCATION", raising=False)
    bundled = tmp_path / "ffmpeg-9.0" / "bin"
    bundled.mkdir(parents=True)
    monkeypatch.setattr(h, "RESOURCE_DIR", str(tmp_path))
    monkeypatch.setattr(h, "DATA_DIR", str(tmp_path / "elsewhere"))
    monkeypatch.setattr(h, "ROOT", str(tmp_path / "elsewhere"))
    monkeypatch.setattr(h.shutil, "which", lambda name: str(tmp_path / "ffmpeg.exe"))
    assert h._find_ffmpeg_dir() == str(bundled)


def test_find_ffmpeg_dir_env_location_still_wins(tmp_path, monkeypatch):
    env_dir = tmp_path / "envbin"
    env_dir.mkdir()
    monkeypatch.setenv("FFMPEG_LOCATION", str(env_dir))
    monkeypatch.setattr(h.shutil, "which", lambda name: str(tmp_path / "ffmpeg.exe"))
    assert h._find_ffmpeg_dir() == str(env_dir)
# --- _sanitize_filename / _ensure_ext / _redact_sensitive_text：文件安全与日志脱敏 ---

def test_sanitize_filename_blocks_windows_invalid_names_and_paths():
    assert h._sanitize_filename(r"..\CON.txt") == "_CON.txt"
    assert h._sanitize_filename("bad:name?.mp4") == "bad_name_.mp4"
    assert h._sanitize_filename("trailing. ") == "trailing"
    assert h._sanitize_filename("../../etc/passwd") == "passwd"


def test_ensure_ext_sanitizes_user_supplied_name():
    assert h._ensure_ext("folder/name") == "name.mp4"
    assert h._ensure_ext("../a:b.mp4") == "a_b.mp4"


def test_redact_sensitive_query_parameters_in_log_urls():
    value = h._redact_sensitive_text(
        "failed https://example.test/video?token=secret&quality=720&X-Amz-Signature=abc."
    )
    assert "secret" not in value and "abc" not in value
    assert "quality=720" in value
    assert "REDACTED" in value
    assert value.endswith(".")


def test_redact_sensitive_text_matches_uppercase_scheme():
    value = h._redact_sensitive_text("HTTP://EXAMPLE.COM/v?token=abc")
    assert "abc" not in value
    assert "token=REDACTED" in value

# --- _ensure_console_utf8：非 UTF-8 控制台打印中文不崩 ---

def test_ensure_console_utf8_reconfigures_stdout_and_stderr(monkeypatch):
    calls = []

    class FakeStream:
        def reconfigure(self, **kwargs):
            calls.append(kwargs)

    monkeypatch.setattr(h.sys, "stdout", FakeStream())
    monkeypatch.setattr(h.sys, "stderr", FakeStream())
    h._ensure_console_utf8()
    assert len(calls) == 2
    assert all(c["encoding"] == "utf-8" and c["errors"] == "replace" for c in calls)


def test_ensure_console_utf8_tolerates_none_and_plain_objects(monkeypatch):
    monkeypatch.setattr(h.sys, "stdout", None)
    monkeypatch.setattr(h.sys, "stderr", object())  # 没有 reconfigure
    h._ensure_console_utf8()  # 不应抛异常


# --- 第四轮审查修复：BOM 容忍 / 脱敏补全 / CLI logger / 进度重置等 ---

def _main_args(**over):
    base = dict(
        url="http://example.com/v.m3u8", out_dir=None, cookies=None, browser=None,
        user_agent=None, referer=None, proxy=None, output=None, overwrite=False,
        batch=None, retries=0, no_history=True, history_file=None,
    )
    base.update(over)
    return argparse.Namespace(**base)


def test_load_config_accepts_utf8_bom(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"retries": 5}), encoding="utf-8-sig")
    monkeypatch.setattr(h, "CONFIG_FILE", str(cfg))
    assert h._load_config() == {"retries": 5}


def test_cookie_json_and_batch_file_accept_utf8_bom(tmp_path):
    cj = tmp_path / "cookies.json"
    cj.write_text(json.dumps([{"domain": "example.com", "name": "a", "value": "b"}]),
                  encoding="utf-8-sig")
    assert h._is_json_cookie_file(str(cj)) is True
    tmp = h._convert_json_cookies(str(cj))
    assert "example.com" in _read_tmp_cookie(tmp)
    bf = tmp_path / "urls.txt"
    bf.write_text("# 注释\nhttp://example.com/a.m3u8 名字\n", encoding="utf-8-sig")
    assert h._read_batch_file(str(bf)) == [("http://example.com/a.m3u8", "名字")]


def test_redact_sensitive_text_hides_userinfo_and_fragment():
    value = h._redact_sensitive_text(
        "proxy http://alice:s3cret@127.0.0.1:7890 failed "
        "https://bob:pw@cdn.example.com/v.m3u8?token=T1#access_token=T2")
    for secret in ("alice", "s3cret", "bob", "pw", "T1", "T2"):
        assert secret not in value
    assert "REDACTED@127.0.0.1:7890" in value
    assert "REDACTED@cdn.example.com/v.m3u8?token=REDACTED#access_token=REDACTED" in value


def test_redact_url_hides_userinfo_and_query():
    value = h._redact_url("https://user:pass@cdn.example.com/v.m3u8?token=T")
    assert value == "https://<redacted>@cdn.example.com/v.m3u8?<redacted>"


def test_cli_logger_redacts_tokens_and_userinfo():
    out, err = io.StringIO(), io.StringIO()
    log = h._CliLogger(stream=out, err_stream=err)
    log.debug("[generic] Extracting URL: https://u:p@example.com/v.m3u8?token=SECRET&sig=X")
    log.warning("Unable to connect to proxy http://alice:s3cret@127.0.0.1:7890")
    log.error("ERROR: HTTP 403 https://cdn.example.com/seg.ts?token=LEAK")
    text = out.getvalue() + err.getvalue()
    for secret in ("SECRET", "s3cret", "LEAK", "u:p@"):
        assert secret not in text
    assert "REDACTED@example.com" in out.getvalue()
    assert "REDACTED@127.0.0.1:7890" in err.getvalue()
    assert "token=REDACTED" in err.getvalue()


def test_cli_logger_throttles_progress_but_keeps_final_line():
    out = io.StringIO()
    log = h._CliLogger(stream=out, err_stream=io.StringIO(), progress_interval=1.0)
    log._last_progress = time.monotonic()
    log.debug("[download]  10.0% of 1.00MiB at 1.00MiB/s ETA 00:09")  # 限频窗口内：丢弃
    log._last_progress -= 2.0
    log.debug("[download]  20.0% of 1.00MiB at 1.00MiB/s ETA 00:08")  # 过窗口：打印
    log.debug("[download]  30.0% of 1.00MiB at 1.00MiB/s ETA 00:07")  # 窗口内：丢弃
    log.debug("[download] 100% of 1.00MiB in 00:00:01 at 1.00MiB/s")  # 100% 必打
    lines = [ln for ln in out.getvalue().splitlines() if ln.startswith("[download]")]
    assert len(lines) == 2
    assert "20.0%" in lines[0] and "100%" in lines[1]


def test_format_history_line_flattens_title_and_id():
    line = h._format_history_line({
        "status": "success", "title": "evil\ntitle\x1b[31m", "id": "a\nb",
        "url": "https://e.com/v?x=1", "filepath": "C:/a.mp4", "time": "t",
    })
    assert "\n" not in line and "\x1b" not in line
    assert "evil title" in line and "(id=a b)" in line


def test_looks_like_media_file_excludes_manifests_and_metadata():
    assert h._looks_like_media_file("clip.mp4") is True
    for name in ("clip.json", "index.m3u8", "manifest.mpd", "clip.mp4.part", "a.ytdl"):
        assert h._looks_like_media_file(name) is False


def test_download_one_fallback_scan_ignores_metadata_json_and_playlist(tmp_path, monkeypatch):
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    captured = {}

    class FakeYDL:
        def __init__(self, opts):
            captured["outtmpl"] = opts["outtmpl"]

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download):
            staging = os.path.dirname(captured["outtmpl"])
            for name in ("clip [id].json", "index.m3u8", "clip [id].mp4"):
                with open(os.path.join(staging, name), "wb") as f:
                    f.write(b"x")
            return {}

    fake = types.ModuleType("yt_dlp")
    fake.YoutubeDL = FakeYDL
    monkeypatch.setitem(sys.modules, "yt_dlp", fake)
    entry, err = h._download_one(
        "http://example.com", {}, str(out_dir), False, str(tmp_path / "h.log"), False, None)
    assert err is None
    assert sorted(p.name for p in out_dir.iterdir()) == ["clip [id].mp4"]
    assert os.path.basename(entry["filepath"]) == "clip [id].mp4"


def test_download_one_escapes_percent_in_user_filename(tmp_path, monkeypatch):
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    captured = {}

    class FakeYDL:
        def __init__(self, opts):
            captured["outtmpl"] = opts["outtmpl"]

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download):
            # 模拟 yt-dlp 模板展开：%% -> %
            path = captured["outtmpl"].replace("%%", "%")
            with open(path, "wb") as f:
                f.write(b"x")
            return {"requested_downloads": [{"filepath": path}]}

    fake = types.ModuleType("yt_dlp")
    fake.YoutubeDL = FakeYDL
    monkeypatch.setitem(sys.modules, "yt_dlp", fake)
    entry, err = h._download_one(
        "http://example.com", {}, str(out_dir), False, str(tmp_path / "h.log"), False,
        "50%(title)s 100%")
    assert err is None
    assert "%%" in captured["outtmpl"]
    assert os.path.basename(entry["filepath"]) == "50%(title)s 100%.mp4"


def test_download_one_records_history_when_staging_dir_fails(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "yt_dlp", types.ModuleType("yt_dlp"))

    def fail_mkdtemp(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(h.tempfile, "mkdtemp", fail_mkdtemp)
    hist = tmp_path / "history.log"
    entry, err = h._download_one(
        "http://example.com/v?token=T", {}, str(tmp_path), True, str(hist), False, "clip.mp4")
    assert isinstance(err, OSError)
    assert entry["status"] == "failed"
    content = hist.read_text(encoding="utf-8")
    assert "[失败]" in content and "token=T" not in content


def test_main_ydl_opts_sets_timeout_retry_bounds_and_logger(tmp_path, monkeypatch):
    captured = {}

    def fake_single(url, name, ydl_opts, *args, **kwargs):
        captured.update(ydl_opts)
        return None

    monkeypatch.setattr(h, "_parse_args", lambda: _main_args(out_dir=str(tmp_path)))
    monkeypatch.setattr(h, "_load_config", lambda: {})
    monkeypatch.setattr(h, "_setup_ytdlp", lambda: None)
    monkeypatch.setattr(h, "_find_ffmpeg_dir", lambda: "/fake/ffmpeg/bin")
    monkeypatch.setattr(h, "_run_single", fake_single)
    h.main()
    assert captured["socket_timeout"] == h.SOCKET_TIMEOUT
    assert captured["retries"] == 0
    assert captured["fragment_retries"] == h.FRAGMENT_RETRIES
    assert captured["extractor_retries"] == 0
    assert isinstance(captured["logger"], h._CliLogger)


def test_main_single_failure_prints_redacted_error_and_exits_1(tmp_path, monkeypatch, capsys):
    err = RuntimeError("HTTP 403 https://cdn.example.com/v?token=SECRET123")
    monkeypatch.setattr(h, "_parse_args", lambda: _main_args(out_dir=str(tmp_path)))
    monkeypatch.setattr(h, "_load_config", lambda: {})
    monkeypatch.setattr(h, "_setup_ytdlp", lambda: None)
    monkeypatch.setattr(h, "_find_ffmpeg_dir", lambda: "/fake/ffmpeg/bin")
    monkeypatch.setattr(h, "_run_single", lambda *a, **k: err)
    with pytest.raises(SystemExit) as exc:
        h.main()
    assert exc.value.code == 1
    out = capsys.readouterr()
    assert "SECRET123" not in out.err and "token=REDACTED" in out.err
    assert "Traceback" not in out.err


def test_main_resolves_config_cookies_relative_to_data_dir(tmp_path, monkeypatch):
    captured = {}

    def fake_single(url, name, ydl_opts, *args, **kwargs):
        captured.update(ydl_opts)
        return None

    monkeypatch.setattr(h, "_parse_args", lambda: _main_args(out_dir=str(tmp_path)))
    monkeypatch.setattr(h, "_load_config", lambda: {"cookies": "conf/cookies.txt"})
    monkeypatch.setattr(h, "_setup_ytdlp", lambda: None)
    monkeypatch.setattr(h, "_find_ffmpeg_dir", lambda: "/fake/ffmpeg/bin")
    monkeypatch.setattr(h, "_run_single", fake_single)
    h.main()
    assert captured["cookiefile"] == os.path.join(h.DATA_DIR, "conf/cookies.txt")


def test_interactive_download_exits_cleanly_on_eof(monkeypatch, capsys):
    def raise_eof(prompt=""):
        raise EOFError

    monkeypatch.setattr(builtins, "input", raise_eof)
    h._interactive_download({}, "out", False, "hist", 0)
    assert "已退出" in capsys.readouterr().out


# --- GUI：任务开始重置进度状态 / 单行 URL+文件名解析 / 轮询兜底 ---

class _FakeProgress:
    def __init__(self):
        self.value = 0

    def __setitem__(self, key, val):
        self.value = val

    def __getitem__(self, key):
        return self.value


class _FakeText:
    def __init__(self, text):
        self.text = text

    def get(self, *args):
        return self.text


def _bare_app(gui, url_text="http://example.com/v.m3u8\n", name_value=""):
    app = gui.App.__new__(gui.App)
    app.worker = None
    app.q = queue.Queue()
    app._qlock = threading.Lock()
    app.url_text = _FakeText(url_text)
    app.out_var = types.SimpleNamespace(get=lambda: "")
    app.name_var = types.SimpleNamespace(get=lambda: name_value)
    app.cookie_var = types.SimpleNamespace(get=lambda: "")
    app.proxy_var = types.SimpleNamespace(get=lambda: "")
    app.progress = _FakeProgress()
    app._progress_title = "上一轮标题"
    app._seen_fragments = {1, 2, 3}
    app.stop_evt = threading.Event()
    app.status_var = types.SimpleNamespace(set=lambda v: None)
    return app


class _FakeThread:
    created = []

    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs
        _FakeThread.created.append(self)

    def start(self):
        pass

    def is_alive(self):
        return False


def test_gui_start_resets_progress_state_from_previous_run(tmp_path, monkeypatch):
    gui = _load_gui()
    app = _bare_app(gui)
    _FakeThread.created = []
    monkeypatch.setattr(gui.threading, "Thread", _FakeThread)
    monkeypatch.setattr(gui, "_configured_out_dir", lambda: str(tmp_path))
    app._start()
    assert app._seen_fragments == set()
    assert app._progress_title is None
    assert app.progress.value == 0


def test_gui_start_parses_filename_from_single_line(tmp_path, monkeypatch):
    gui = _load_gui()
    monkeypatch.setattr(gui.threading, "Thread", _FakeThread)
    monkeypatch.setattr(gui, "_configured_out_dir", lambda: str(tmp_path))

    _FakeThread.created = []
    app = _bare_app(gui, url_text="http://example.com/v.m3u8 我的名字\n")
    app._start()
    lines, out_dir, name, cookies, proxy, is_batch = _FakeThread.created[-1].kwargs["args"]
    assert lines == ["http://example.com/v.m3u8"]
    assert name == "我的名字" and is_batch is False

    _FakeThread.created = []
    app = _bare_app(gui, url_text="http://example.com/v.m3u8 行内名\n", name_value="输入框名")
    app._start()
    _, _, name, _, _, _ = _FakeThread.created[-1].kwargs["args"]
    assert name == "输入框名"  # 文件名输入框优先于行内文件名


def test_gui_poll_queue_reschedules_after_handler_error():
    gui = _load_gui()
    app = gui.App.__new__(gui.App)
    app.q = queue.Queue()
    app._qlock = threading.Lock()
    app._closing = False
    app.worker = None
    scheduled = []
    app.root = types.SimpleNamespace(after=lambda *a: scheduled.append(a), destroy=lambda: None)

    def boom(msg):
        raise RuntimeError("tcl error")

    app._append_log = boom
    app.q.put("log line")
    with pytest.raises(RuntimeError, match="tcl error"):
        app._poll_queue()
    assert scheduled and scheduled[-1][0] == 100


def test_gui_download_sets_timeout_and_fragment_retries(tmp_path, monkeypatch):
    gui = _load_gui()
    app = gui.App.__new__(gui.App)
    app.q = queue.Queue()
    app._qlock = threading.Lock()
    app.stop_evt = threading.Event()
    app._tmp_cookie = None
    captured = {}
    monkeypatch.setattr(gui, "_build_logger", lambda put: None)
    monkeypatch.setattr(gui.h, "_setup_ytdlp", lambda: None)
    monkeypatch.setattr(gui.h, "_find_ffmpeg_dir", lambda: "/fake/ffmpeg/bin")
    monkeypatch.setattr(gui.h, "_load_config", lambda: {})

    def fake_single(url, name, ydl_opts, *args, **kwargs):
        captured.update(ydl_opts)
        return None

    monkeypatch.setattr(gui.h, "_run_single", fake_single)
    app._download(["http://example.com"], str(tmp_path), None, None, None, False)
    assert captured["socket_timeout"] == gui.h.SOCKET_TIMEOUT
    assert captured["fragment_retries"] == gui.h.FRAGMENT_RETRIES
    assert captured["extractor_retries"] == 0
    assert captured["retries"] == 0


# --- 历史详情按 URL 片段折叠（不截断 URL 之后的文字）---

def test_format_history_line_detail_keeps_text_after_url_query():
    line = h._format_history_line({
        "status": "failed", "title": "t", "id": "i",
        "url": "https://example.com/v.m3u8?token=A",
        "error": "HTTP 403 https://cdn.example.com/v.m3u8?token=SECRET&sig=X (retry 3) [hint: check cookies]",
    })
    assert "SECRET" not in line and "sig=X" not in line
    assert "https://cdn.example.com/v.m3u8?<redacted> (retry 3) [hint: check cookies]" in line


def test_redact_url_in_text_masks_userinfo_and_trailing_punctuation():
    value = h._redact_url_in_text(
        "see (https://u:p@cdn.example.com/a.m3u8?token=T) and "
        "http://example.com/plain?x=1, done?why")
    assert value == ("see (https://<redacted>@cdn.example.com/a.m3u8?<redacted>) and "
                     "http://example.com/plain?<redacted>, done?why")


# --- 缺 pycryptodomex 时 ffmpeg 兜底静默（防子进程 stderr 泄露带 token 的 URL）---

def test_has_cryptodome_detects_loaded_module(monkeypatch):
    monkeypatch.setitem(sys.modules, "Cryptodome", types.ModuleType("Cryptodome"))
    assert h._has_cryptodome() is True


def test_harden_external_fallback_silences_ffmpeg_when_cryptodome_missing(monkeypatch):
    monkeypatch.setattr(h, "_has_cryptodome", lambda: False)
    opts = {}
    assert h._harden_external_fallback(opts) is True
    assert opts["external_downloader_args"]["ffmpeg_i"] == ["-loglevel", "quiet"]
    h._harden_external_fallback(opts)  # 幂等：重复调用不叠加
    assert opts["external_downloader_args"]["ffmpeg_i"] == ["-loglevel", "quiet"]


def test_harden_external_fallback_preserves_existing_args_and_skips_with_cryptodome(monkeypatch):
    monkeypatch.setattr(h, "_has_cryptodome", lambda: False)
    opts = {"external_downloader_args": {"ffmpeg_i": ["-threads", "1"], "ffmpeg_o": ["-x"]}}
    assert h._harden_external_fallback(opts) is True
    assert opts["external_downloader_args"]["ffmpeg_i"] == ["-loglevel", "quiet", "-threads", "1"]
    assert opts["external_downloader_args"]["ffmpeg_o"] == ["-x"]

    monkeypatch.setattr(h, "_has_cryptodome", lambda: True)
    opts2 = {}
    assert h._harden_external_fallback(opts2) is False
    assert opts2 == {}


def test_harden_external_fallback_overrides_non_quiet_loglevel(monkeypatch):
    monkeypatch.setattr(h, "_has_cryptodome", lambda: False)
    # 已有任意级别（含错误/警告/末尾无值）都统一收敛为前置 quiet，其余参数保持原序
    for original in (
        ["-loglevel", "error", "-threads", "1"],
        ["-loglevel=warning", "-threads", "1"],
        ["-threads", "1", "-loglevel", "info"],
    ):
        opts = {"external_downloader_args": {"ffmpeg_i": list(original)}}
        assert h._harden_external_fallback(opts) is True
        assert opts["external_downloader_args"]["ffmpeg_i"] == ["-loglevel", "quiet", "-threads", "1"]
    opts = {"external_downloader_args": {"ffmpeg_i": ["-loglevel", "quiet", "-threads", "1"]}}
    assert h._harden_external_fallback(opts) is True  # 已 quiet：幂等，不重复叠加
    assert opts["external_downloader_args"]["ffmpeg_i"] == ["-loglevel", "quiet", "-threads", "1"]
    opts = {"external_downloader_args": {"ffmpeg_i": ["-loglevel"]}}
    assert h._harden_external_fallback(opts) is True
    assert opts["external_downloader_args"]["ffmpeg_i"] == ["-loglevel", "quiet"]


def test_main_hardens_ffmpeg_fallback_when_cryptodome_missing(tmp_path, monkeypatch, capsys):
    captured = {}

    def fake_single(url, name, ydl_opts, *args, **kwargs):
        captured.update(ydl_opts)
        return None

    monkeypatch.setattr(h, "_parse_args", lambda: _main_args(out_dir=str(tmp_path)))
    monkeypatch.setattr(h, "_load_config", lambda: {})
    monkeypatch.setattr(h, "_setup_ytdlp", lambda: None)
    monkeypatch.setattr(h, "_find_ffmpeg_dir", lambda: "/fake/ffmpeg/bin")
    monkeypatch.setattr(h, "_has_cryptodome", lambda: False)
    monkeypatch.setattr(h, "_run_single", fake_single)
    h.main()
    assert captured["external_downloader_args"] == {"ffmpeg_i": ["-loglevel", "quiet"]}
    assert "pycryptodomex" in capsys.readouterr().err


def test_gui_download_hardens_ffmpeg_fallback_when_cryptodome_missing(tmp_path, monkeypatch):
    gui = _load_gui()
    app = gui.App.__new__(gui.App)
    app.q = queue.Queue()
    app._qlock = threading.Lock()
    app.stop_evt = threading.Event()
    app._tmp_cookie = None
    captured = {}
    monkeypatch.setattr(gui, "_build_logger", lambda put: None)
    monkeypatch.setattr(gui.h, "_setup_ytdlp", lambda: None)
    monkeypatch.setattr(gui.h, "_find_ffmpeg_dir", lambda: "/fake/ffmpeg/bin")
    monkeypatch.setattr(gui.h, "_load_config", lambda: {})
    monkeypatch.setattr(gui.h, "_has_cryptodome", lambda: False)

    def fake_single(url, name, ydl_opts, *args, **kwargs):
        captured.update(ydl_opts)
        return None

    monkeypatch.setattr(gui.h, "_run_single", fake_single)
    app._download(["http://example.com"], str(tmp_path), None, None, None, False)
    assert captured["external_downloader_args"] == {"ffmpeg_i": ["-loglevel", "quiet"]}
    logs = [it for it in list(app.q.queue) if isinstance(it, str)]
    assert any("pycryptodomex" in s for s in logs)  # 降级提示进入 GUI 日志面板


# --- 缺 pycryptodomex 的兜底提示：只在 ffmpeg 兜底失败时补充原因 ---

def test_fallback_error_hint_only_for_missing_cryptodome_ffmpeg_exit(monkeypatch):
    monkeypatch.setattr(h, "_has_cryptodome", lambda: False)
    msg = h._fallback_error_hint(RuntimeError("ERROR: ffmpeg exited with code 1"))
    assert msg.startswith("ERROR: ffmpeg exited with code 1")
    assert "requirements.txt" in msg
    assert h._fallback_error_hint("HTTP 403 Forbidden") == "HTTP 403 Forbidden"
    monkeypatch.setattr(h, "_has_cryptodome", lambda: True)
    assert h._fallback_error_hint("ERROR: ffmpeg exited with code 1") == "ERROR: ffmpeg exited with code 1"


def test_fallback_error_hint_is_idempotent(monkeypatch):
    monkeypatch.setattr(h, "_has_cryptodome", lambda: False)
    once = h._fallback_error_hint("ERROR: ffmpeg exited with code 1")
    again = h._fallback_error_hint(once)
    assert again == once
    assert once.count(h.FALLBACK_ERROR_SUFFIX) == 1


def test_main_single_failure_appends_fallback_hint_when_cryptodome_missing(tmp_path, monkeypatch, capsys):
    err = RuntimeError("ERROR: ffmpeg exited with code 3199971767")
    monkeypatch.setattr(h, "_parse_args", lambda: _main_args(out_dir=str(tmp_path)))
    monkeypatch.setattr(h, "_load_config", lambda: {})
    monkeypatch.setattr(h, "_setup_ytdlp", lambda: None)
    monkeypatch.setattr(h, "_find_ffmpeg_dir", lambda: "/fake/ffmpeg/bin")
    monkeypatch.setattr(h, "_has_cryptodome", lambda: False)
    monkeypatch.setattr(h, "_run_single", lambda *a, **k: err)
    with pytest.raises(SystemExit) as exc:
        h.main()
    assert exc.value.code == 1
    out = capsys.readouterr()
    assert "未检测到 pycryptodomex" in out.err  # 启动时的回退提示
    assert "错误：下载失败：ERROR: ffmpeg exited with code 3199971767" in out.err
    assert out.err.count(h.FALLBACK_ERROR_SUFFIX) == 1


def test_main_skips_fallback_hint_when_cryptodome_present(tmp_path, monkeypatch, capsys):
    captured = {}

    def fake_single(url, name, ydl_opts, *args, **kwargs):
        captured.update(ydl_opts)
        return None

    monkeypatch.setattr(h, "_parse_args", lambda: _main_args(out_dir=str(tmp_path)))
    monkeypatch.setattr(h, "_load_config", lambda: {})
    monkeypatch.setattr(h, "_setup_ytdlp", lambda: None)
    monkeypatch.setattr(h, "_find_ffmpeg_dir", lambda: "/fake/ffmpeg/bin")
    monkeypatch.setattr(h, "_has_cryptodome", lambda: True)
    monkeypatch.setattr(h, "_run_single", fake_single)
    h.main()
    assert "external_downloader_args" not in captured
    assert "pycryptodomex" not in capsys.readouterr().err


def test_run_batch_failure_log_includes_fallback_hint(tmp_path, monkeypatch):
    monkeypatch.setattr(h, "_has_cryptodome", lambda: False)
    monkeypatch.setattr(h, "DEFAULT_FAILED_FILE", str(tmp_path / "failed.txt"))
    monkeypatch.setattr(h, "_download_one", lambda *a, **k: ({}, RuntimeError("ERROR: ffmpeg exited with code 3")))
    logs = []
    ok, fail, _ = h._run_batch(
        [("http://example.com/v.m3u8", None)], {}, str(tmp_path), False,
        "history", False, 0, log=logs.append,
    )
    assert (ok, fail) == (0, 1)
    failures = [s for s in logs if "下载失败" in s]
    assert failures and "ffmpeg exited with code 3" in failures[0] and "requirements.txt" in failures[0]


def test_interactive_download_failure_print_includes_fallback_hint(monkeypatch, capsys):
    monkeypatch.setattr(h, "_has_cryptodome", lambda: False)
    answers = iter(["http://example.com/v.m3u8", "", ""])
    monkeypatch.setattr(builtins, "input", lambda prompt="": next(answers))
    monkeypatch.setattr(h, "_run_single", lambda *a, **k: RuntimeError("ERROR: ffmpeg exited with code 7"))
    h._interactive_download({}, "out", False, "hist", 0)
    out = capsys.readouterr().out
    assert "下载失败：ERROR: ffmpeg exited with code 7" in out
    assert "requirements.txt" in out
    assert "已退出" in out


def test_gui_download_failure_log_includes_fallback_hint(tmp_path, monkeypatch):
    gui = _load_gui()
    app = gui.App.__new__(gui.App)
    app.q = queue.Queue()
    app._qlock = threading.Lock()
    app.stop_evt = threading.Event()
    app._tmp_cookie = None
    monkeypatch.setattr(gui, "_build_logger", lambda put: None)
    monkeypatch.setattr(gui.h, "_setup_ytdlp", lambda: None)
    monkeypatch.setattr(gui.h, "_find_ffmpeg_dir", lambda: "/fake/ffmpeg/bin")
    monkeypatch.setattr(gui.h, "_load_config", lambda: {})
    monkeypatch.setattr(gui.h, "_has_cryptodome", lambda: False)
    monkeypatch.setattr(gui.h, "_run_single", lambda *a, **k: RuntimeError("ERROR: ffmpeg exited with code 2"))
    app._download(["http://example.com"], str(tmp_path), None, None, None, False)
    logs = [it for it in list(app.q.queue) if isinstance(it, str)]
    assert any("下载失败" in s and "requirements.txt" in s for s in logs)


def test_gui_download_skips_fallback_hint_when_cryptodome_present(tmp_path, monkeypatch):
    gui = _load_gui()
    app = gui.App.__new__(gui.App)
    app.q = queue.Queue()
    app._qlock = threading.Lock()
    app.stop_evt = threading.Event()
    app._tmp_cookie = None
    captured = {}
    monkeypatch.setattr(gui, "_build_logger", lambda put: None)
    monkeypatch.setattr(gui.h, "_setup_ytdlp", lambda: None)
    monkeypatch.setattr(gui.h, "_find_ffmpeg_dir", lambda: "/fake/ffmpeg/bin")
    monkeypatch.setattr(gui.h, "_load_config", lambda: {})
    monkeypatch.setattr(gui.h, "_has_cryptodome", lambda: True)

    def fake_single(url, name, ydl_opts, *args, **kwargs):
        captured.update(ydl_opts)
        return None

    monkeypatch.setattr(gui.h, "_run_single", fake_single)
    app._download(["http://example.com"], str(tmp_path), None, None, None, False)
    assert "external_downloader_args" not in captured
    logs = [it for it in list(app.q.queue) if isinstance(it, str)]
    assert not any("pycryptodomex" in s for s in logs)


# --- GUI 产物自检入口（hls_download_gui.exe --self-test-error-redaction）---

def test_gui_error_redaction_self_test_passes():
    gui = _load_gui()
    ok, detail = gui.run_error_redaction_self_test()
    assert ok is True and detail.startswith("OK")


def test_gui_error_redaction_self_test_detects_unredacted_payload(monkeypatch):
    gui = _load_gui()
    monkeypatch.setattr(gui.h, "_redact_sensitive_text", lambda text: text)
    ok, detail = gui.run_error_redaction_self_test()
    assert ok is False and "SECRET123" in detail


def test_gui_main_self_test_mode_writes_result_and_exit_code(tmp_path, monkeypatch):
    gui = _load_gui()
    result = tmp_path / "result.txt"
    monkeypatch.setattr(gui.sys, "argv", ["hls_download_gui.exe", "--self-test-error-redaction", str(result)])
    with pytest.raises(SystemExit) as exc:
        gui.main()
    assert exc.value.code == 0
    assert result.read_text(encoding="utf-8").startswith("OK: messagebox payload redacted")

    result2 = tmp_path / "result2.txt"
    monkeypatch.setattr(gui, "run_error_redaction_self_test", lambda: (False, "FAIL: boom"))
    monkeypatch.setattr(gui.sys, "argv", ["hls_download_gui.exe", "--self-test-error-redaction", str(result2)])
    with pytest.raises(SystemExit) as exc2:
        gui.main()
    assert exc2.value.code == 1
    assert "FAIL: boom" in result2.read_text(encoding="utf-8")

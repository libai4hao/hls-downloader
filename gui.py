# -*- coding: utf-8 -*-
"""gui.py — hls-downloader 的 tkinter 图形界面（核心下载 + 批量 + 代理）。"""
import logging
import os
import queue
import re
import sys
import threading
import types

import hls_download as h

# 尽早切换控制台编码：tkinter 缺失时的中文报错同样要能在非 UTF-8 控制台打印
h._ensure_console_utf8()

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, scrolledtext, ttk
except ImportError:
    raise SystemExit("错误：需要 tkinter（Python 标准库自带）。")


MAX_LOG_LINES = 5000
QUEUE_MAXSIZE = 5000


def _configured_out_dir():
    default = os.path.join(h.DATA_DIR, "downloads")
    return h._resolve_path(h._load_config().get("out_dir"), default)


class _QueueLogHandler(logging.Handler):
    """把 yt-dlp 的日志消息经 App._queue_put 推入 UI 队列，供主线程回显。"""

    def __init__(self, put):
        super().__init__()
        self._put = put

    def emit(self, record):
        self._put(h._redact_sensitive_text(record.getMessage()))


def _build_logger(put):
    logger = logging.getLogger("hls_gui_ytdlp")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    logger.addHandler(_QueueLogHandler(put))
    return logger


def _pick_evictable(items):
    """挑最旧的可牺牲消息下标：普通日志（str）优先，其次进度；全是关键事件返回 None。"""
    for i, item in enumerate(items):
        if not isinstance(item, tuple):
            return i
    for i, item in enumerate(items):
        if isinstance(item, tuple) and item[0] == "__progress__":
            return i
    return None


class App:
    def __init__(self, root):
        self.root = root
        self.root.title("HLS 视频下载器")
        self.q = queue.Queue(maxsize=QUEUE_MAXSIZE)
        self._qlock = threading.Lock()  # 保护队列淘汰的「取出→放回」原子性
        self.stop_evt = threading.Event()
        self.worker = None
        self._progress_title = None
        self._seen_fragments = set()
        self._closing = False
        self._tmp_cookie = None

        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(100, self._poll_queue)

    def _build_ui(self):
        pad = {"padx": 8, "pady": 4}
        frm = ttk.Frame(self.root, padding=10)
        frm.pack(fill="both", expand=True)

        ttk.Label(frm, text="视频链接（单条填 1 行；批量填多行，每行「URL [文件名]」）：").grid(row=0, column=0, sticky="w", **pad)
        self.url_text = scrolledtext.ScrolledText(frm, height=6, width=72)
        self.url_text.grid(row=1, column=0, columnspan=2, sticky="we", **pad)

        ttk.Label(frm, text="输出目录：").grid(row=2, column=0, sticky="w", **pad)
        self.out_var = tk.StringVar(value=_configured_out_dir())
        ttk.Entry(frm, textvariable=self.out_var, width=56).grid(row=3, column=0, sticky="we", **pad)
        ttk.Button(frm, text="选择…", command=self._pick_out).grid(row=3, column=1, **pad)

        ttk.Label(frm, text="文件名（可选，单条时生效）：").grid(row=4, column=0, sticky="w", **pad)
        self.name_var = tk.StringVar()
        ttk.Entry(frm, textvariable=self.name_var, width=56).grid(row=5, column=0, sticky="we", **pad)

        ttk.Label(frm, text="cookies 文件（可选，Netscape 或 Cookie-Editor JSON）：").grid(row=6, column=0, sticky="w", **pad)
        self.cookie_var = tk.StringVar()
        ttk.Entry(frm, textvariable=self.cookie_var, width=56).grid(row=7, column=0, sticky="we", **pad)
        ttk.Button(frm, text="选择…", command=self._pick_cookie).grid(row=7, column=1, **pad)

        ttk.Label(frm, text="代理（可选，如 http://127.0.0.1:7890）：").grid(row=8, column=0, sticky="w", **pad)
        self.proxy_var = tk.StringVar()
        ttk.Entry(frm, textvariable=self.proxy_var, width=56).grid(row=9, column=0, sticky="we", **pad)

        btns = ttk.Frame(frm)
        btns.grid(row=10, column=0, columnspan=2, sticky="w", **pad)
        ttk.Button(btns, text="开始下载", command=self._start).pack(side="left", padx=4)
        ttk.Button(btns, text="停止", command=self._stop).pack(side="left", padx=4)

        self.progress = ttk.Progressbar(frm, mode="determinate", maximum=100, value=0)
        self.progress.grid(row=11, column=0, columnspan=2, sticky="we", **pad)

        self.status_var = tk.StringVar(value="待命")
        self.status_label = tk.Label(
            frm, textvariable=self.status_var, anchor="w",
            font=("Microsoft YaHei", 11, "bold"), fg="#1a1a1a")
        self.status_label.grid(row=12, column=0, columnspan=2, sticky="we", **pad)

        self.log_text = scrolledtext.ScrolledText(frm, height=12, width=72, state="disabled")
        self.log_text.grid(row=13, column=0, columnspan=2, sticky="nsew", **pad)

        frm.columnconfigure(0, weight=1)
        frm.rowconfigure(13, weight=1)

    def _pick_out(self):
        d = filedialog.askdirectory()
        if d:
            self.out_var.set(d)

    def _pick_cookie(self):
        f = filedialog.askopenfilename()
        if f:
            self.cookie_var.set(f)

    def _queue_put(self, item, critical=False):
        """跨线程投递 UI 消息；队列满时挤掉最旧的普通日志/进度腾位。

        全程持锁做「取出→淘汰→原序放回→插入」，保证已在队列里排队的状态/错误等
        关键事件不被普通日志挤掉；仅当队列里全是关键事件时，critical 消息才挤掉
        最旧一条，普通消息则放弃插入。
        """
        with self._qlock:
            try:
                self.q.put_nowait(item)
                return
            except queue.Full:
                pass
            drained = []
            while True:
                try:
                    drained.append(self.q.get_nowait())
                except queue.Empty:
                    break
            drop = _pick_evictable(drained)
            if drop is None and not critical:
                # 队列里全是状态/错误：普通消息不与之争抢，原样放回
                for it in drained:
                    self.q.put_nowait(it)
                return
            if drop is None:
                drop = 0  # critical 保底：挤掉最旧一条关键事件，确保本次入队
            del drained[drop]
            for it in drained:
                self.q.put_nowait(it)
            self.q.put_nowait(item)

    def _poll_queue(self):
        """主线程统一消费队列：str=日志，__status__=状态栏，__progress__=进度，__error__=弹框。"""
        keep_polling = True
        try:
            try:
                # 每轮最多处理 300 条，避免高频日志长期占用 Tk 主线程。
                for _ in range(300):
                    item = self.q.get_nowait()
                    if isinstance(item, tuple):
                        kind, payload = item
                        if kind == "__status__":
                            self.status_var.set(payload)
                        elif kind == "__progress__":
                            self._set_progress(payload)
                        elif kind == "__error__":
                            payload = h._redact_sensitive_text(payload)
                            self._append_log(payload)
                            self.status_var.set("❌ 失败")
                            messagebox.showerror("错误", payload)
                    else:
                        self._append_log(item)
            except queue.Empty:
                pass
            if self._closing and self.worker:
                if not self.worker.is_alive():
                    # worker 已收尾（临时 cookie 等已清理），此时再销毁窗口
                    self.root.destroy()
                    keep_polling = False
        finally:
            # 单条消息处理异常（如 TclError）也要保底重排，否则界面从此不再刷新
            if keep_polling:
                self.root.after(100, self._poll_queue)

    def _set_progress(self, d):
        """根据 yt-dlp progress_hooks 的 dict 刷新进度条与状态栏。

        进度源优先级：
        1. HLS 分片进度 —— 以「已见分片号集合」计数 / fragment_count，单调不回退
           （concurrent_fragment_downloads 下 yt-dlp 的 fragment_index 乱序完成，
           直接用 index/count 会回跳）；
        2. yt-dlp 的 _percent_str（普通 HTTP 下载，最准）；
        3. downloaded_bytes / total_bytes（或 total_bytes_estimate）字节推算；
        4. live 流（无总片数、无总字节）—— 只显示已下载字节数，不设进度百分比。
        """
        if d.get("_reset"):
            self.progress["value"] = 0
            self._progress_title = None
            self._seen_fragments = set()
            return

        pct = None
        frag_index = d.get("fragment_index")
        frag_count = d.get("fragment_count")
        if frag_count:
            # 已见分片号计数：乱序完成下仍单调递增
            if not hasattr(self, "_seen_fragments"):
                self._seen_fragments = set()
            if frag_index:
                self._seen_fragments.add(frag_index)
            pct = min(len(self._seen_fragments), frag_count) / frag_count * 100
        if pct is None and d.get("_percent_str"):
            try:
                pct = float(d["_percent_str"].rstrip("%"))
            except (TypeError, ValueError):
                pct = None
        if pct is None and (d.get("total_bytes") or d.get("total_bytes_estimate")):
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            if total > 0:
                pct = (d.get("downloaded_bytes") or 0) / total * 100

        if pct is not None:
            self.progress["value"] = min(max(pct, 0.0), 100.0)

        title = (d.get("info_dict") or {}).get("title")
        if title:
            self._progress_title = title
        prefix = d.get("_prefix") or "下载中："
        live_done = (d.get("downloaded_bytes") or 0) / 1048576  # MB
        if self._progress_title:
            if pct is not None:
                self.status_var.set(f"{prefix}{self._progress_title}  {pct:.1f}%")
            elif not frag_count and live_done > 0:
                self.status_var.set(f"{prefix}{self._progress_title}  已下载 {live_done:.1f} MB")
            # HLS 分片下载但百分比尚未可用（_reset 后首帧）时不覆盖标题
            else:
                self.status_var.set(f"{prefix}{self._progress_title}")
        elif pct is not None:
            self.status_var.set(f"{prefix}{pct:.1f}%")

    def _append_log(self, msg):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", h._redact_sensitive_text(msg) + "\n")
        # 限制 Text 控件历史，防止长时间批量下载导致 GUI 内存持续增长。
        line_count = int(self.log_text.index("end-1c").split(".")[0])
        if line_count > MAX_LOG_LINES:
            self.log_text.delete("1.0", f"{line_count - MAX_LOG_LINES}.0")
        self.log_text.configure(state="disabled")
        self.log_text.see("end")

    def _cleanup_tmp_cookie(self):
        path = self._tmp_cookie
        self._tmp_cookie = None
        if path and os.path.isfile(path):
            try:
                os.remove(path)
            except OSError:
                pass

    def _start(self):
        if self.worker and self.worker.is_alive():
            messagebox.showinfo("提示", "已有下载在进行中。")
            return
        raw = self.url_text.get("1.0", "end").strip()
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        if not lines:
            messagebox.showwarning("提示", "请填写至少一个视频链接。")
            return
        out_dir = h._resolve_path(self.out_var.get().strip(), _configured_out_dir())
        name = self.name_var.get().strip() or None
        cookies = self.cookie_var.get().strip() or None
        proxy = self.proxy_var.get().strip() or None
        is_batch = len(lines) > 1
        if not is_batch:
            # 单行也按「URL [文件名]」解析：单条粘贴带文件名的行不再整行当 URL
            parts = lines[0].split(None, 1)
            line_name = parts[1].strip() if len(parts) > 1 else None
            lines = [parts[0]]
            name = name or line_name
        self.stop_evt.clear()
        # 每次任务开始都把上一轮的进度/标题/已见分片集合清空：
        # 单条下载没有批量那种逐条 _reset，不重置会导致第二次下载第一帧就显示 100%
        self._set_progress({"_reset": True})
        self.worker = threading.Thread(
            target=self._download, args=(lines, out_dir, name, cookies, proxy, is_batch),
            daemon=False)
        self.worker.start()

    def _stop(self):
        self.stop_evt.set()
        self._queue_put(("__status__", "已请求停止（当前片段结束后生效）…"), critical=True)

    def _on_close(self):
        """关闭窗口：下载中先请求停止，等 worker 收尾并清理临时文件后再销毁窗口。"""
        if self.worker and self.worker.is_alive():
            self._closing = True
            self.stop_evt.set()
            self.status_var.set("正在停止并清理，请稍候…（下载线程结束后自动关闭）")
        else:
            self.root.destroy()

    def _progress_hook(self, d, prefix="下载中："):
        """yt-dlp progress_hooks 回调（worker 线程）：把下载进度推到主线程。

        前缀随进度 payload 一起传入，避免 worker 写主线程属性造成竞态。
        """
        if d.get("status") in ("downloading", "finished"):
            self._queue_put(("__progress__", {**d, "_prefix": prefix}))

    def _download(self, lines, out_dir, name, cookies, proxy, is_batch):
        prefix = "下载中："

        def log(msg):
            self._queue_put(msg)

        def fail(msg):
            self._queue_put(("__error__", msg), critical=True)

        try:
            h._setup_ytdlp()
            ffmpeg_dir = h._find_ffmpeg_dir()
            if not ffmpeg_dir:
                fail("错误：找不到 ffmpeg。请安装 ffmpeg 并加入 PATH，或设置环境变量 FFMPEG_LOCATION 指向其 bin 目录；或改用完整版（内置 ffmpeg）。")
                return

            ydl_opts = {
                "ffmpeg_location": ffmpeg_dir,
                "format": "best",
                "merge_output_format": "mp4",
                "noplaylist": True,
                "concurrent_fragment_downloads": 16,
                # 单次网络读超时，避免半开连接把下载/停止/关闭窗口全部卡死
                "socket_timeout": h.SOCKET_TIMEOUT,
                # 重试由外层 _run_single/_run_batch 控制：整文件重试 0，分片级少量原地重试
                "retries": 0,
                "fragment_retries": h.FRAGMENT_RETRIES,
                "extractor_retries": 0,
                "logger": _build_logger(self._queue_put),
                "progress_hooks": [lambda d: self._progress_hook(d, prefix)],
            }
            # 源码环境没装 pycryptodomex 时，加密流会回退 ffmpeg 子进程：静默其 stderr 防 token 泄露
            if h._harden_external_fallback(ydl_opts):
                log(h.FFMPEG_FALLBACK_HINT)

            if cookies:
                if h._is_json_cookie_file(cookies):
                    tmp_cookie = h._convert_json_cookies(cookies)
                    if not tmp_cookie:
                        fail("错误：cookies 文件是 JSON 但结构不合法。")
                        return
                    self._tmp_cookie = tmp_cookie
                    log("提示：检测到 JSON cookies，已自动转 Netscape。")
                    cookies = tmp_cookie
                ydl_opts["cookiefile"] = cookies
            if proxy:
                ydl_opts["proxy"] = proxy

            config = h._load_config()
            history_enabled = h._as_bool(config.get("history", True))
            history_file = h._resolve_path(config.get("history_file"), h.DEFAULT_HISTORY_FILE)
            retries = 3
            try:
                retries = int(config.get("retries", 3))
            except (TypeError, ValueError):
                retries = 3
            retries = max(0, min(retries, h.MAX_RETRIES))
            os.makedirs(out_dir, exist_ok=True)

            if is_batch:
                # 批量：复用 h._run_batch；拦截「[i/M] 开始下载」更新进度前缀
                items = []
                for ln in lines:
                    parts = ln.split(None, 1)
                    url = parts[0]
                    nm = parts[1].strip() if len(parts) > 1 else None
                    items.append((url, nm))
                total = len(items)

                def batch_log(msg):
                    nonlocal prefix
                    m = re.match(r"\[(\d+)/(\d+)\] 开始下载", msg)
                    if m:
                        prefix = f"[{m.group(1)}/{total}] 正在下载："
                        self._queue_put(("__progress__", {"_reset": True}))
                    self._queue_put(msg)

                self._queue_put(("__status__", f"开始批量下载，共 {total} 条"), critical=True)
                ok, fail_count, failed_file = h._run_batch(
                    items, ydl_opts, out_dir, history_enabled, history_file,
                    False, retries, log=batch_log, stop_evt=self.stop_evt)
                if self.stop_evt.is_set():
                    self._queue_put(("__status__", "已停止"), critical=True)
                elif fail_count:
                    self._queue_put(("__status__", f"⚠️ 批量下载完成：成功 {ok}/{total}，失败 {fail_count}"), critical=True)
                else:
                    self._queue_put(("__status__", f"✅ 批量下载完成：成功 {ok}/{total}"), critical=True)
            else:
                self._queue_put(("__status__", "开始下载…"), critical=True)
                err = h._run_single(lines[0], name, ydl_opts, out_dir, history_enabled,
                                    history_file, False, retries, log=log,
                                    stop_evt=self.stop_evt)
                if self.stop_evt.is_set():
                    self._queue_put(("__status__", "已停止"), critical=True)
                elif err is not None:
                    log(f"下载失败：{h._fallback_error_hint(err)}")
                    self._queue_put(("__status__", "❌ 下载失败"), critical=True)
                else:
                    self._queue_put(("__status__", "✅ 下载成功"), critical=True)
        except h.DownloadCancelled:
            self._queue_put(("__status__", "已停止"), critical=True)
        except Exception as e:
            fail(f"异常：{e}")
        finally:
            self._cleanup_tmp_cookie()


def run_error_redaction_self_test():
    """无显示环境自检：把一条带 token 的错误推进 `_poll_queue`，验证弹窗与日志都已脱敏。

    供打包产物冒烟用（`hls_download_gui.exe --self-test-error-redaction <结果文件>`）：
    直接运行真实 exe 里的这份代码，不创建 Tk 根窗口、不弹真实对话框。
    返回 (ok, message)。
    """
    secret_url = "failed https://cdn.example.com/v/video.m3u8?token=SECRET123&sig=XYZ"
    shown = {}
    original = messagebox.showerror
    messagebox.showerror = lambda title, msg: shown.update(title=title, msg=msg)
    try:
        app = App.__new__(App)
        app.q = queue.Queue()
        app._qlock = threading.Lock()
        app.status_var = types.SimpleNamespace(set=lambda v: None)
        appended = []
        app._append_log = appended.append
        app.root = types.SimpleNamespace(after=lambda *a: None)
        app.worker = None
        app._closing = False
        app.q.put(("__error__", secret_url))
        app._poll_queue()
    finally:
        messagebox.showerror = original

    msg = shown.get("msg", "")
    if "SECRET123" in msg or "XYZ" in msg:
        return False, f"FAIL: messagebox received unredacted payload: {msg!r}"
    if "token=REDACTED" not in msg:
        return False, f"FAIL: messagebox payload missing redaction marker: {msg!r}"
    if any("SECRET123" in m for m in appended):
        return False, "FAIL: log panel received unredacted payload"
    return True, f"OK: messagebox payload redacted ({msg!r})"


def main():
    if len(sys.argv) >= 2 and sys.argv[1] == "--self-test-error-redaction":
        # 产物自检模式（CI 冒烟用）：windowed exe 没有 stdout，结果写入第二个参数指定的文件
        ok, detail = run_error_redaction_self_test()
        out_path = sys.argv[2] if len(sys.argv) >= 3 else None
        if out_path:
            try:
                with open(out_path, "w", encoding="utf-8") as f:
                    f.write(detail + "\n")
            except OSError:
                ok = False
        raise SystemExit(0 if ok else 1)
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()

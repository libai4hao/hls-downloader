# -*- coding: utf-8 -*-
"""
hls_download.py — 加密 HLS 视频下载器（yt-dlp + ffmpeg 封装）
支持下载加密的 HLS 流视频，支持粘贴网页链接下载和视频直链下载。

支持解决 IDM 报「由于法律原因，IDM无法下载此受保护的数据」的问题。
原理：这类视频是 AES-128 加密的 HLS 流，IDM 不会解密；本工具用 yt-dlp + ffmpeg
自动完成「抓 m3u8 → 下载分片 → 解密 → 合并成 MP4」，并保留源标题。

用法：
    python hls_download.py "<网页链接 或 视频直链m3u8 链接>" [输出目录]
    python hls_download.py                # 无参数：进入交互式引导（双击 exe 即用）

可选参数（防盗链 / 登录态 / 代理 / 历史记录 / 文件名 / 批量）：
    --cookies <文件>       读取 cookies 文件（Netscape cookies.txt 或 Cookie-Editor 的 JSON 导出，自动识别）
    -b, --browser <名>     从浏览器读 cookie（chrome / firefox / edge）
    --ua, --user-agent <串> 覆盖 User-Agent
    -r, --referer <url>    防盗链 Referer
    --proxy <url>          代理，如 http://127.0.0.1:7890
    -o, --output <文件名>  固定输出文件名（不含扩展名时自动补 .mp4，已含扩展名则原样）
    --overwrite            同名文件直接覆盖（默认加序号，如 名称 (1).mp4）
    --batch <文件>         批量下载，每行 "URL [文件名]"，# 注释行与空行忽略
    --retries <次数>       下载失败额外重试次数，默认 3（0 关闭重试）
    --no-history           本次下载不写入下载历史记录
    --history-file <文件>  下载历史文件路径，默认脚本同目录 download_history.log

配置（可选）：脚本启动时读取同目录的 config.json（若存在），
    命令行参数优先于 config.json，config.json 优先于内置默认值。
    字段见 config.example.json。

依赖定位（按优先级）：
    yt-dlp ：优先系统已安装，否则用脚本同目录 / 上级目录下的 ytdlp_lib/
    ffmpeg ：优先环境变量 FFMPEG_LOCATION，其次脚本同目录 / 上级目录 / 打包内置的 ffmpeg*/bin/，最后回退系统 PATH
"""
import argparse
import glob
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
import time
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

HERE = os.path.dirname(os.path.abspath(__file__))
FROZEN = getattr(sys, "frozen", False)
# 资源目录：exe 打包后从 _MEIPASS 读 ytdlp_lib / ffmpeg；源码运行 = 脚本目录
RESOURCE_DIR = getattr(sys, "_MEIPASS", HERE)
# 数据目录：exe 打包后写 exe 旁边（可写）；源码运行 = 脚本目录
DATA_DIR = os.path.dirname(sys.executable) if FROZEN else HERE
ROOT = os.path.dirname(HERE)  # 上级目录

CONFIG_FILE = os.path.join(DATA_DIR, "config.json")
DEFAULT_HISTORY_FILE = os.path.join(DATA_DIR, "download_history.log")
DEFAULT_FAILED_FILE = os.path.join(DATA_DIR, "failed_downloads.txt")
DEFAULT_RETRIES = 3
MAX_RETRIES = 10
MAX_HISTORY_DETAIL = 200
# 单次网络读超时（秒）：不设的话半开连接/对端不响应会无限阻塞，取消和重试都无从触发
SOCKET_TIMEOUT = 20
# 单个分片失败时的原地重试次数（避免一片失败就整个任务从头再下）
FRAGMENT_RETRIES = 3
# 源码环境缺 pycryptodomex 时的提示：加密流回退 ffmpeg 子进程，且其输出已被静默防泄露
FFMPEG_FALLBACK_HINT = (
    "提示：未检测到 pycryptodomex，加密 HLS 会回退 ffmpeg 子进程下载"
    "（无分片进度、停止需等整条结束，ffmpeg 输出已静默防止链接泄露）；"
    "建议执行 pip install -r requirements.txt 启用原生解密。"
)
# `_fallback_error_hint()` 追加在 ffmpeg 兜底失败信息后的原因后缀（同时用于幂等判断）
FALLBACK_ERROR_SUFFIX = (
    "（缺 pycryptodomex 时加密流回退 ffmpeg 且其输出被静默；"
    "安装 requirements.txt 可走原生解密并看到完整报错）"
)


class DownloadCancelled(Exception):
    pass


# 视为「已含扩展名」的音视频后缀，命中则文件名原样不补 .mp4
_VIDEO_EXTS = (
    ".mp4", ".mkv", ".ts", ".mov", ".flv", ".webm", ".avi",
    ".mp3", ".m4a", ".aac", ".wav", ".m3u8",
)
# staging 兜底扫描只认真正的成品媒体容器：.m3u8/.json 是清单/元数据，不是成品
_FINAL_MEDIA_EXTS = tuple(e for e in _VIDEO_EXTS if e != ".m3u8")


def _find_ffmpeg_dir():
    env = os.environ.get("FFMPEG_LOCATION")
    if env and os.path.isdir(env):
        return env
    bases = [RESOURCE_DIR, DATA_DIR]
    if not FROZEN:
        bases.append(ROOT)
    for base in dict.fromkeys(bases):
        hits = sorted(glob.glob(os.path.join(base, "ffmpeg*", "bin")))
        if hits:
            return hits[0]
    # Slim 发行版不内置 FFmpeg：允许使用系统 PATH 中的 ffmpeg/ffprobe。
    ffmpeg_exe = shutil.which("ffmpeg")
    ffprobe_exe = shutil.which("ffprobe")
    if ffmpeg_exe and ffprobe_exe:
        return os.path.dirname(os.path.abspath(ffmpeg_exe))
    return None


def _setup_ytdlp():
    # 1) 系统已安装
    try:
        import yt_dlp  # noqa: F401
        return
    except ImportError:
        pass
    # 2) 本地 lib
    bases = [RESOURCE_DIR, DATA_DIR]
    if not FROZEN:
        bases.append(ROOT)
    for base in dict.fromkeys(bases):
        lib = os.path.join(base, "ytdlp_lib")
        if os.path.isdir(lib):
            sys.path.insert(0, lib)
            return
    raise RuntimeError("错误：找不到 yt_dlp。请安装 yt-dlp，或把 ytdlp_lib 放到脚本同目录/上级目录。")


def _has_cryptodome():
    """yt-dlp 原生解密 AES-128 HLS（hlsnative）依赖 pycryptodomex（模块名 Cryptodome）。"""
    if "Cryptodome" in sys.modules:
        return True
    try:
        return importlib.util.find_spec("Cryptodome") is not None
    except (ImportError, ValueError):
        return False


def _harden_external_fallback(ydl_opts):
    """缺 Cryptodome 时让 ffmpeg 兜底下载器静默输出，防止带 token 的 URL 泄露到控制台。

    没有 Cryptodome 时 yt-dlp 会把加密 HLS 交给 FFmpegFD，而它 Popen(ffmpeg) 时把
    stderr 直接继承到控制台（不经过 params['logger'] 脱敏），ffmpeg 会把
    `Input #0, hls, from 'http://...?token=...'` 原样打出来（实测）。这里给 ffmpeg 输入
    参数加 `-loglevel quiet`：子进程不再输出，失败时由 yt-dlp 的 report_error 经脱敏
    logger 报「ffmpeg exited with code N」。装有 Cryptodome（发布包已内置）时不做改动。
    已有任何 `-loglevel`（如 `-loglevel error`）也会被移除并统一为 `-loglevel quiet`，
    避免非 quiet 级别仍把带 URL 的 ffmpeg 报错打到控制台。返回是否施加了兜底。
    """
    if _has_cryptodome():
        return False
    args = ydl_opts.setdefault("external_downloader_args", {})
    rest = []
    ff_args = list(args.get("ffmpeg_i") or [])
    i = 0
    while i < len(ff_args):
        if ff_args[i] == "-loglevel":
            i += 2  # 连同其值一起丢弃（末尾悬空时只丢选项本身）
            continue
        if ff_args[i].startswith("-loglevel="):
            i += 1
            continue
        rest.append(ff_args[i])
        i += 1
    args["ffmpeg_i"] = ["-loglevel", "quiet", *rest]
    return True


def _fallback_error_hint(err):
    """缺 pycryptodomex 且失败原因是 ffmpeg 兜底下载器退出时，补一句原因与解决办法。

    ffmpeg 输出已被 `-loglevel quiet` 静默（防带 token 的 URL 泄露），用户只能看到
    `ffmpeg exited with code N`；这里说明为什么没有细节、怎么拿回完整报错。
    幂等：已带原因后缀的文本原样返回，可在多个展示层重复调用。
    """
    text = str(err)
    if (not text or _has_cryptodome() or "ffmpeg exited with code" not in text
            or text.endswith(FALLBACK_ERROR_SUFFIX)):
        return text
    return text + FALLBACK_ERROR_SUFFIX


def _load_config():
    """读取同目录 config.json（可选）。读不到或损坏时返回空字典。

    用 utf-8-sig：Windows 记事本保存的「UTF-8 带 BOM」文件若按 utf-8 读会直接报
    Unexpected UTF-8 BOM，导致整份配置被静默忽略。
    """
    if not os.path.isfile(CONFIG_FILE):
        return {}
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError) as e:
        print(f"警告：config.json 读取失败，已忽略（{e}）")
        return {}


def _resolve_path(value, default):
    """把配置/命令行里的路径统一成绝对路径；相对路径以脚本目录为基准。"""
    if not value:
        return default
    # frozen(onedir 打包) 下相对路径以 exe 所在目录(DATA_DIR)为基准；源码运行 DATA_DIR==HERE
    return value if os.path.isabs(value) else os.path.join(DATA_DIR, value)


def _strip_ansi(text):
    """去掉文本里的 ANSI 颜色控制码（如 [0;31m），避免写进下载历史。"""
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def _ensure_console_utf8():
    """把 stdout/stderr 切到 UTF-8。

    Windows 非中文控制台（cp1252/cp437）默认编码装不下中文，打印帮助/报错文案时会抛
    UnicodeEncodeError 直接崩掉；统一改成 UTF-8 并把不可编码字符降级为替换字符。
    windowed 打包下 stdout/stderr 为 None，或无 reconfigure 时不处理。
    """
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def _redact_sensitive_text(text):
    """脱敏日志文本中的 URL 凭据：查询串/fragment 敏感键、以及 userinfo（user:pass@）。

    避免签名链接、令牌、代理口令进入 GUI 日志、CLI 输出或错误弹窗。
    """
    sensitive = {"token", "access_token", "refresh_token", "auth", "authorization",
                 "signature", "sig", "key", "apikey", "api_key", "password", "passwd"}
    # IGNORECASE：yt-dlp 会原样回显用户输入的大写 scheme URL（HTTP://...）
    url_pattern = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)

    def is_sensitive(key):
        normalized = key.lower().replace("-", "_")
        return (normalized in sensitive or "token" in normalized or
                "signature" in normalized or "authorization" in normalized or
                "credential" in normalized)

    def redact_pairs(value):
        pairs = parse_qsl(value, keep_blank_values=True)
        if not pairs:
            return value
        return urlencode([(k, "REDACTED" if is_sensitive(k) else v) for k, v in pairs])

    def replace(match):
        raw = match.group(0)
        suffix = ""
        while raw and raw[-1] in ".,;:!?)]}\u3002，；）》」』":
            suffix = raw[-1] + suffix
            raw = raw[:-1]
        try:
            parts = urlsplit(raw)
            netloc = parts.netloc
            if "@" in netloc:
                # 代理/直链里的 user:pass@ 凭据整体替换，只留主机端口
                netloc = "REDACTED@" + netloc.rsplit("@", 1)[1]
            query = redact_pairs(parts.query)
            fragment = redact_pairs(parts.fragment) if "=" in parts.fragment else parts.fragment
            if (netloc, query, fragment) == (parts.netloc, parts.query, parts.fragment):
                return raw + suffix
            return urlunsplit((parts.scheme, netloc, parts.path, query, fragment)) + suffix
        except ValueError:
            return "[URL REDACTED]" + suffix

    return url_pattern.sub(replace, str(text))


class _CliLogger:
    """CLI 下接管 yt-dlp 的全部输出：先脱敏再打印，进度行限频刷新。

    yt-dlp 检测到 params['logger'] 后会把 to_screen/warning/error 都改走这里，
    这样它自己回显的 URL（如 [generic] Extracting URL: ...?token=...）也会被脱敏；
    原先进度条是 \\r 原地刷新，这里改成限频的整行输出（默认 1 秒一条，100% 必打）。
    """

    _PROGRESS_PREFIX = "[download]"

    def __init__(self, stream=None, err_stream=None, progress_interval=1.0):
        self._stream = stream if stream is not None else sys.stdout
        self._err_stream = err_stream if err_stream is not None else sys.stderr
        self._progress_interval = progress_interval
        self._last_progress = 0.0

    def _write(self, stream, msg):
        try:
            stream.write(_redact_sensitive_text(_strip_ansi(str(msg))) + "\n")
            stream.flush()
        except (OSError, ValueError):
            pass

    @classmethod
    def _is_progress(cls, msg):
        return msg.startswith(cls._PROGRESS_PREFIX) and "% of" in msg

    def debug(self, msg):
        if self._is_progress(msg) and "100%" not in msg:
            now = time.monotonic()
            if now - self._last_progress < self._progress_interval:
                return
            self._last_progress = now
        self._write(self._stream, msg)

    def info(self, msg):
        self._write(self._stream, msg)

    def warning(self, msg):
        self._write(self._err_stream, msg)

    def error(self, msg):
        self._write(self._err_stream, msg)


def _sanitize_filename(name):
    """生成 Windows 安全文件名，去除路径穿越、非法字符及保留设备名。"""
    value = str(name or "").strip().replace("\\", "/").rsplit("/", 1)[-1]
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).rstrip(" .")
    if not value or value in {".", ".."}:
        value = "video"
    stem = value.split(".", 1)[0].upper()
    if stem in {"CON", "PRN", "AUX", "NUL"} or re.fullmatch(r"(?:COM|LPT)[1-9]", stem):
        value = "_" + value
    return value


def _raise_if_stopped(stop_evt):
    if stop_evt is not None and stop_evt.is_set():
        raise DownloadCancelled("下载已停止")


def _as_bool(value, default=True):
    """把配置里的布尔值（可能是字符串 "false"/"true"）规范成真正的 bool。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("false", "0", "no", "off"):
            return False
        if v in ("true", "1", "yes", "on"):
            return True
        return default
    return bool(value)


def _looks_like_media_file(name):
    """按扩展名判断 staging 里的文件是不是成品（排除 .part/.ytdl 残片与 .json/.m3u8 清单）。"""
    return name.lower().endswith(_FINAL_MEDIA_EXTS)


def _is_json_cookie_file(path):
    """判断 --cookies 指向的文件是否为 Cookie-Editor 导出的 JSON 格式（容忍 UTF-8 BOM）。"""
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        return isinstance(data, (dict, list))
    except (OSError, ValueError):
        return False


def _convert_json_cookies(src):
    """把 Cookie-Editor 的 JSON 导出转成 Netscape cookies.txt，写入临时文件并返回路径。

    转换失败（非预期结构）返回 None。
    """
    with open(src, "r", encoding="utf-8-sig") as f:
        data = json.load(f)
    cookies = data.get("cookies") if isinstance(data, dict) else data
    if not isinstance(cookies, list):
        return None
    lines = ["# Netscape HTTP Cookie File", ""]
    for c in cookies:
        if not isinstance(c, dict):
            continue
        # Netscape Cookie 文件是制表符分隔格式；拒绝控制字符和无效字段，
        # 避免恶意/损坏 JSON 注入额外列或破坏文件结构。
        domain = str(c.get("domain") or "").strip()
        if not domain or any(ch.isspace() for ch in domain) or "/" in domain:
            continue
        host_only = bool(c.get("hostOnly", False))
        include = "FALSE" if host_only else "TRUE"
        d = domain if host_only else (domain if domain.startswith(".") else "." + domain)
        path = str(c.get("path") or "/")
        if not path.startswith("/") or any(ch in path for ch in "\t\r\n"):
            path = "/"
        secure = "TRUE" if c.get("secure") else "FALSE"
        exp = c.get("expirationDate")
        if c.get("session") or exp is None:
            expiry = "0"
        else:
            try:
                expiry = str(int(float(exp)))
            except (TypeError, ValueError):
                expiry = "0"
        # Netscape 格式用 \t 分列：值里的控制字符会破坏列结构，先清掉
        name = str(c.get("name", "")).replace("\t", "").replace("\n", "").replace("\r", "")
        value = str(c.get("value", "")).replace("\t", "").replace("\n", "").replace("\r", "")
        lines.append("\t".join([d, include, path, secure, expiry, name, value]))
    fd, tmp = tempfile.mkstemp(prefix="hls_cookies_", suffix=".txt")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(lines) + "\n")
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    return tmp


def _ensure_ext(name):
    """把用户指定的文件名补全扩展名：已含常见音视频后缀则原样，否则补 .mp4。"""
    if not name or not str(name).strip():
        return None
    name = _sanitize_filename(name)
    if any(name.lower().endswith(e) for e in _VIDEO_EXTS):
        return name
    return name + ".mp4"


def _move_no_replace(src, dst):
    """同盘原子无覆盖发布：Windows 用 rename，POSIX 用硬链接。"""
    if os.name == "nt":
        try:
            os.rename(src, dst)
        except FileExistsError:
            return False
        return True
    try:
        os.link(src, dst)
    except FileExistsError:
        return False
    try:
        os.unlink(src)
    except OSError:
        pass  # 目标已完整发布，源文件由 staging 的 finally 清理
    return True


def _move_to_final(src, out_dir, overwrite):
    """把 staging 里的成品文件移到 out_dir。

    同名时默认加序号（名称 (1).mp4、(2)…）；--overwrite 时直接覆盖。
    返回最终落盘路径。
    """
    basename = os.path.basename(src)
    dst = os.path.join(out_dir, basename)
    if overwrite:
        existed = os.path.exists(dst)
        os.replace(src, dst)
        if existed:
            print(f"提示：{basename} 已存在，已覆盖")
        return dst
    root, ext = os.path.splitext(basename)
    i = 0
    while True:
        cand = basename if i == 0 else f"{root} ({i}){ext}"
        cand_path = os.path.join(out_dir, cand)
        if _move_no_replace(src, cand_path):
            if i:
                print(f"提示：{basename} 已存在，改存为 {cand}")
            return cand_path
        i += 1


def _read_batch_file(path):
    """读批量下载文件：每行 "URL [文件名]"，# 注释行与空行忽略。

    返回 [(url, 文件名或 None), ...]。用 utf-8-sig 容忍记事本保存的 BOM。
    """
    items = []
    with open(path, "r", encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split(None, 1)
            url = parts[0]
            name = parts[1].strip() if len(parts) > 1 else None
            items.append((url, name))
    return items


def _write_failed_list(path, items):
    """把最终仍失败的条目写成脱敏清单，每行 "URL [文件名]"。"""
    try:
        with open(path, "w", encoding="utf-8") as f:
            for url, name in items:
                safe_url = _redact_url(url)
                f.write(safe_url if not name else f"{safe_url} {name}")
                f.write("\n")
    except OSError as e:
        print(f"警告：写入失败清单失败：{e}")
        return False
    return True


def _retry_pending(download_one, pending, retries, stop_evt=None):
    """队列式重试：对 pending 里的条目做最多 retries 轮，成功移出队列。

    download_one 签名为 (url, name) -> error（None 表示成功）。
    stop_evt 可选：取消时返回已成功数，未尝试条目不计入失败。
    返回 (ok 增加数, 最终仍失败的 items)。
    """
    ok = 0
    for _ in range(retries):
        if not pending or (stop_evt is not None and stop_evt.is_set()):
            break
        still = []
        for url, name in pending:
            if stop_evt is not None and stop_evt.is_set():
                break  # 用户停止：剩余条目不再尝试
            try:
                err = download_one(url, name)
            except DownloadCancelled:
                return ok, []
            if err is None:
                ok += 1
            else:
                still.append((url, name))
        pending = still
    if stop_evt is not None and stop_evt.is_set():
        return ok, []  # 停止时不把未尝试条目计为失败
    return ok, pending


def _redact_url(url):
    """去掉签名查询串与 URL 内嵌 userinfo，避免 token/口令写进历史/失败清单。"""
    if not url:
        return url
    redacted = re.sub(r"\?.*$", "?<redacted>", str(url))
    return re.sub(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/@\s]+@", r"\1<redacted>@", redacted)


def _redact_url_in_text(text):
    """对文本中出现的每个 URL 遮 userinfo 并把查询串折叠为 `<redacted>`，其余文字原样保留。

    历史详情的错误文本里 URL 后面往往还有说明（如 `...url?token=... (retry 3)` 或文件路径），
    直接整串 `_redact_url` 会在第一个 `?` 处把后续文字一起截掉；这里只对 URL 片段做折叠。
    """
    if not text:
        return text
    url_pattern = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
    trailing = ".,;:!?)]}\u3002，；）》」』"

    def replace(match):
        raw = match.group(0)
        suffix = ""
        while raw and raw[-1] in trailing:
            suffix = raw[-1] + suffix
            raw = raw[:-1]
        return _redact_url(raw) + suffix

    return url_pattern.sub(replace, str(text))


def _clean_history_field(value):
    """历史行字段清洗：去 ANSI、把换行压成空格，保证一条历史只占一行。"""
    return _strip_ansi(str(value)).replace("\r", " ").replace("\n", " ")


def _format_history_line(entry):
    """把一条历史记录格式化成一行可读文本（log 格式）。"""
    status = entry.get("status", "?")
    title = _clean_history_field(entry.get("title") or "-")
    vid = _clean_history_field(entry.get("id") or "-")
    url = _redact_url(entry.get("url", ""))
    time = entry.get("time", "")
    # 成功时标文件，失败时标错误
    detail = entry.get("filepath") or entry.get("error") or entry.get("out_dir", "")
    detail = _clean_history_field(detail)
    detail = _redact_url_in_text(detail)
    if len(detail) > MAX_HISTORY_DETAIL:
        detail = detail[:MAX_HISTORY_DETAIL] + "…"
    mark = "[成功]" if status == "success" else ("[取消]" if status == "cancelled" else "[失败]")
    return _strip_ansi(f"{time} {mark} {title} (id={vid}) | {url} | {detail}")


def _append_history(history_file, entry):
    try:
        os.makedirs(os.path.dirname(history_file) or ".", exist_ok=True)
        with open(history_file, "a", encoding="utf-8") as f:
            f.write(_format_history_line(entry) + "\n")
    except OSError as e:
        print(f"警告：写入下载历史失败：{e}")


def _parse_args():
    parser = argparse.ArgumentParser(
        description="加密 HLS 视频下载器（yt-dlp + ffmpeg 封装）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("url", nargs="?", default=None,
                        help="网页链接 或 视频直链(m3u8)链接（与 --batch 二选一）")
    parser.add_argument(
        "out_dir", nargs="?", default=None,
        help="输出目录，默认脚本同目录下 downloads/",
    )

    # 登录态 / 反爬（二选一）
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--cookies", metavar="文件",
                       help="读取 cookies 文件（支持 Netscape cookies.txt 或 Cookie-Editor 导出的 JSON）")
    group.add_argument("-b", "--browser", metavar="名称",
                       help="从浏览器读 cookie（如 chrome / firefox / edge）")

    # 防盗链
    parser.add_argument("--ua", "--user-agent", dest="user_agent", metavar="串",
                        help="覆盖 User-Agent")
    parser.add_argument("-r", "--referer", metavar="URL", help="防盗链 Referer")
    parser.add_argument("--proxy", metavar="URL", help="代理，如 http://127.0.0.1:7890")

    # 文件名 / 重复处理 / 批量
    parser.add_argument("-o", "--output", metavar="文件名",
                        help="固定输出文件名（不含扩展名时自动补 .mp4，已含扩展名则原样）")
    parser.add_argument("--overwrite", action="store_true",
                        help="同名文件直接覆盖（默认加序号，如 名称 (1).mp4）")
    parser.add_argument("--batch", metavar="文件",
                        help="批量下载，每行 \"URL [文件名]\"，# 注释行与空行忽略")
    parser.add_argument("--retries", metavar="次数", type=int, default=None,
                        help="下载失败额外重试次数，默认 3（0 关闭重试）")

    # 历史记录
    parser.add_argument("--no-history", action="store_true",
                        help="本次下载不写入下载历史记录")
    parser.add_argument("--history-file", metavar="文件",
                        help="下载历史文件路径，默认脚本同目录 download_history.log")

    return parser.parse_args()


def _download_one(url, ydl_opts, out_dir, history_enabled, history_file, overwrite, want_name, log=print, stop_evt=None):
    """下载单个 URL，落到 out_dir（同名加序号/覆盖）。返回 (entry, error)。

    error 为 None 表示成功，否则为捕获到的异常（已写失败历史）。
    stop_evt 置位时抛 DownloadCancelled，并清理 staging。
    """
    entry = {
        "time": datetime.now().isoformat(timespec="seconds"),
        "url": url,
        "status": "success",
        "title": None,
        "id": None,
        "filepath": None,
        "out_dir": out_dir,
    }

    _raise_if_stopped(stop_evt)
    import yt_dlp  # 已由 main() 先调用 _setup_ytdlp() 保证可导入

    error = None
    staging_dir = None
    try:
        # 下载到同盘 staging 目录，保证 move 原子、不会留下半成品。
        # 放在 try 内：out_dir 不可写时也按普通失败记历史/可重试，而不是裸抛异常。
        staging_dir = tempfile.mkdtemp(dir=out_dir, prefix=".hls_staging_")
        opts = dict(ydl_opts)
        if want_name:
            # 只取文件名，防止 -o 里的绝对路径/上级目录逃出 staging
            final_name = _ensure_ext(want_name)
            # 用户文件名里的 % 不是 yt-dlp 模板：转义成 %% 防止 %(title)s 之类被展开
            opts["outtmpl"] = os.path.join(staging_dir, final_name.replace("%", "%%"))
            # 用户指定了扩展名时，让 ffmpeg 转封装成对应容器
            ext = os.path.splitext(final_name)[1].lstrip(".")
            if ext:
                opts["merge_output_format"] = ext
        else:
            opts["outtmpl"] = os.path.join(staging_dir, "%(title).180B [%(id)s].%(ext)s")

        if stop_evt is not None:
            def check_stop(_):
                _raise_if_stopped(stop_evt)

            hooks = list(opts.get("progress_hooks") or [])
            opts["progress_hooks"] = [check_stop, *hooks]

        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url=url, download=True)

        _raise_if_stopped(stop_evt)
        final_path = None
        downloaded = info.get("requested_downloads") if isinstance(info, dict) else None
        if downloaded:
            for d in downloaded:
                src = d.get("filepath") or d.get("filename")
                if src and os.path.isfile(src):
                    _raise_if_stopped(stop_evt)
                    p = _move_to_final(src, out_dir, overwrite)
                    final_path = final_path or p
        # 回退：拿不到 requested_downloads 时，扫 staging 里的成品文件
        # （只认媒体扩展名，避免把 .part/.ytdl 残片当成品移进输出目录）
        if final_path is None:
            for fn in sorted(os.listdir(staging_dir)):
                src = os.path.join(staging_dir, fn)
                if os.path.isfile(src) and _looks_like_media_file(fn):
                    _raise_if_stopped(stop_evt)
                    p = _move_to_final(src, out_dir, overwrite)
                    final_path = final_path or p

        if isinstance(info, dict):
            entry["title"] = info.get("title")
            entry["id"] = info.get("id")
        entry["filepath"] = final_path

        if final_path:
            log(f"已下载: {final_path}")
        else:
            log(f"完成，输出目录: {out_dir}")
    except DownloadCancelled as e:
        entry["status"] = "cancelled"
        entry["error"] = str(e)
        raise
    except Exception as e:
        entry["status"] = "failed"
        entry["error"] = str(e)
        error = e
    finally:
        if history_enabled:
            _append_history(history_file, entry)
        if staging_dir:
            shutil.rmtree(staging_dir, ignore_errors=True)

    return entry, error


def _run_single(url, name, ydl_opts, out_dir, history_enabled, history_file, overwrite, retries, log=print, stop_evt=None):
    """单条下载，失败后额外重试 retries 次。返回 error（None 表示成功）。

    stop_evt 可选：置位时抛 DownloadCancelled。
    """
    def _dl(u, n):
        return _download_one(u, ydl_opts, out_dir, history_enabled,
                             history_file, overwrite, n, log=log, stop_evt=stop_evt)[1]
    _raise_if_stopped(stop_evt)
    err = _dl(url, name)
    attempt = 1
    while err is not None and attempt <= retries:
        _raise_if_stopped(stop_evt)
        attempt += 1
        log(f"第 {attempt - 1} 次重试: {_redact_sensitive_text(url)}")
        err = _dl(url, name)
    return err


def _run_batch(items, ydl_opts, out_dir, history_enabled, history_file, overwrite, retries, log=print, stop_evt=None):
    """批量下载：第一轮全跑 → 失败进队列重试 → 耗尽写失败清单。返回 (ok, fail, failed_file)。

    stop_evt 可选：置位后停止后续条目与后续重试。
    """
    def _dl(u, n):
        return _download_one(u, ydl_opts, out_dir, history_enabled,
                             history_file, overwrite, n, log=log, stop_evt=stop_evt)[1]
    ok = fail = 0
    pending = []
    for i, (url, name) in enumerate(items, 1):
        if stop_evt is not None and stop_evt.is_set():
            break  # 停止：剩余条目不下载、不记失败
        log(f"[{i}/{len(items)}] 开始下载: {_redact_sensitive_text(url)}")
        try:
            err = _dl(url, name)
        except DownloadCancelled:
            log("已停止。")
            return ok, 0, None
        if err is None:
            ok += 1
        else:
            pending.append((url, name))
            log(f"[{i}/{len(items)}] 下载失败: {_redact_sensitive_text(url)}（{_redact_sensitive_text(_fallback_error_hint(err))}）")
    if stop_evt is not None and stop_evt.is_set():
        log("已停止。")
        return ok, 0, None
    if pending and retries > 0:
        log(f"重试失败条目（最多 {retries} 轮）…")
        try:
            gained, pending = _retry_pending(_dl, pending, retries, stop_evt)
        except DownloadCancelled:
            log("已停止。")
            return ok, 0, None
        ok += gained
        if stop_evt is not None and stop_evt.is_set():
            log("已停止。")
            return ok, 0, None
    fail = len(pending)
    failed_file = None
    if pending:
        failed_file = DEFAULT_FAILED_FILE
        if not _write_failed_list(failed_file, pending):
            failed_file = None
    if fail:
        if failed_file:
            log(f"批量下载完成：成功 {ok} 条，失败 {fail} 条（详见 {failed_file}）。")
        else:
            log(f"批量下载完成：成功 {ok} 条，失败 {fail} 条（失败清单写入失败）。")
    else:
        log(f"批量下载完成：成功 {ok} 条，失败 0 条。")
    return ok, fail, failed_file


def _interactive_download(ydl_opts, out_dir, history_enabled, history_file, retries):
    """无参数双击时的交互式引导：逐条输入链接下载，直接回车退出。"""
    print("=" * 60)
    print("HLS 视频下载器（交互模式）")
    print(f"输出目录：{out_dir}")
    print("输入视频链接开始下载；直接回车退出。")
    print("=" * 60)
    while True:
        try:
            url = input("\n视频链接 > ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n已退出。")
            return
        if not url:
            print("已退出。")
            return
        try:
            name = input("文件名（回车自动命名）> ").strip() or None
        except EOFError:
            name = None  # 输入被重定向/关闭：按自动命名继续，下一轮读取自然退出
        err = _run_single(url, name, ydl_opts, out_dir, history_enabled,
                          history_file, False, retries)
        if err is not None:
            print(f"下载失败：{_redact_sensitive_text(_fallback_error_hint(err))}")
        else:
            print("下载成功。")


def main():
    _ensure_console_utf8()
    args = _parse_args()
    config = _load_config()

    try:
        _setup_ytdlp()
    except RuntimeError as e:
        sys.exit(str(e))

    ffmpeg_dir = _find_ffmpeg_dir()
    if not ffmpeg_dir:
        sys.exit("错误：找不到 ffmpeg。请安装 ffmpeg 并加入 PATH，或设置环境变量 FFMPEG_LOCATION 指向其 bin 目录；或改用完整版（内置 ffmpeg）。")

    # 命令行参数 > config.json > 内置默认值
    # 命令行给的相对路径按调用者 CWD 解析（命令行惯例）；config 里的相对路径按 DATA_DIR 解析
    cookies = args.cookies or _resolve_path(config.get("cookies"), None)
    browser = args.browser or config.get("browser")
    if cookies and browser:
        sys.exit("错误：cookies 与 browser 不能同时使用（命令行与 config.json 中只能二选一）。")

    # --cookies 指向 Cookie-Editor 的 JSON 导出时，自动转成 Netscape 临时文件
    tmp_cookie = None
    try:
        if cookies and _is_json_cookie_file(cookies):
            tmp_cookie = _convert_json_cookies(cookies)
            if not tmp_cookie:
                sys.exit("错误：cookies 文件是 JSON 格式但结构不合法，无法转换（应为 Cookie-Editor 导出格式）。")
            print("提示：检测到 JSON 格式 cookies，已自动转换为 Netscape 格式。")
            cookies = tmp_cookie

        user_agent = args.user_agent or config.get("user_agent")
        referer = args.referer or config.get("referer")
        proxy = args.proxy or config.get("proxy")

        out_dir = _resolve_path(args.out_dir or config.get("out_dir"),
                                os.path.join(DATA_DIR, "downloads"))
        history_file = _resolve_path(args.history_file or config.get("history_file"),
                                     DEFAULT_HISTORY_FILE)
        # 历史记录开关：config 的 history 为 false/"false" 或命令行 --no-history 时关闭
        history_enabled = _as_bool(config.get("history", True)) and not args.no_history

        # 重试次数：命令行 > config.json > 默认 3
        retries = args.retries
        if retries is None:
            try:
                retries = int(config.get("retries", DEFAULT_RETRIES))
            except (TypeError, ValueError):
                sys.exit("错误：config.json 的 retries 必须是整数（如 3），当前值无效。")
        if retries < 0:
            sys.exit("错误：--retries 不能为负数。")
        if retries > MAX_RETRIES:
            sys.exit(f"错误：--retries 不能超过 {MAX_RETRIES}。")

        os.makedirs(out_dir, exist_ok=True)

        ydl_opts = {
            "ffmpeg_location": ffmpeg_dir,
            # m3u8 单流(HLS 多为音视频混合 TS)用 best 最稳
            "format": "best",
            # 下载的 TS 由 ffmpeg 转封装成 mp4
            "merge_output_format": "mp4",
            "noplaylist": True,
            "concurrent_fragment_downloads": 16,
            # 单次网络读超时，避免半开连接把下载/停止/重试全部卡死
            "socket_timeout": SOCKET_TIMEOUT,
            # 外层 _run_single/_run_batch 已实现重试：整文件重试留 0 避免次数相乘，
            # 分片级只留少量原地重试（一片抖动不必整个任务从头再下）
            "retries": 0,
            "fragment_retries": FRAGMENT_RETRIES,
            "extractor_retries": 0,
            # 接管 yt-dlp 自身输出：统一脱敏（token/userinfo）后再打印
            "logger": _CliLogger(),
        }
        # 源码环境没装 pycryptodomex 时，加密流会回退 ffmpeg 子进程：静默其 stderr 防 token 泄露
        if _harden_external_fallback(ydl_opts):
            print(FFMPEG_FALLBACK_HINT, file=sys.stderr)

        # 登录态
        if cookies:
            ydl_opts["cookiefile"] = cookies
        if browser:
            ydl_opts["cookiesfrombrowser"] = (browser,)

        # 防盗链 / 覆盖 UA
        headers = {}
        if user_agent:
            headers["User-Agent"] = user_agent
        if referer:
            headers["Referer"] = referer
        if headers:
            ydl_opts["http_headers"] = headers

        # 代理
        if proxy:
            ydl_opts["proxy"] = proxy

        # 参数互斥校验
        if args.batch and args.url:
            sys.exit("错误：url 与 --batch 不能同时使用。")
        if args.batch and args.output:
            sys.exit("错误：--output 与 --batch 不能同时使用（批量时文件名写在每行链接后面）。")

        if not args.batch and not args.url:
            # 无参数双击：进入交互式引导，而非报错闪退
            _interactive_download(ydl_opts, out_dir, history_enabled, history_file, retries)
        elif args.batch:
            items = _read_batch_file(args.batch)
            if not items:
                sys.exit("错误：批量文件为空或无可下载的 URL。")
            ok, fail, _ = _run_batch(items, ydl_opts, out_dir, history_enabled,
                                     history_file, args.overwrite, retries)
            if fail:
                sys.exit(1)  # 批量有失败时以非零码退出，便于脚本/CI 感知
        else:
            err = _run_single(args.url, args.output, ydl_opts, out_dir,
                              history_enabled, history_file, args.overwrite, retries)
            if err is not None:
                # 不裸抛异常：避免把 yt-dlp 内部栈和可能未脱敏的报错原文打到 stderr
                print(f"错误：下载失败：{_redact_sensitive_text(_fallback_error_hint(err))}", file=sys.stderr)
                sys.exit(1)
    finally:
        if tmp_cookie and os.path.isfile(tmp_cookie):
            try:
                os.remove(tmp_cookie)
            except OSError:
                pass


if __name__ == "__main__":
    main()

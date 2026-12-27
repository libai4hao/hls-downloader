# -*- coding: utf-8 -*-
"""三份 PyInstaller spec（build_cli / build_gui / build_portable）共用的构建准备逻辑。

spec 只声明「入口脚本、产物名、是否 console」，公共步骤统一放这里：
- 本地 ytdlp_lib 存在时插到 sys.path 最前（打包优先用本地 nightly yt-dlp）
- 解析 HLS_BUNDLE_FFMPEG（默认 1 内置；0/false/no 关闭）
- 定位并校验 ffmpeg.exe / ffprobe.exe（优先项目目录，否则上级目录）
- 清空 --distpath 下的同名旧产物目录（PyInstaller 自身不清理，旧文件会叠加出嵌套镜像）
- collect_all("yt_dlp") 收集完整 extractor 集合；拼接内置 ffmpeg 二进制；按目标路径去重

本模块顶层不 import PyInstaller，纯函数可直接在 pytest 里单测（collect_ytdlp 除外）。
"""
import os
import shutil
from pathlib import Path

FFMPEG_MISSING_MESSAGE = "Bundled build requested, but ffmpeg.exe/ffprobe.exe were not found."


def prepare_ytdlp_path(root):
    """本地 ytdlp_lib 存在时插到 sys.path 最前（与 hls_download._setup_ytdlp 的优先级相反：打包优先本地）。"""
    import sys
    lib = os.path.join(str(root), "ytdlp_lib")
    if os.path.isdir(lib) and lib not in sys.path:
        sys.path.insert(0, lib)


def bundle_ffmpeg_enabled(environ=None):
    """HLS_BUNDLE_FFMPEG=0/false/no（忽略大小写与空白）关闭内置 ffmpeg，其余（含未设置）开启。"""
    env = os.environ if environ is None else environ
    return env.get("HLS_BUNDLE_FFMPEG", "1").strip().lower() not in {"0", "false", "no"}


def find_ffmpeg_binaries(root, bundle_ffmpeg):
    """返回 (ffmpeg.exe, ffprobe.exe) 路径；不内置 ffmpeg 时均为 None。

    内置时优先项目目录 ROOT/ffmpeg*/bin/，否则上级目录；任一二进制缺失即 SystemExit，
    不再静默打半成品包。
    """
    root = Path(root)
    ffmpeg_bin = None
    if bundle_ffmpeg:
        ffmpeg_bin = next(root.glob("ffmpeg*/bin/ffmpeg.exe"), None)
        if ffmpeg_bin is None:
            ffmpeg_bin = next(root.parent.glob("ffmpeg*/bin/ffmpeg.exe"), None)
    ffmpeg_dir = ffmpeg_bin.parent if ffmpeg_bin else None
    ffprobe_bin = ffmpeg_dir / "ffprobe.exe" if ffmpeg_dir else None
    if bundle_ffmpeg and (ffmpeg_bin is None or ffprobe_bin is None or not ffprobe_bin.is_file()):
        raise SystemExit(FFMPEG_MISSING_MESSAGE)
    return ffmpeg_bin, ffprobe_bin


def remove_old_dist(distpath, name):
    """清空 --distpath 下的同名产物目录（PyInstaller 不清，旧产物会与新构建叠加）。"""
    shutil.rmtree(Path(distpath) / name, ignore_errors=True)


def collect_ytdlp():
    """保留 yt-dlp 完整动态 extractor 集合，避免站点支持因激进裁剪而回归。返回 (datas, binaries, hiddenimports)。"""
    from PyInstaller.utils.hooks import collect_all
    return collect_all("yt_dlp")


def bundle_binaries(yt_binaries, ffmpeg_bin, ffprobe_bin):
    """yt-dlp 自带二进制 + 内置 ffmpeg/ffprobe（落到产物 ffmpeg/bin 下，与 _find_ffmpeg_dir 搜索一致）。"""
    binaries = list(yt_binaries)
    if ffmpeg_bin:
        binaries.append((str(ffmpeg_bin), "ffmpeg/bin"))
    if ffprobe_bin:
        binaries.append((str(ffprobe_bin), "ffmpeg/bin"))
    return binaries


def unique_entries(entries):
    """按目标相对路径（Analysis TOC 元组首字段，大小写不敏感、统一斜杠）去重，保留首次出现。"""
    seen = set()
    result = []
    for entry in entries:
        key = str(entry[0]).lower().replace("\\", "/")
        if key not in seen:
            seen.add(key)
            result.append(entry)
    return result
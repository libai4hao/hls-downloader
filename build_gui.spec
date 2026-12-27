# build_gui.spec — GUI 独立 onedir 包（windowed，无控制台）
# HLS_BUNDLE_FFMPEG=1（默认）内置 ffmpeg/ffprobe；=0 打精简变体，运行时靠 PATH / FFMPEG_LOCATION
import sys
from pathlib import Path

ROOT = Path(SPECPATH).resolve()
sys.path.insert(0, str(ROOT / "tools"))
from pyinstaller_build_common import (  # noqa: E402
    bundle_binaries, bundle_ffmpeg_enabled, collect_ytdlp,
    find_ffmpeg_binaries, prepare_ytdlp_path, remove_old_dist,
)

prepare_ytdlp_path(ROOT)
BUNDLE_FFMPEG = bundle_ffmpeg_enabled()
# 防复发：PyInstaller 不清 dist 下同名旧目录，旧产物会与新构建叠加出嵌套镜像
remove_old_dist(DISTPATH, "hls_download_gui")
FFMPEG_BIN, FFPROBE_BIN = find_ffmpeg_binaries(ROOT, BUNDLE_FFMPEG)

# 保留 yt-dlp 完整动态 extractor 集合，避免站点支持因激进裁剪而回归。
_yt_datas, _yt_binaries, _yt_hidden = collect_ytdlp()
binaries = bundle_binaries(_yt_binaries, FFMPEG_BIN, FFPROBE_BIN)

a = Analysis(
    [str(ROOT / "gui.py")],
    pathex=[str(ROOT), str(ROOT / "ytdlp_lib")],
    binaries=binaries,
    datas=_yt_datas,
    hiddenimports=_yt_hidden,
    hookspath=[],
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="hls_download_gui",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=str(ROOT / "app.ico"),
    version=str(ROOT / "version_info.txt"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="hls_download_gui",
)
# build_portable.spec — CLI + GUI 共享一个 _internal 运行时的 onedir 组合包
# HLS_BUNDLE_FFMPEG=1（默认）内置 ffmpeg/ffprobe；=0 打 Portable Slim（运行时靠 PATH / FFMPEG_LOCATION）
import sys
from pathlib import Path

ROOT = Path(SPECPATH).resolve()
sys.path.insert(0, str(ROOT / "tools"))
from pyinstaller_build_common import (  # noqa: E402
    bundle_binaries, bundle_ffmpeg_enabled, collect_ytdlp,
    find_ffmpeg_binaries, prepare_ytdlp_path, remove_old_dist, unique_entries,
)

prepare_ytdlp_path(ROOT)
BUNDLE_FFMPEG = bundle_ffmpeg_enabled()
# 防复发：PyInstaller 不清 dist 下同名旧目录，旧产物会与新构建叠加出嵌套镜像
remove_old_dist(DISTPATH, "hls_downloader_portable")
FFMPEG_BIN, FFPROBE_BIN = find_ffmpeg_binaries(ROOT, BUNDLE_FFMPEG)

# Both analyses use the same dependency collection. COLLECT deduplicates by destination.
_yt_datas, _yt_binaries, _yt_hidden = collect_ytdlp()
common_binaries = bundle_binaries(_yt_binaries, FFMPEG_BIN, FFPROBE_BIN)

cli = Analysis([str(ROOT / "hls_download.py")], pathex=[str(ROOT), str(ROOT / "ytdlp_lib")],
               binaries=list(common_binaries), datas=list(_yt_datas), hiddenimports=list(_yt_hidden),
               hookspath=[], runtime_hooks=[], excludes=[], noarchive=False)
gui = Analysis([str(ROOT / "gui.py")], pathex=[str(ROOT), str(ROOT / "ytdlp_lib")],
               binaries=list(common_binaries), datas=list(_yt_datas), hiddenimports=list(_yt_hidden),
               hookspath=[], runtime_hooks=[], excludes=[], noarchive=False)
pyz_cli = PYZ(cli.pure)
pyz_gui = PYZ(gui.pure)
exe_cli = EXE(pyz_cli, cli.scripts, [], exclude_binaries=True, name="hls_download",
              console=True, debug=False, strip=False, upx=False,
              icon=str(ROOT / "app.ico"), version=str(ROOT / "version_info.txt"))
exe_gui = EXE(pyz_gui, gui.scripts, [], exclude_binaries=True, name="hls_download_gui",
              console=False, debug=False, strip=False, upx=False,
              icon=str(ROOT / "app.ico"), version=str(ROOT / "version_info.txt"))
all_binaries = unique_entries(cli.binaries + gui.binaries)
all_datas = unique_entries(cli.datas + gui.datas)
coll = COLLECT(exe_cli, exe_gui, all_binaries, all_datas,
               strip=False, upx=False, name="hls_downloader_portable")
# -*- coding: utf-8 -*-
"""三份 PyInstaller spec 共用构建模块 (tools/pyinstaller_build_common.py) 的回归测试。"""
import importlib.util
import sys
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent.parent / "tools"


def _load_tools_module(name):
    spec = importlib.util.spec_from_file_location(name, TOOLS_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


build_common = _load_tools_module("pyinstaller_build_common")


def test_bundle_ffmpeg_enabled_env_values():
    assert build_common.bundle_ffmpeg_enabled({}) is True
    assert build_common.bundle_ffmpeg_enabled({"HLS_BUNDLE_FFMPEG": "1"}) is True
    for off in ("0", "false", "False", " no "):
        assert build_common.bundle_ffmpeg_enabled({"HLS_BUNDLE_FFMPEG": off}) is False


def test_find_ffmpeg_binaries_prefers_project_then_parent(tmp_path):
    proj = tmp_path / "proj"
    (proj).mkdir()
    parent_ffmpeg = tmp_path / "ffmpeg-7.0" / "bin"
    parent_ffmpeg.mkdir(parents=True)
    (parent_ffmpeg / "ffmpeg.exe").write_bytes(b"")
    (parent_ffmpeg / "ffprobe.exe").write_bytes(b"")
    # 项目目录没有 ffmpeg*：回退到上级目录
    assert build_common.find_ffmpeg_binaries(proj, True) == (
        parent_ffmpeg / "ffmpeg.exe", parent_ffmpeg / "ffprobe.exe")
    # 项目目录自己带 ffmpeg*：优先项目目录
    local = proj / "ffmpeg-local" / "bin"
    local.mkdir(parents=True)
    (local / "ffmpeg.exe").write_bytes(b"")
    (local / "ffprobe.exe").write_bytes(b"")
    assert build_common.find_ffmpeg_binaries(proj, True) == (
        local / "ffmpeg.exe", local / "ffprobe.exe")
    # 不内置 ffmpeg：不查找也不报错
    assert build_common.find_ffmpeg_binaries(tmp_path / "nowhere", False) == (None, None)


def test_find_ffmpeg_binaries_fails_when_bundled_binary_missing(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    with pytest.raises(SystemExit, match="Bundled build requested"):
        build_common.find_ffmpeg_binaries(proj, True)
    local = proj / "ffmpeg-x" / "bin"
    local.mkdir(parents=True)
    (local / "ffmpeg.exe").write_bytes(b"")
    with pytest.raises(SystemExit, match="Bundled build requested"):
        build_common.find_ffmpeg_binaries(proj, True)  # 缺 ffprobe.exe


def test_bundle_binaries_appends_ffmpeg_destination(tmp_path):
    ff = tmp_path / "ffmpeg.exe"
    fp = tmp_path / "ffprobe.exe"
    result = build_common.bundle_binaries([("yt.bin", "yt_dlp")], ff, fp)
    assert result == [("yt.bin", "yt_dlp"), (str(ff), "ffmpeg/bin"), (str(fp), "ffmpeg/bin")]
    assert build_common.bundle_binaries([("yt.bin", "yt_dlp")], None, None) == [("yt.bin", "yt_dlp")]


def test_unique_entries_dedupes_case_insensitive_destination():
    entries = [("Cryptodome/Cipher/_raw_aes.pyd", "a"), ("cryptodome\\cipher\\_raw_aes.pyd", "b"),
               ("other/file.bin", "c")]
    assert build_common.unique_entries(entries) == [
        ("Cryptodome/Cipher/_raw_aes.pyd", "a"), ("other/file.bin", "c")]


def test_remove_old_dist_only_removes_named_dir(tmp_path):
    dist = tmp_path / "dist"
    (dist / "hls_download" / "nested").mkdir(parents=True)
    (dist / "keep.txt").write_text("x", encoding="utf-8")
    build_common.remove_old_dist(dist, "hls_download")
    assert not (dist / "hls_download").exists()
    assert (dist / "keep.txt").is_file()
    build_common.remove_old_dist(dist, "not-there")  # 不存在不报错


def test_prepare_ytdlp_path_inserts_vendored_lib(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "path", list(sys.path))
    proj = tmp_path / "proj"
    (proj / "ytdlp_lib").mkdir(parents=True)
    build_common.prepare_ytdlp_path(proj)
    assert sys.path[0] == str(proj / "ytdlp_lib")
    # 没有 ytdlp_lib 目录时不改动 sys.path
    monkeypatch.setattr(sys, "path", list(sys.path))
    empty = tmp_path / "empty"
    empty.mkdir()
    before = list(sys.path)
    build_common.prepare_ytdlp_path(empty)
    assert sys.path == before


def test_smoke_gui_error_redaction_rejects_missing_exe(tmp_path):
    smoke = _load_tools_module("smoke_gui_error_redaction")
    assert smoke.main(str(tmp_path)) == 1
    (tmp_path / "hls_download_gui.exe").write_bytes(b"")
    # exe 存在但缺 _internal：同样拒绝
    assert smoke.main(str(tmp_path)) == 1
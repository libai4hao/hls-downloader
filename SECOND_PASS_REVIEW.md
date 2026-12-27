# 第二轮代码审查与实施记录

本轮改动已合入 `main` 并随 **v1.12.0** 发布。审查范围：GUI 生命周期、凭据与日志安全、打包 spec 重构、CI 并行构建与发布校验。

> **后续变更（v1.12.1）**：本文记录的「四路并行构建 + 4 个 zip」已调整为「test 与 prepare-ffmpeg 并行 + 三路构建 + 3 个 zip」，独立 `hls-downloader-gui.zip` 不再发行。原因与实测数据见 `doc/迭代计划.md` V1.12.1 小节、`doc/发布SOP.md`、`BUILDING.md`。本文其余内容（代码安全改造、spec 重构）仍然有效。

> **补充审查（v1.12.1 之后，随 v1.12.2 发布）**：见文末「第三轮审查修复」小节。

## 已实施

| 改造项 | 落地方式 |
|--------|----------|
| GUI Worker 生命周期修复 | 去掉固定 30 秒关闭超时强杀；请求停止后等 Worker `finally` 清理完再销毁窗口；Worker 改为非 daemon，避免后台线程被解释器直接中止 |
| Cookie 安全清理 | 临时 cookie 文件只在 Worker 收尾后删除，关闭流程不再提前删；初始化失败路径仍保留清理 |
| GUI 日志队列限流 | 队列固定容量 5000，满时丢最旧普通日志、优先保留状态/错误等关键事件；每轮最多消费 300 条；日志框最多保留 5000 行 |
| Cookie JSON 字段校验 | `domain` 拒绝空白字符与 `/`；`path` 必须以 `/` 开头且不含制表符/换行，否则回落 `/`，防止注入额外列破坏 Netscape 结构 |
| Windows 文件名安全处理 | 新增 `_sanitize_filename`：去路径分隔符、替换 `<>:"/\|?*` 与控制字符、去尾部空格/点、规避 `CON/PRN/AUX/NUL/COM1-9/LPT1-9` 保留名；`_ensure_ext` 统一走该清洗 |
| URL 敏感参数脱敏 | 新增 `_redact_sensitive_text`：日志与日志框对 `token/access_token/auth/signature/key/password/credential` 等查询参数替换为 `REDACTED`，保留非敏感参数 |
| 控制台编码兜底 | 新增 `_ensure_console_utf8`：启动时把 stdout/stderr 切到 UTF-8（`errors="replace"`）。非中文/非 UTF-8 控制台（cp1252/cp437）打印中文帮助或报错时本来会 `UnicodeEncodeError` 直接崩掉，该问题由首个 v1.12.0 CI 运行的 `--help` 冒烟暴露，已修复 |
| CLI / GUI spec 重构 | 改用 `SPECPATH` 定位项目（不再依赖调用者 cwd）；移除 spec 内删除共享 `build/` 的副作用；保留防叠加的同名产物目录清理（改用 `DISTPATH`） |
| Portable 共享运行时 spec | 新增 `build_portable.spec`：CLI/GUI 两个 EXE 共用一个 `_internal` 运行时，依赖按目标路径去重 |
| FFmpeg 完整版 / 精简版 | 新增 `HLS_BUNDLE_FFMPEG` 开关（默认 `1` 内置）；完整版缺 `ffmpeg.exe`/`ffprobe.exe` 时构建硬失败，避免打出半成品包；Slim 版要求系统 PATH 同时存在 ffmpeg 与 ffprobe，或 `FFMPEG_LOCATION` |
| GitHub Actions 并行构建 | 拆成 `test` → `prepare-ffmpeg` → `build-cli` / `build-gui` / `build-portable-full` / `build-portable-slim` 四路并行 → `release`；依赖锁定在 `requirements-build.txt`，action 统一保留 Node 24 版本（`@v7` / `@v3`） |
| SHA256 发布校验 | `prepare-ffmpeg` 校验下载包 SHA256；`release` 校验恰好 4 个 zip 且解压非空，并生成 `SHA256SUMS.txt` |
| 构建及发布文档 | 新增 `BUILDING.md`、`requirements-build.txt`；同步 README、`doc/发布SOP.md`、`doc/代码地图.md`、`doc/迭代计划.md`；移除已废弃的 lite spec 与对应说明 |

## 验证

- `python -m py_compile hls_download.py gui.py tests/test_hls_download.py`：通过。
- `python -m pytest -q`：41 passed，1 skipped（Windows 本机，Python 3.13）。
- `PYTHONIOENCODING=cp1252 python hls_download.py --help`：修复前崩在 `UnicodeEncodeError`，修复后正常退出 0（对应 CI 上 CLI/Portable `--help` 冒烟失败的原因）。
- `yaml.safe_load` 解析 `.github/workflows/release.yml`：7 个 job、release job 依赖四个构建 job，结构正确。
- 本地实跑 PyInstaller（`HLS_BUNDLE_FFMPEG=0`，输出到临时目录后清理）：
  - `build_cli.spec`：1121 files / 35.5 MB，`_internal` 内无 ffmpeg，`hls_download.exe --help` 正常；
  - `build_portable.spec`：同时产出 `hls_download.exe` + `hls_download_gui.exe`，2048 files / 51.7 MB（共用一份 `_internal`，比两个独立包合计更小），无 ffmpeg；
  - `HLS_BUNDLE_FFMPEG=1` 且本地无 `ffmpeg*/bin` 时，spec 以 `Bundled build requested, but ffmpeg.exe/ffprobe.exe were not found.` 退出码 1 失败（不再静默打半成品包）。
- 完整版（内置 ffmpeg）产物、Windows 干净解压运行与 ZIP 体积仍由 GitHub Actions runner 验证（本地无 ffmpeg 目录，不做完整版构建）。

## 有意保留

- yt-dlp 使用完整 `collect_all("yt_dlp")`，不按猜测排除 extractor；体积裁剪需要先建立目标站点 extractor 回归集。
- UPX 保持关闭，降低杀软误报与运行时兼容风险。
- CLI / GUI 独立完整包继续保留，Portable 与 Portable Slim 作为新增发行物。
- ~~CLI 单条下载模式的控制台回显不做脱敏~~：已修复——`_run_single` 重试日志与交互模式失败输出均过 `_redact_sensitive_text`（与批量路径一致）。

---

## 第三轮审查修复（v1.12.1 之后）

对 v1.12.0→v1.12.1 全部改动（`8a33d14`…`2cde686`）做代码审查，发现并修复六处问题，已合入 `main`（`6957e34`）。

| # | 问题 | 修复 |
|---|------|------|
| 1 | **GUI 错误弹窗绕过脱敏**（重要）：`__error__` 分支里 `messagebox.showerror` 用未脱敏原文，同一字符串在日志框脱敏、弹窗明文，击穿 `_redact_sensitive_text` 的目的（弹窗常含 yt-dlp 报错内嵌的签名 URL） | 弹窗前先过 `_redact_sensitive_text`（`gui.py` `_poll_queue`） |
| 2 | **队列淘汰可能丢关键事件**：`_queue_put` / `_QueueLogHandler` 拥塞时盲取最旧一条丢弃，可能恰好是已排队未消费的 `__error__`/`__status__`；"critical" 只保护本次要塞入的消息 | `_queue_put` 重写为持 `_qlock` 原子「取出→按优先级淘汰（普通日志 > 进度 > 关键事件）→原序放回→插入」；队列里全是关键事件时普通消息放弃插入；`_QueueLogHandler` 改复用 `App._queue_put` |
| 3 | **大写 scheme 不脱敏**：`https?://` 正则区分大小写，`HTTP://EXAMPLE.COM/v?token=...` 原样进日志（yt-dlp 会回显用户输入的 URL） | 正则加 `re.IGNORECASE` |
| 4 | **tkinter 缺失时 UTF-8 兜底未生效**：`_ensure_console_utf8()` 在 `main()` 里，而 `import tkinter` 失败的中文 `SystemExit` 更早打印 | 调用提前到 `gui.py` 模块顶部 import tkinter 之前 |
| 5 | **CLI 批量控制台回显未脱敏**：`[{i}/{M}] 开始下载/下载失败` 两行直接打印带签名 token 的原始 URL | URL 与错误文本均过 `_redact_sensitive_text`；单条路径保持现状（见「有意保留」） |
| 6 | **staging 兜底扫描移入残片**：`requested_downloads` 缺失时兜底扫描把 staging 里所有文件移出，包括 `.part`/`.ytdl` 残片（会被改名落在输出目录） | 新增 `_looks_like_media_file()`，只认音视频扩展名（含 `.mpd`） |

### 验证

- `pytest -q`：49 passed / 1 skipped（原 41，净增 8：弹窗脱敏、队列淘汰语义 4 例、大写 scheme、批量日志脱敏、残片过滤）。
- `PYTHONIOENCODING=cp1252`：`hls_download.py --help` 退出 0；模拟无 tkinter 的中文报错正常打印。
- 代码地图行号重算（97 处引用更新）并脚本抽验函数范围。
- 新增 `tools/smoke_gui_error_redaction.py`：CI 无显示环境下直接驱动 `_poll_queue` 的 `__error__` 分支，断言弹窗 payload 脱敏（接入 `build-portable-full` 冒烟）。
- 新增 `tools/smoke_queue_stress.py`：队列淘汰高负载冒烟（见下）。

### 有意保留（本轮新增）

- 队列满且全是关键事件时，`critical=True` 的消息会挤掉最旧一条关键事件（保底不丢本次）；普通消息直接放弃插入。容量 5000 + 每 100ms 消费 300 条的配置下，「全是关键事件且持续拥塞」需单条下载内数百个未消费错误同时发生，实际不可达。
- ~~`_set_progress` 分片乱序完成时进度条回跳~~：已修复——改为「已见分片号集合」计数 / `fragment_count`，乱序下单调不回跳（v1.12.2 后追加，含 3 个单测）。

---

## 第四轮审查修复（v1.12.3 之后，随 v1.12.4 发布）

对 v1.12.3 之后代码做第四轮审查（含本地生成 AES-128 HLS 端到端实跑，以及 CLI 失败 / EOF / BOM 子进程探针），修复如下。

| # | 问题 | 修复 |
|---|------|------|
| 1 | **GUI 连续单条下载进度失真**：`_seen_fragments` 只在批量分支逐条 `_reset`，单条分支与 `_start()` 都不重置；实测第一次单条下载 200 分片跑完后，第二次 40 分片的下载第一帧即 `min(200,40)/40 = 100%`，进度条不再变化 | `_start()` 每次任务开始 `_set_progress({"_reset": True})`；单行输入也按「URL [文件名]」解析（文件名输入框优先于行内文件名） |
| 2 | **CLI 脱敏未覆盖 yt-dlp 自身输出**：CLI 未传 `logger`，yt-dlp 默认 screen logger 把 `[generic] Extracting URL: ...?token=SECRET123&sig=XYZ` 原样打到 stdout（单条与批量都有） | 新增 `_CliLogger` 挂到 `ydl_opts["logger"]`：debug/info/warning/error 一律先 `_redact_sensitive_text` + 去 ANSI 再输出；进度行限频 1s 整行输出（100% 必打），恢复原生 `\r` 进度条之外的等价观感 |
| 3 | **userinfo / fragment 未脱敏**：`https://user:pass@host/...`、代理口令（`http://alice:s3cret@127.0.0.1:7890`）、`#access_token=` 原样输出 | `_redact_sensitive_text` 重建 netloc（`REDACTED@host`）、fragment 走同一套敏感键过滤；`_redact_url`（历史/失败清单）同样遮 userinfo |
| 4 | **AES-128 HLS 被交给 ffmpeg 子进程，stderr 绕过 logger**：构建依赖没有 pycryptodomex，yt-dlp 对加密流回退 `FFmpegFD`，ffmpeg 自己把 `Input #0, hls, from 'http://...?token=...'` 打到 stderr（实测）；且 FFmpegFD 不产分片进度 → GUI 进度条不动、「停止」只在整条结束后生效 | `requirements-build.txt` 增加 `pycryptodomex==3.24.2`；实测挂上后走 `[hlsnative]` + `[FixupM3u8]` 原生解密，stdout/stderr 均无 token，分片进度与取消恢复生效 |
| 5 | **CLI 单条失败裸抛 traceback / 交互 EOF traceback**：`raise err` 打印 yt-dlp 内部栈；stdin 关闭时 `EOFError` 冒泡 | 打印 `错误：下载失败：<脱敏>` 后 `exit 1`（与批量一致、无 traceback）；交互模式 `input()` 捕获 `EOFError/KeyboardInterrupt` 优雅退出 |
| 6 | **UTF-8 BOM 静默失效**：带 BOM 的 `config.json` 整份被忽略（`json.load` 抛 BOM 异常被 `except ValueError` 吞掉）；cookies JSON 判错格式；批量文件首条 URL 带 `\ufeff` | `_load_config` / `_is_json_cookie_file` / `_convert_json_cookies` / `_read_batch_file` 统一改 `utf-8-sig` |
| 7 | **无 `socket_timeout`；重试次数隐性相乘**：默认 `None` 可无限阻塞（停止/关窗都失效）；`extractor_retries` 默认 3 与 `--retries` 相乘 | `SOCKET_TIMEOUT=20`、`FRAGMENT_RETRIES=3`、`extractor_retries=0`、`retries=0`（CLI 与 GUI 同步） |
| 8 | **健壮性小项**：`mkdtemp` 在 `try` 之外（失败不计历史、裸抛）；config 的 `cookies` 相对路径按 CWD 而非 `DATA_DIR`；`-o` 中的 `%(title)s` 被 yt-dlp 当模板展开；兜底扫描把 `.json`/`.m3u8`/`.mpd` 当成品；历史行 title/id 的换行/ANSI 注入 | 逐项修复（见代码与新增单测） |
| 9 | **CI 只在 tag/dispatch 跑测试** | 新增 `.github/workflows/test.yml`：push `main` / PR 触发 pytest（actions 仍为 Node24 版 `@v7`） |

### 验证

- `pytest -q`：72 passed / 1 skipped（原 53/1，净增 19：BOM 2 例、脱敏/userinfo/fragment 2 例、`_CliLogger` 2 例、历史行清洗 1 例、媒体后缀过滤 2 例、`%` 转义 1 例、mkdtemp 失败记历史 1 例、main ydl_opts 断言 1 例、单条失败 exit 1 1 例、config cookies 解析 1 例、交互 EOF 1 例、GUI 重置/单行解析 2 例、`_poll_queue` 异常重排 1 例、GUI ydl_opts 1 例）。
- 子进程实跑（本地回环静态服务 + ffmpeg 生成 AES-128 HLS，URL 带 `?token=SECRET123&sig=XYZ`）：
  - 单条成功：exit 0、输出为 `ftyp` mp4；stdout 仅 `token=REDACTED&sig=REDACTED`；装上 pycryptodomex 后 stderr 为空，日志出现 `[hlsnative] Total fragments` 与 `[FixupM3u8]`；
  - 单条 404：exit 1、无 Traceback、stdout/stderr 均无 token；
  - 批量 404：exit 1、stdout 全脱敏、失败清单记 `...?<redacted>`；
  - stdin 关闭进入交互模式：exit 0、输出「已退出。」、无 EOFError；
  - `-o "50%(title)s 100%"` → 落盘 `50%(title)s 100%.mp4`。
- `py_compile` 通过；`.github/workflows/test.yml` YAML 结构检查通过。

### 有意保留 / 已知残留（本轮）

- ~~若运行环境缺少 `Cryptodome`（例如不经 requirements-build.txt、直接拿源码在没装 pycryptodomex 的 Python 下跑），yt-dlp 仍会把加密流交给 ffmpeg 子进程，子进程 stderr 不经 logger、会原样打印带 token 的 URL~~：v1.12.5 已兜底——缺 Cryptodome 时 `_harden_external_fallback` 给 ffmpeg 加 `-loglevel quiet` 静默子进程输出，并新增源码运行依赖 `requirements.txt`（见下节）。
- ~~`tools/smoke_gui_error_redaction.py` 仍从仓库源码 import gui（只验证产物 exe 存在 + 单测同款断言），本轮未改 CI 冒烟结构。~~：v1.12.5 已改为运行产物里的真实 GUI exe 自检（见下节）。
- ~~`build_gui.spec` 仍无 CI 覆盖、三份 spec 共享逻辑仍为复制粘贴；`_redact_url(detail)` 遇到含 `?` 的错误文本会把其后截断（方向安全，不泄露）。~~：v1.12.5 已处理（见下节）。

---

## 第四轮残留项收尾（v1.12.4 之后，随 v1.12.5 发布）

| # | 原残留项 | 处理 |
|---|---------|------|
| 1 | 缺 `Cryptodome` 的源码环境：加密流回退 ffmpeg 子进程，子进程 stderr 原样打印带 token 的 URL | 新增 `_has_cryptodome()` / `_harden_external_fallback(ydl_opts)`：缺 Cryptodome 时给 `external_downloader_args["ffmpeg_i"]` 加 `-loglevel quiet`（幂等，保留既有参数），ffmpeg 子进程静默，失败只报 `ffmpeg exited with code N`（经脱敏 logger）；CLI 与 GUI 的 `ydl_opts` 都调用。新增 `requirements.txt`（`yt-dlp==2026.11.23` + `pycryptodomex==3.24.2`）作为源码运行依赖 |
| 2 | `tools/smoke_gui_error_redaction.py` 仍从源码 import gui | `gui.py` 新增无显示自检 `run_error_redaction_self_test()` 与 `--self-test-error-redaction <结果文件>` 入口（windowed exe 没有 stdout，结果写文件、退出码 0/1）；冒烟脚本改为运行产物目录里真实的 `hls_download_gui.exe` 自检并校验结果，验证的是打包产物本身 |
| 3 | `build_gui.spec` 无 CI 覆盖；三份 spec 共享逻辑复制粘贴 | 公共逻辑抽到 `tools/pyinstaller_build_common.py`（`prepare_ytdlp_path` / `bundle_ffmpeg_enabled` / `find_ffmpeg_binaries` / `remove_old_dist` / `collect_ytdlp` / `bundle_binaries` / `unique_entries`），三份 spec 只保留入口脚本、产物名、console 开关与 Analysis/EXE/COLLECT；`test.yml` 新增 `build-gui-spec` job（精简版构建 + `_internal/Cryptodome/Cipher` 断言 + 产物自检 + GUI 启动冒烟）；`release.yml` 三个构建 job 增加 `_internal/Cryptodome/Cipher` 存在性断言 |
| 4 | `_redact_url(detail)` 遇 `?` 把后续文字一起截断（方向安全但丢信息） | 新增 `_redact_url_in_text(text)`：只对文本里每个 URL 遮 userinfo/折叠查询串（保留尾随标点），其余文字原样保留；`_format_history_line` 的 detail 改用它，url 字段仍用 `_redact_url` |

### 验证

- `pytest -q`：89 passed / 1 skipped（原 72/1，净增 17：历史详情保留尾文 1、`_redact_url_in_text` 标点/userinfo 1、`_has_cryptodome` 1、`_harden_external_fallback` 幂等与保留既有参数 2、CLI/GUI opts 兜底 2、GUI 自检通过/检出未脱敏回归 2、`tests/test_build_common.py` 8）。
- 源码子进程实跑（`D:\dev\python`，无 pycryptodomex，本地 AES-128 HLS + `?token=SECRET123&sig=XYZ`）：
  - 成功：exit 0、输出 `ftyp` mp4；stderr 仅 yt-dlp 一行提示「…pycryptodomex is not available; extraction will be delegated to ffmpeg」，stdout/stderr 均无 token（修复前基线 stderr 有 `Input #0, hls, from 'http://…?token=SECRET123&sig=XYZ'`）；
  - 删掉 key 制造 ffmpeg 失败：exit 1，stderr 仅 `ERROR: ffmpeg exited with code …` 与 `错误：下载失败：…`，无 token、无 ffmpeg 原始 stderr；
  - 404：exit 1、无 token、无 Traceback。
- 本地 PyInstaller（`.venv_build`，PyInstaller 6.22.3，`HLS_BUNDLE_FFMPEG=0`，产物到临时目录后清理）：`build_gui.spec` / `build_portable.spec` / `build_cli.spec` 均 exit 0；`_internal/Cryptodome/Cipher` 存在、不含 `_internal/ffmpeg`；`tools/smoke_gui_error_redaction.py` 对 GUI 独立产物与 portable 产物均输出 `OK: messagebox payload redacted (...); dist exe ran (hls_download_gui.exe)`；portable 的 `hls_download.exe` 实跑 AES-128 流 exit 0、出现 `[hlsnative] Total fragments`、stderr 为空、stdout/stderr 无 token、输出 `ftyp`；`HLS_BUNDLE_FFMPEG=1` 且无 ffmpeg 目录时 spec 以 `Bundled build requested, but ffmpeg.exe/ffprobe.exe were not found.` 退出 1。
- 代码地图：137 处 hls_download/gui 行号引用重映射，49 个函数行范围与 AST 零失配、0 越界；新增 4 个函数行与第 8 节公共构建模块清单。

### 仍保留的边界

- 源码环境缺 `Cryptodome` 时仍走 ffmpeg 子进程（无分片进度、无中途取消、失败没有 ffmpeg 细节）；已用 `requirements.txt` 与 `-loglevel quiet` 兜底，发布包内置 `pycryptodomex` 不受影响。
- `--self-test-error-redaction` 是 GUI 入口内嵌的隐藏自检参数（不创建窗口、不弹真实对话框），仅冒烟脚本使用。
- 完整版（内置 ffmpeg）的 `build_cli.spec` / `build_portable.spec` 仍只在 release workflow 的 Windows runner 上验证。

---

## 第五轮残留项收尾（v1.12.5 之后，随 v1.12.6 发布）

处理 v1.12.5「仍保留的边界」三项：

| # | 原边界 | 处理 |
|---|--------|------|
| 1 | 源码缺 `pycryptodomex` 时加密流仍走 ffmpeg 子进程：用户不知道为何没有分片进度/取消，失败只有 `ffmpeg exited with code N` | 新增 `FFMPEG_FALLBACK_HINT` 常量与 `_fallback_error_hint(err)`：CLI `main()` 在 `_harden_external_fallback(ydl_opts)` 返回 True 时向 stderr 打印提示，GUI `_download` 同样 `log(h.FFMPEG_FALLBACK_HINT)` 到日志面板；缺 Cryptodome 且错误文本含 `ffmpeg exited with code` 时，失败信息追加「缺 pycryptodomex 时加密流回退 ffmpeg 且其输出被静默；安装 requirements.txt 可走原生解密并看到完整报错」后缀；`_run_batch` 失败日志、`_interactive_download` 失败打印、CLI 单条失败打印、GUI 单条失败日志均经过 `_fallback_error_hint`（发布包内置 pycryptodomex，以上均不触发） |
| 2 | GUI `--self-test-error-redaction` 隐藏自检参数只经冒烟脚本间接覆盖，`main()` 的 argv 分派无单测 | 新增 `test_gui_main_self_test_mode_writes_result_and_exit_code`（直接调 `gui.main()` 验成功/失败两种 argv 下结果文件与退出码）；扩充 `test_main_hardens_ffmpeg_fallback_when_cryptodome_missing` / `test_gui_download_hardens_ffmpeg_fallback_when_cryptodome_missing` 断言提示输出；新增 `test_fallback_error_hint_only_for_missing_cryptodome_ffmpeg_exit`、`test_gui_download_failure_log_includes_fallback_hint`；`test_gui_reports_cancelled_download` 过滤队列里的非 tuple 项（无 Cryptodome 环境下队列多出一条提示字符串） |
| 3 | 完整版（`HLS_BUNDLE_FFMPEG=1`）的 `build_cli.spec` / `build_portable.spec` 未在本地验证 | 本地按完整版流程验证（见下「验证」），spec 无需改动 |

### 验证

- `pytest -q`（`D:\dev\python`，无 pycryptodomex）：92 passed / 1 skipped（原 89 / 1，净增 3）。
- 源码子进程实跑（`D:\dev\python`，本地 AES-128 HLS，URL 带 `?token=SECRET123&sig=XYZ`）：
  - 成功：exit 0、输出 `index [index].mp4`、stdout/stderr 无 token；stderr 首行为 `FFMPEG_FALLBACK_HINT` 提示，次行为 yt-dlp 的「pycryptodomex is not available; extraction will be delegated to ffmpeg」；
  - 删掉 key 制造失败：exit 1、无 token；stderr 为 `ERROR: ffmpeg exited with code 3199971767` 与 `错误：下载失败：ERROR: ffmpeg exited with code 3199971767（缺 pycryptodomex 时加密流回退 ffmpeg 且其输出被静默；安装 requirements.txt 可走原生解密并看到完整报错）`。
- 完整版本地构建（`.venv_build`，PyInstaller 6.22.3，`HLS_BUNDLE_FFMPEG=1`；源码 + `ytdlp_lib` + 本地 ffmpeg 复制到 `%TEMP%` 的临时仓库副本，`ffmpeg-bundled/bin/` 放 `ffmpeg.exe`/`ffprobe.exe`，产物到临时目录，验证后全部清理）：
  - `build_cli.spec` 与 `build_portable.spec` 均 exit 0；产物含 `_internal/ffmpeg/bin/ffmpeg.exe`、`_internal/ffmpeg/bin/ffprobe.exe` 与 `_internal/Cryptodome/Cipher`；portable 目录为 `_internal/`（约 496 MB）+ `hls_download_gui.exe` + `hls_download.exe`；
  - `tools/smoke_gui_error_redaction.py` 对完整版 portable 输出 `OK: messagebox payload redacted (...); dist exe ran (hls_download_gui.exe)`；`hls_download.exe --help` 正常；
  - 完整版 `hls_download.exe` 在 `PATH=C:\Windows\System32;C:\Windows`（无 ffmpeg）下实跑本地 AES-128 HLS（带 token）：exit 0、日志有 `[hlsnative] Total fragments: 1` 与 `[FixupM3u8]`（内置 ffmpeg 生效）、输出 `index [index].mp4`、无 token、无回退提示（内置 pycryptodomex 生效）。
- 代码地图：146 处既有脚本行号引用按 `ccfa8e4` 与新工作区 diff 重映射，新增常量/函数行并更新说明；脚本行号引用共 150 处（全文 170 处引用）通过行界校验，54 个符号行范围与 AST 一致、0 失配。
- `.venv_build` 仅用于本地构建验证，未改动 `requirements.txt` / `requirements-build.txt` / spec / CI 配置。

---

## 第六轮复查修复（v1.12.6 之后，随 v1.12.7 发布）

对 `ccfa8e4..173b34e`（v1.12.6 三个提交）做复查，无 P0–P2，4 项 P3 全部修复：

| # | 问题 | 修复 |
|---|------|------|
| 1 | `_fallback_error_hint()` 不幂等：后缀不含 `ffmpeg exited with code`，同一文本被多层调用会叠加后缀 | 抽出 `FALLBACK_ERROR_SUFFIX` 常量；函数在 `text.endswith(FALLBACK_ERROR_SUFFIX)` 时原样返回，docstring 注明可重复调用 |
| 2 | `_harden_external_fallback()` 见到任意已有 `-loglevel`（如 `-loglevel error`）就不再注入 `quiet`，但新提示文案宣称「输出已静默」 | 无论原值如何，一律移除已有 `-loglevel <级别>` / `-loglevel=<级别>`（含末尾悬空选项），统一前置 `-loglevel quiet`，其余参数保持原序；重复调用结果不变 |
| 3 | 组合路径 / 真值路径单测缺口；测试文件末尾缺换行 | 新增 7 条单测：`-loglevel` 覆盖与幂等、`_fallback_error_hint` 幂等、CLI 单条失败 stderr 含提示与后缀、有 Cryptodome 时 CLI 不打提示且不改参数、`_run_batch` 失败日志带后缀、`_interactive_download` 失败打印带后缀、有 Cryptodome 时 GUI 不打提示；补文件末尾换行 |
| 4 | 审查记录数字漂移（写 53 个符号行、未说明 150 为脚本引用） | 上一节数字改为「脚本行号引用共 150 处（全文 170 处引用）」「54 个符号行」；代码地图行号按本次改动重映射（脚本引用 152 处、全文 172 处）并补 `FALLBACK_ERROR_SUFFIX` 行与 `_harden_external_fallback`/`_fallback_error_hint` 说明 |

### 验证

- `pytest -q`（`D:\dev\python`，无 pycryptodomex）：99 passed / 1 skipped（v1.12.6 为 92 / 1，净增 7）。
- `python -m py_compile hls_download.py gui.py tests/test_hls_download.py`：通过。
- 代码地图：54 个符号行与 AST 全部一致（含类行）、172 处引用 0 越界；`FFMPEG_FALLBACK_HINT`（66-71）与 `FALLBACK_ERROR_SUFFIX`（72-76）行范围人工核对；`_harden_external_fallback`（140-167）、`_fallback_error_hint`（170-181）与 AST 一致。
- 改动仅 `hls_download.py`（+23/−6 行）、`tests/test_hls_download.py`（+114/−1，含 7 条新测试与末尾换行）、文档与 `version_info.txt`；`gui.py`、spec、依赖锁、workflow 未改。

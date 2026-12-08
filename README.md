# TVBox Agent

一个面向 AI Coding Agent（Claude Code、Codex、Antigravity 等）的 **TVBox 空壳检索与后台下载工作区**。

与 [FongMi TV (FongMi/Release)](https://github.com/FongMi/Release)（Android）、[映匣 (jo32/tvbox-silicon)](https://github.com/jo32/tvbox-silicon)（macOS / Apple）等纯空壳客户端类似，本项目**不内置播放器，也不内置任何订阅源或媒体资源**；不同之处在于，它专为 Agent 工作流设计：用户自行在 Git 忽略的 `.local/` 目录配置 TVBox 生态通用的订阅或本地接口，Agent 进入仓库后按 [AGENTS.md](AGENTS.md) 检索候选、核验年份/集数/清晰度并抽样确认音视频内容，最后交由独立后台进程直连下载、校验与归档。

> **合规与定位说明**：本仓库仅提供空壳配置解析、通用接口协议适配与媒体下载校验工具，不提供、不内置、不分发也不推荐任何第三方订阅地址或受版权保护的媒体内容。请使用者自行准备合法合规的接口或本地媒体源，并遵守所在地区的法律法规。

---

## 兼容的订阅与配置格式

只要符合 TVBox 生态通用的配置规范，均可配置进本地 `.local/settings.json` 进行测试：

- **单仓 JSON**：包含 `sites` 数组的经典 TVBox 配置（支持常见 `//`、`/* */` 注释与尾逗号）。
- **多仓 JSON**：包含 `urls` 仓库索引的配置，自动递归展开并防止循环引用。
- **图片壳封装**：支持 `8位标识**Base64` 隐藏封装的 JSON 订阅。
- **本地文件与自定义覆盖**：支持本地 `.json` 配置路径，或通过 `site_overrides` 直接挂载自建采集接口 / T4 服务。

将任意订阅填入 `.local/settings.json` 后运行 `./tvbox sources`，即可查看 `summary.searchable_supported` 及每个站点的 `supported` / `adapter` 字段，快速确认哪些线路可由本工作区直接检索和下载。

---

## 快速开始与直连策略

运行环境只需要 **Python 3.9+**（纯标准库，零第三方依赖）、**FFmpeg** 和 **ffprobe**，适用于 macOS 与 Linux。

~~~sh
./tvbox init
./tvbox doctor
./tvbox sources
~~~

运行 `init` 后编辑 `.local/settings.json`（整个 `.local/` 目录由 Git 忽略，含订阅、缓存、抽样切片、任务日志和下载成品）：

- **默认不走代理**：`proxy`（订阅与接口请求）与 `media_proxy`（媒体探针与下载）默认均为 `"direct"`，即使系统开启全局代理或环境变量也会显式绕过，避免大流量媒体下载消耗代理流量。若某条订阅必须经代理拉取，可仅在该订阅条目中设置 `"proxy": "system"` 或代理 URL，同时保持 `media_proxy: "direct"`。
- **订阅缓存**：远程订阅默认缓存 600 秒（`download.cache_ttl`），加 `--refresh` 可强制刷新。

~~~json
{
  "subscriptions": {
    "my-box": "https://example.invalid/config.json"
  },
  "site_overrides": {
    "my-box/site-key": {
      "type": 1,
      "api": "https://example.invalid/api.php/provide/vod/",
      "headers": {"User-Agent": "okhttp/3.12.13"}
    }
  },
  "proxy": "direct",
  "media_proxy": "direct",
  "output": ".local/downloads",
  "download": {
    "workers": 8,
    "attempts": 5,
    "timeout": 20,
    "max_height": 0,
    "strip_ads": true,
    "notify": true
  }
}
~~~

---

## Agent 工作流（检索、核查、抽样与后台下载）

AI Agent 进入仓库后按 `AGENTS.md` 顺序调用 `./tvbox`（统一输出结构化 JSON）：

~~~sh
./tvbox search '剧名'
./tvbox show --site my-box/site-key --video 123
./tvbox probe --site my-box/site-key --video 123 --line 1
./tvbox sample --site my-box/site-key --video 123 --line 1 --episode 1
./tvbox plan --site my-box/site-key --video 123 --line 1 \
  --year 2001 --expected-episodes 40 --min-minutes 40 \
  --review '核对演员、版本与音轨语言，首中末集约 44 分钟'
./tvbox start 0123456789ab
~~~

- `show`：默认返回紧凑的线路汇总（总集数、编号范围、缺集/重复集、首尾标签），加 `--full` 查看完整分集列表。
- `probe`：默认抽查首、中、末集（支持 AES-128 加密 HLS 与 `#EXT-X-MAP`、尾部 `moov` MP4 远端探测），并标出 `#EXT-X-DISCONTINUITY` 之间分辨率或帧率与正片不同的短段。下载默认按 `download.strip_ads: true` 剔除疑似中插广告（首尾分段保留，AES-128 分片保留原清单 IV 与密钥切换）；遇正片内合法编码切换时，可用 `plan --keep-ads` 保留原清单。
- `sample`：仅截取单集数秒片段生成 `frame.jpg` 与 12 秒 `audio.mp3`，供多模态 Agent 直接看图听音，确认画质、硬字幕与配音语种。
- `start` / `retry` / `stop` / `verify`：启动脱离对话会话的独立后台进程，支持同盘零拷贝硬链接发布、断点续传、HLS 分片复用、按运行实例安全停止（`stopping` → `stopped`）以及 SHA-256 逐集核验。

---

## 三层人机协同监控（无需反复轮询 CLI）

1. **零打扰桌面通知（默认开启）**：macOS 下任务全部完成或异常结束时自动发送系统通知（可通过 `download.notify: false` 关闭）。
2. **本地 Web 控制台（推荐）**：基于 Python 标准库与 SSE 实时推送，仅绑定本机回环地址并校验 `Host` / `Origin`；支持单集状态矩阵、实时速率/ETA、运行日志查看，以及停止/重试/校验/打开目录操作：

~~~sh
./tvbox ui --daemon --open   # 后台启动并打开浏览器（默认 http://127.0.0.1:8765）
./tvbox ui --status          # 查看控制台状态与地址
./tvbox ui --stop            # 停止后台控制台
~~~

3. **终端实时进度条**：适合在当前终端窗口顺手盯盘：

~~~sh
./tvbox watch                # 自动追踪当前进行中或最新任务
./tvbox watch 0123456789ab   # 追踪指定任务
~~~

---

## 协议支持范围与取舍说明

当前仅以纯 Python 标准库内置支持无需人工交互或专有二进制运行时的点播（VOD）接口：

- **标准采集与 T4**：`type: 0` XML、`type: 1` JSON（MacCMS 采集格式）、`type: 4` HTTP（T4 搜索与解析），以及可本地解码的 `csp_T4` / `csp_T4Guard`。
- **部分直连影视协议适配器**（协议实现参考开源社区并采用纯标准库重写）：`csp_WenCai` / `csp_JpysGuard`、`csp_AppRJ` / `csp_AppTTGuard`、`csp_Bttwoo` / `csp_BttwooGuard`。

以下类型**有意不内置支持**（仍会在 `sources` 中列出，需要时可通过 `site_overrides` 映射到用户自备的本地 HTTP / T4 桥接服务）：

- **反爬 / PoW / 人机校验站点**：含 WAF 质询、Proof-of-Work 或图形验证码的站点（不做反爬绕过）。
- **需网盘登录态的线路**：依赖个人网盘账号 Cookie 与鉴权授权的解析线路。
- **依赖专有运行时的爬虫**：必须依赖 Android JAR 字节码或完整浏览器 DOM 运行时的站点。
- **非点播类源**：直播流、体育赛事回放、有声书、音乐、磁力/P2P 等与点播归档无关的来源。

---

## 验证与许可

~~~sh
python3 -B -m unittest discover -s tests -v
~~~

本项目以 **GPL-3.0** 协议开源（见 [LICENSE](LICENSE)）；T4 扩展解码与部分协议适配规格参考自开源社区（如映匣 `tvbox-silicon` 系列实现）。

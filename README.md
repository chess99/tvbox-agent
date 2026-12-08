# TVBox Agent

一个给 Agent 使用的 TVBox 下载工作区。Agent 负责检索版本、比对线路、抽查音视频样本并审核集数与时长；后台任务负责直连取流、HLS 中插广告剔除、断点续传、分片重试与成品校验。只需要 Python 3.9+、FFmpeg 和 ffprobe，适用于 macOS 和 Linux。

## 配置与直连策略

运行以下命令建立本地配置，然后编辑 `.local/settings.json`。整个 `.local/` 目录由 Git 忽略。

~~~sh
./tvbox init
./tvbox doctor
./tvbox sources
~~~

- **默认不走代理**：`proxy`（订阅与接口请求）和 `media_proxy`（媒体探针与下载）默认都是 `"direct"`，即使系统开启了全局 HTTP/SOCKS 代理或环境变量也会显式绕过，避免下载视频消耗代理流量。若某条订阅地址必须经代理访问，可仅在该订阅条目中设置 `"proxy": "system"` 或具体代理 URL，而保持 `media_proxy: "direct"`。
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

## 搜索、核查、抽样与启动

~~~sh
./tvbox search '剧名'
./tvbox show --site my-box/site-key --video 123
./tvbox probe --site my-box/site-key --video 123 --line 1
./tvbox sample --site my-box/site-key --video 123 --line 1 --episode 1
./tvbox plan --site my-box/site-key --video 123 --line 1 \
  --year 2001 --expected-episodes 40 --min-minutes 40 \
  --review '核对演员、版本与国语配音，首中末集约 44 分钟'
./tvbox start 0123456789ab
~~~

- `show` 默认输出精简的线路汇总（集数、范围、缺集/重复集、首尾标签），加 `--full` 查看完整分集列表。
- `probe` 默认抽查首、中、末集（支持 AES-128 加密 HLS 与 `#EXT-X-MAP`），并标出 `#EXT-X-DISCONTINUITY` 之间分辨率或帧率不同的短段。下载默认按 `download.strip_ads: true` 剔除疑似中插广告，首尾分段保留。遇到正片内分辨率切换时，可用 `plan --keep-ads` 保留原清单。AES-128 分片在剪辑和抽样时继续使用原清单的解密参数。
- `sample` 只下载单集前段数个分片（或文件头），生成 `frame.jpg` 和 12 秒 `audio.mp3`，方便 Agent 用多模态能力直接确认画质、水印及国/粤语配音。
- `start` 启动脱离终端会话的后台任务。`jobs` 和 `status` 默认返回紧凑进度（含速度、百分比与 ETA），`status --full` 查看全部单集记录。`stop` 请求后台任务在安全点停止，`retry` 恢复，`verify --hash` 复算 SHA-256。

## 三层人机协同监控（无需反复轮询 CLI）

1. **零打扰桌面通知（默认开启）**：macOS 下任务全部完成或异常结束时自动发送系统通知（可通过 `download.notify: false` 关闭）。
2. **本地 Web 控制台（推荐）**：基于 Python 标准库与 SSE 实时推送，支持单集矩阵、实时速率/ETA、日志查看以及停止/重试/校验/打开目录操作：

~~~sh
./tvbox ui --daemon --open   # 后台启动并打开浏览器（默认 http://127.0.0.1:8765）
./tvbox ui --status          # 查看控制台状态与地址
./tvbox ui --stop            # 停止后台控制台
~~~

3. **终端实时进度条**：适合就在命令行窗口里顺手盯一会儿当前任务：

~~~sh
./tvbox watch                # 自动追踪当前进行中或最新任务
./tvbox watch 0123456789ab   # 追踪指定任务
~~~

## 站点支持范围与取舍说明

当前纯标准库内置支持以下无需人工交互或专有二进制运行时的 VOD 协议：

- **标准采集与 T4**：type 0 XML、type 1 JSON、type 4 HTTP（T4 搜索与解析）、以及可本地解码的 `csp_T4` / `csp_T4Guard`。
- **主流直连影视站点适配器**（协议规范参考自映匣 `tvbox-silicon-2026` 并采用纯标准库重写，项目遵循 GPL-3.0）：
  - `csp_WenCai` / `csp_JpysGuard`（文才匿名签名 API）
  - `csp_AppRJ` / `csp_AppTTGuard`（热播 v3 接口）
  - `csp_Bttwoo` / `csp_BttwooGuard`（比特 HTML + HMAC 播放签名）

以下类型**有意不内置支持**（仍会出现在 `sources` 列表中，可通过 `site_overrides` 映射到外部本地 HTTP 桥接）：

- **反爬/PoW/WAF 站点**（如 `厂长` SafeLine WAF、`立播` PoW+验证码）：不绕过人机校验与反爬机制。
- **需网盘登录态的线路**（如 `玩偶`/`盘搜`/`优汐`/`抠搜` 等夸克/UC/阿里/115 网盘）：涉及账号 Cookie 与授权，由用户按需自行接入。
- **依赖安卓 JAR / 外部 JS 引擎且不稳定或低价值的站点**（直播/看球/听书/音乐/教育/B站/磁力及风控严重的加密 App 接口）。

## 验证

~~~sh
python3 -B -m unittest discover -s tests -v
~~~

# TVBox Agent

一个给 Agent 使用的 TVBox 下载工作区。Agent 查版本、比线路、审核集数和时长，后台任务负责取流、重试、续传和校验。项目只需要 Python 3.9+、FFmpeg 和 ffprobe，适用于 macOS 和 Linux。

## 配置

运行以下命令建立本地配置，然后编辑 .local/settings.json。把 subscriptions 中的示例改成自己的订阅 URL 或本地配置路径。相对订阅路径以配置文件所在目录为准，默认成品在 .local/downloads。整个 .local/ 目录由 Git 忽略。

~~~sh
./tvbox init
./tvbox doctor
./tvbox sources
~~~

subscriptions 的值可以是 URL、文件路径或带 url 和 headers 的对象。headers 敏感数据只写本地文件。在 site_overrides 里，可以用完整站点键将某条站点映射到自己已有的 HTTP 采集接口。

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
  "output": ".local/downloads",
  "download": {"workers": 4, "attempts": 5, "timeout": 20, "max_height": 0}
}
~~~

## 搜索、审核、启动

下面的站点键、剧集 ID、年份和集数是示例。search 可用多个 --site 限定范围。

~~~sh
./tvbox search '剧名' --site my-box/site-key
./tvbox show --site my-box/site-key --video 123
./tvbox probe --site my-box/site-key --video 123 --line 1
./tvbox plan --site my-box/site-key --video 123 --line 1 \
  --year 2017 --expected-episodes 52 --min-minutes 40 \
  --review '核对演员与版本，首中末集约 43 分钟且能读取后段音视频'
./tvbox start 0123456789ab
~~~

show 输出线路和集号。probe 默认抽查首、中、末，也可以重复加 --episode。HLS 输出清单时长、分片数和靠后分片的实际音视频信息。HTTP 直链检查响应和文件头，实际时长和分辨率以成品验收为准。min-minutes 是人工设定的审核下限，建议结合正片发行资料和样本。plan 会核对整条线路的集号，即使 --episodes 只选择其中几集。已识别的预告、花絮和番外会跳过。集名有歧义时，先换可明确编号的线路。

start 接收 plan 返回的真实 ID，启动脱离终端会话的后台进程。关闭 Agent 聊天不会终止正常运行的任务。系统关机或进程异常退出后，重新运行 retry。退出时未完成的分片或文件留在任务目录供恢复。

~~~sh
./tvbox jobs
./tvbox status 0123456789ab
./tvbox retry 0123456789ab
./tvbox verify 0123456789ab --hash
~~~

成品按中文标题与年份建目录，剧集文件用 S01E01 格式。可以在 plan 里用 --output 指定父目录。任务不覆盖同名文件。verify 默认复查文件数量和大小，--hash 复算 SHA-256。状态、日志和临时分片位于 .local/jobs。后台在写入成品前核对时长和音视频流，并抽查片尾解码。

## 支持范围和下载器选择

- 订阅支持 TVBox JSON、常见注释和尾逗号、图片封装 Base64，以及 urls 多仓配置。支持 type 0 XML、type 1 JSON、返回直链的 type 4 HTTP，以及可解析 ext 的 csp_T4/csp_T4Guard 采集站点。
- 搜索和下载覆盖上述实际可访问的站点。其它 JAR、JS、Python 爬虫会出现在 sources 中，可用本地 HTTP 接口映射接入。网盘登录、网页二次解析、独立外挂 HLS 音轨和 DRM 线路需要对应的访问入口或运行时。
- 直链按 HTTP 校验标识续传，服务器不支持安全续传时从头获取。HLS 独立保存分片并重试，复用同一清单已完整下载的分片。链接过期时重新解析，清单地址变更后按新清单下载。媒体封装由 FFmpeg 完成，检测由 ffprobe 完成。
- aria2 适合稳定的大文件直链，尤其有镜像或多连接需求的场景。TVBox 的 HLS 需要理解清单、分片和失效链接，因此这个版本使用内置下载任务，直链与 HLS 共用重试、状态记录和验收。使用者只需管理一套任务。
- T4Guard 解码的通用数据表来自映匣 Yingxia 的 _fty.js，项目和该适配代码使用 GPL-3.0。公开分支可查阅原实现。[映匣适配源码](https://github.com/lover520f/tvbox-silicon-2026/blob/main/Sources/TVCore/ScriptAssets/sites/_fty.js)

## 验证

~~~sh
python3 -B -m unittest discover -s tests -v
~~~

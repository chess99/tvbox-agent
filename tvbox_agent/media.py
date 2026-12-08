"""HLS 分片、HTTP 文件续传和实际媒体验证。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import hashlib
from http.client import IncompleteRead
import json
import re
import shutil
import subprocess
import tempfile
from urllib.parse import urljoin, urlsplit

from .common import Error, public_headers, read_json, url_http, write_json

ATTR = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')
CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+|\*)")
LOCAL_PROTOCOLS = "file,crypto,data"


def attributes(line):
    return {k: v.strip('"') for k, v in ATTR.findall(line.partition(":")[2])}


def media_headers(root, target, headers):
    a, b = urlsplit(root), urlsplit(target)
    if (a.scheme, a.hostname, a.port) == (b.scheme, b.hostname, b.port):
        return dict(headers)
    return public_headers(headers)


@dataclass
class Part:
    url: str
    name: str
    byte_range: tuple | None = None


@dataclass
class Playlist:
    content: str
    parts: list
    segments: list
    duration: float
    advertised: str


def make_playlist(text, url, advertised):
    if "#EXT-X-ENDLIST" not in text:
        raise Error("HLS 清单没有结束标记，无法作为完整点播归档")
    parts, segments, output = [], [], []
    ranges = {}
    length, pending = None, None

    def add(address, span=None, fallback="ts"):
        address = url_http(urljoin(url, address))
        digest = hashlib.sha256(f"{address}\n{span}".encode()).hexdigest()[:16]
        extension = re.search(r"\.([a-z0-9]{1,6})$", urlsplit(address).path, re.I)
        suffix = extension[1] if extension else fallback
        result = Part(address, f"{digest}.{suffix}", span)
        parts.append(result)
        return result

    def span(value, address):
        info = value.split("@", 1)
        count = int(info[0])
        absolute = urljoin(url, address)
        if len(info) == 1 and absolute not in ranges:
            raise Error("HLS 字节范围缺少可推导的起始位置")
        start = int(info[1]) if len(info) == 2 else ranges[absolute]
        if count < 1 or start < 0:
            raise Error("HLS 字节范围无效")
        ranges[absolute] = start + count
        return start, start + count - 1

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            length = float(line.split(":", 1)[1].split(",")[0])
        elif line.startswith("#EXT-X-BYTERANGE:"):
            pending = line.partition(":")[2]
            continue
        elif line.startswith(("#EXT-X-KEY:", "#EXT-X-MAP:")):
            fields = attributes(line)
            if line.startswith("#EXT-X-KEY:") and fields.get("METHOD") == "NONE":
                output.append(line)
                continue
            if line.startswith("#EXT-X-KEY:") and (
                fields.get("METHOD") != "AES-128"
                or fields.get("KEYFORMAT", "identity") != "identity"
            ):
                raise Error("HLS 使用当前工具不支持的加密方式")
            address = fields.get("URI")
            if not address:
                raise Error("HLS 初始化段或密钥缺少地址")
            part = add(
                address,
                span(fields["BYTERANGE"], address) if "BYTERANGE" in fields else None,
                "key" if line.startswith("#EXT-X-KEY:") else "mp4",
            )
            fields["URI"] = part.name
            fields.pop("BYTERANGE", None)
            output.append(
                line.partition(":")[0]
                + ":"
                + ",".join(
                    f'{k}="{v}"'
                    if k in {"URI", "KEYFORMAT", "KEYFORMATVERSIONS"}
                    else f"{k}={v}"
                    for k, v in fields.items()
                )
            )
            continue
        elif "URI=" in line and line.startswith("#"):
            raise Error("HLS 含当前工具无法离线处理的外部轨道或地址")
        elif not line.startswith("#"):
            if length is None or length <= 0:
                raise Error("HLS 分片缺少正的时长")
            segment = add(line, span(pending, line) if pending else None)
            segments.append((segment, length))
            output.append(segment.name)
            length, pending = None, None
            continue
        output.append(line)
    if not segments:
        raise Error("HLS 清单没有视频分片")
    return Playlist(
        "\n".join(output) + "\n",
        list({p.name: p for p in parts}.values()),
        segments,
        sum(d for _, d in segments),
        advertised,
    )


def hls(http, address, headers, max_height=0):
    advertised = ""
    root = address
    for _ in range(5):
        address, data = http.get(address, media_headers(root, address, headers))
        text = data.decode("utf-8-sig", errors="replace").strip()
        if not text.startswith("#EXTM3U"):
            raise Error("线路没有返回 HLS 播放清单")
        variants = []
        names = [line.strip() for line in text.splitlines() if line.strip()]
        for index, line in enumerate(names[:-1]):
            if line.startswith("#EXT-X-STREAM-INF:") and not names[
                index + 1
            ].startswith("#"):
                attr = attributes(line)
                dim = attr.get("RESOLUTION", "")
                height = int(dim.split("x")[-1]) if re.fullmatch(r"\d+x\d+", dim) else 0
                variants.append(
                    (
                        height,
                        int(attr.get("BANDWIDTH", "0")),
                        dim,
                        names[index + 1],
                        attr,
                    )
                )
        if not variants:
            return make_playlist(text, address, advertised)
        eligible = [v for v in variants if not max_height or v[0] <= max_height]
        if not eligible:
            raise Error(f"没有标注为 {max_height}p 或更低的 HLS 档位")
        _, _, advertised, relative, chosen = max(eligible, key=lambda v: v[:2])
        audio = chosen.get("AUDIO")
        if audio and any(
            line.startswith("#EXT-X-MEDIA:")
            and attributes(line).get("GROUP-ID") == audio
            and "URI" in attributes(line)
            for line in names
        ):
            raise Error("此 HLS 档位使用独立外部音轨")
        address = urljoin(address, relative)
    raise Error("HLS 主清单嵌套过深")


def is_hls(url):
    return urlsplit(url).path.lower().endswith(".m3u8")


def run_media(args):
    try:
        result = subprocess.run(args, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        raise Error(f"请安装 {args[0]}") from None
    if result.returncode:
        raise Error(f"{args[0]} 执行失败: {result.stderr.strip()[-1000:]}")
    return result.stdout


def probe(path):
    reply = run_media(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration,size:stream=codec_type,codec_name,width,height:stream_tags=language,title",
            "-of",
            "json",
            str(path),
        ]
    )
    return json.loads(reply)


def validate(path, expected, minimum, max_height=0):
    info = probe(path)
    streams = {s["codec_type"] for s in info.get("streams", [])}
    try:
        duration = float(info["format"]["duration"])
    except (KeyError, ValueError):
        raise Error("无法从成品读取时长") from None
    if not {"video", "audio"} <= streams:
        raise Error("成品缺少视频轨或音轨")
    if duration < minimum:
        raise Error(f"成品 {duration:.1f} 秒，低于审核下限 {minimum:.1f} 秒")
    if expected and abs(duration - expected) > max(3, min(15, expected * 0.004)):
        raise Error(f"成品 {duration:.1f} 秒与 HLS 清单 {expected:.1f} 秒不符")
    if max_height and any(s.get("height", 0) > max_height for s in info["streams"]):
        raise Error(f"成品分辨率超过 {max_height}p")
    return info


def inspect_hls(http, address, headers, max_height=0):
    playlist = hls(http, address, headers, max_height)
    elapsed = 0
    target = playlist.duration * 0.90
    for part, duration in playlist.segments:
        if elapsed + duration >= target:
            break
        elapsed += duration
    out = {
        "duration_seconds": round(playlist.duration, 3),
        "segments": len(playlist.segments),
        "advertised_resolution": playlist.advertised,
        "sample_offset_seconds": round(elapsed, 3),
    }
    if "#EXT-X-KEY:" in playlist.content or "#EXT-X-MAP:" in playlist.content:
        out["sample"] = "此分片需合并密钥或初始化段后才能探测"
        return out
    scoped = media_headers(address, part.url, headers)
    start, end = part.byte_range or (0, 499999)
    scoped["Range"] = f"bytes={start}-{min(end, start + 499999)}"

    def fetch():
        with http.open(part.url, scoped) as response:
            if part.byte_range and response.status != 206:
                raise Error("站点未返回点播分片的指定范围")
            return response.read(500000)

    try:
        data = http.retry(part.url, fetch)
        with tempfile.NamedTemporaryFile(suffix=".ts") as scratch:
            scratch.write(data)
            scratch.flush()
            out["sample_streams"] = probe(scratch.name).get("streams", [])
    except Error as exc:
        out["sample_error"] = str(exc)
    return out


def inspect_file(http, address, headers):
    def fetch():
        size = 512 * 1024
        with http.open(
            address, {**headers, "Range": f"bytes=0-{size - 1}"}
        ) as response:
            declared = response.headers.get("Content-Length")
            span = CONTENT_RANGE.fullmatch(response.headers.get("Content-Range", ""))
            total = (
                int(span[3])
                if span and span[3] != "*"
                else int(declared)
                if declared and response.status == 200
                else None
            )
            kind = response.headers.get("Content-Type", "")
            return response.read(size), total, kind, response.status == 206

    data, length, kind, ranged = http.retry(address, fetch)
    if (
        not data
        or "text/html" in kind
        or data.lstrip().startswith((b"<!DOCTYPE", b"<html"))
    ):
        raise Error("下载地址没有返回媒体文件")
    result = {"media": "HTTP 文件", "size_bytes": length, "range": ranged}
    with tempfile.NamedTemporaryFile() as scratch:
        scratch.write(data)
        scratch.flush()
        try:
            info = probe(scratch.name)
            result["sample_streams"] = info.get("streams", [])
            if info.get("format", {}).get("duration"):
                result["sample_duration_seconds"] = float(info["format"]["duration"])
        except Error:
            result["sample"] = "文件头不足以判断音视频信息，成品验收时再核验"
    return result


def fetch_part(http, root, part, headers, directory):
    path = directory / part.name
    if path.is_file() and path.stat().st_size > 0:
        return
    temp = path.with_suffix(path.suffix + ".part")
    scoped = media_headers(root, part.url, headers)
    if part.byte_range:
        start, end = part.byte_range
        scoped["Range"] = f"bytes={start}-{end}"

    def copy():
        with http.open(part.url, scoped) as response:
            if "text/html" in response.headers.get("Content-Type", ""):
                raise Error("分片链接返回网页")
            declared = response.headers.get("Content-Length")
            length = int(declared) if declared else None
            if part.byte_range:
                span = CONTENT_RANGE.fullmatch(
                    response.headers.get("Content-Range", "")
                )
                if (
                    response.status != 206
                    or not span
                    or tuple(map(int, span.group(1, 2))) != part.byte_range
                ):
                    raise Error("服务器没有返回所需的分片字节范围")
                length = end - start + 1
            with temp.open("wb") as output:
                shutil.copyfileobj(response, output, 256 * 1024)
            actual = temp.stat().st_size
            if not actual or length is not None and actual != length:
                raise IncompleteRead(b"", (length or 1) - actual)
        temp.replace(path)

    http.retry(part.url, copy)


def download_hls(
    http,
    address,
    headers,
    directory,
    workers,
    minimum,
    max_height=0,
    progress=lambda **kw: None,
):
    playlist = hls(http, address, headers, max_height)
    if playlist.duration < minimum:
        raise Error(
            f"HLS 清单只有 {playlist.duration:.1f} 秒，低于审核下限 {minimum:.1f} 秒"
        )
    (directory / "index.m3u8").write_text(playlist.content, encoding="utf-8")
    total = len(playlist.parts)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        tasks = [
            pool.submit(fetch_part, http, address, part, headers, directory)
            for part in playlist.parts
        ]
        try:
            for count, task in enumerate(as_completed(tasks), 1):
                task.result()
                if count % 10 == 0 or count == total:
                    progress(parts=count, total_parts=total)
        except BaseException:
            for task in tasks:
                task.cancel()
            raise
    output = directory / "video.mp4"
    run_media(
        [
            "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-v",
            "error",
            "-y",
            "-protocol_whitelist",
            LOCAL_PROTOCOLS,
            "-i",
            str(directory / "index.m3u8"),
            "-map",
            "0:v",
            "-map",
            "0:a",
            "-map",
            "0:s?",
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(output),
        ]
    )
    media = validate(output, playlist.duration, minimum, max_height)
    return output, media


def download_file(
    http, address, headers, directory, minimum, max_height=0, progress=lambda **kw: None
):
    partial = directory / "media.part"
    state = directory / "file-resume.json"
    identity = hashlib.sha256(address.encode()).hexdigest()

    def fetch():
        previous = read_json(state) if state.exists() else {}
        offset = partial.stat().st_size if partial.exists() else 0
        scoped = dict(headers)
        if previous.get("identity") != identity or not previous.get("validator"):
            offset = 0
        if offset:
            scoped.update(
                Range=f"bytes={offset}-", **{"If-Range": previous["validator"]}
            )
        with http.open(address, scoped) as response:
            declared = response.headers.get("Content-Length")
            length = int(declared) if declared else None
            total = length
            if response.status == 206:
                span = CONTENT_RANGE.fullmatch(
                    response.headers.get("Content-Range", "")
                )
                if not span or not offset or int(span[1]) != offset or span[3] == "*":
                    raise Error("服务器没有返回可安全续传的文件范围")
                total = int(span[3])
                if previous.get("total") is not None and previous["total"] != total:
                    raise Error("下载期间源文件长度改变")
                if int(span[2]) + 1 != total:
                    raise Error("服务器只返回了部分文件尾段")
            elif response.status == 200:
                offset = 0
            if "text/html" in response.headers.get("Content-Type", ""):
                raise Error("下载地址返回网页")
            etag = response.headers.get("ETag", "")
            validator = (
                etag
                if etag and not etag.startswith("W/")
                else response.headers.get("Last-Modified")
            )
            if offset and validator != previous["validator"]:
                raise Error("下载期间源文件的校验标识改变")
            if not offset:
                partial.unlink(missing_ok=True)
            write_json(
                state, {"identity": identity, "validator": validator, "total": total}
            )
            with partial.open("ab" if offset else "wb") as output:
                while True:
                    data = response.read(1024 * 1024)
                    if not data:
                        break
                    output.write(data)
                    offset += len(data)
                    if offset % (64 * 1024 * 1024) < len(data):
                        progress(bytes=offset, total_bytes=total)
            if total is not None and partial.stat().st_size != total:
                raise IncompleteRead(b"", total - partial.stat().st_size)

    saved = read_json(state) if state.exists() else {}
    if not (
        partial.exists()
        and saved.get("identity") == identity
        and saved.get("total") == partial.stat().st_size
    ):
        http.retry(address, fetch)
    media = validate(partial, None, minimum, max_height)
    suffix = urlsplit(address).path.rpartition(".")[2].lower()
    if suffix not in {"mp4", "mkv", "webm", "ts", "mov", "avi", "m4v"}:
        # 根据容器而非默认扩展名辨识无扩展名直链。
        name = run_media(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=format_name",
                "-of",
                "default=nw=1:nk=1",
                str(partial),
            ]
        ).strip()
        suffix = (
            "mkv"
            if "matroska" in name
            else "mp4"
            if "mp4" in name
            else "ts"
            if "mpegts" in name
            else ""
        )
        if not suffix:
            raise Error("无法确定直链文件扩展名")
    return partial, media, suffix

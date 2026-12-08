"""HLS 分片、广告片段剔除、HTTP 文件续传和实际媒体验证。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
import hashlib
from http.client import IncompleteRead
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from urllib.parse import urljoin, urlsplit

from .common import Error, public_headers, read_json, url_http, write_json

ATTR = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')
CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+|\*)")
LOCAL_PROTOCOLS = "file,crypto,data"
HEADER_TAGS = (
    "#EXTM3U",
    "#EXT-X-VERSION:",
    "#EXT-X-TARGETDURATION:",
    "#EXT-X-MEDIA-SEQUENCE:",
    "#EXT-X-PLAYLIST-TYPE:",
    "#EXT-X-INDEPENDENT-SEGMENTS",
    "#EXT-X-ALLOW-CACHE:",
    "#EXT-X-START:",
)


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
class Section:
    index: int
    segments: list[tuple[Part, float]]
    duration: float
    lines: list[str]
    key_line: str | None = None
    map_line: str | None = None
    start_offset: float = 0.0
    part_names: set[str] = field(default_factory=set)


@dataclass
class Playlist:
    content: str
    parts: list
    segments: list
    duration: float
    advertised: str
    header_lines: list[str] = field(default_factory=list)
    sections: list[Section] = field(default_factory=list)
    parts_by_name: dict[str, Part] = field(default_factory=dict)
    discontinuities: int = 0

    def render(self, exclude_sections=frozenset()):
        kept = [s for s in self.sections if s.index not in exclude_sections]
        if not kept:
            raise Error("剔除片段后 HLS 清单没有剩余视频分片")
        lines = list(self.header_lines)
        used_names = set()
        active_key = None
        active_map = None
        for idx, section in enumerate(kept):
            if idx > 0:
                lines.append("#EXT-X-DISCONTINUITY")
            has_key = any(l.startswith("#EXT-X-KEY:") for l in section.lines)
            has_map = any(l.startswith("#EXT-X-MAP:") for l in section.lines)
            if section.key_line and section.key_line != active_key and not has_key:
                lines.append(section.key_line)
                active_key = section.key_line
            if section.map_line and section.map_line != active_map and not has_map:
                lines.append(section.map_line)
                active_map = section.map_line
            for line in section.lines:
                if line.startswith("#EXT-X-KEY:"):
                    active_key = line
                elif line.startswith("#EXT-X-MAP:"):
                    active_map = line
                lines.append(line)
            used_names.update(section.part_names)
        lines.append("#EXT-X-ENDLIST")
        parts = [
            self.parts_by_name[name]
            for name in self.parts_by_name
            if name in used_names
        ]
        duration = sum(s.duration for s in kept)
        return "\n".join(lines) + "\n", parts, duration


def _line_part_names(line):
    fields = attributes(line)
    uri = fields.get("URI")
    return {uri} if uri else set()


def make_playlist(text, url, advertised):
    if "#EXT-X-ENDLIST" not in text:
        raise Error("HLS 清单没有结束标记，无法作为完整点播归档")
    parts_by_name: dict[str, Part] = {}
    segments: list[tuple[Part, float]] = []
    header_lines: list[str] = []
    sections: list[Section] = []

    ranges = {}
    length, pending = None, None
    active_key, active_map = None, None
    sec_lines: list[str] = []
    sec_segments: list[tuple[Part, float]] = []
    sec_part_names: set[str] = set()
    sec_key, sec_map = None, None
    elapsed = 0.0
    discontinuities = 0

    def add(address, span=None, fallback="ts"):
        address = url_http(urljoin(url, address))
        digest = hashlib.sha256(f"{address}\n{span}".encode()).hexdigest()[:16]
        extension = re.search(r"\.([a-z0-9]{1,6})$", urlsplit(address).path, re.I)
        suffix = extension[1] if extension else fallback
        result = Part(address, f"{digest}.{suffix}", span)
        parts_by_name.setdefault(result.name, result)
        return parts_by_name[result.name]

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

    def flush_section():
        nonlocal sec_lines, sec_segments, sec_part_names, sec_key, sec_map, elapsed
        if sec_segments:
            dur = sum(d for _, d in sec_segments)
            sections.append(
                Section(
                    index=len(sections),
                    segments=sec_segments,
                    duration=dur,
                    lines=sec_lines,
                    key_line=sec_key,
                    map_line=sec_map,
                    start_offset=elapsed,
                    part_names=sec_part_names,
                )
            )
            elapsed += dur
        sec_lines = []
        sec_segments = []
        sec_part_names = set()
        sec_key = active_key
        sec_map = active_map

    for raw in text.splitlines():
        line = raw.strip()
        if not line or line == "#EXT-X-ENDLIST":
            continue
        if line == "#EXT-X-DISCONTINUITY":
            discontinuities += 1
            flush_section()
            continue
        if line.startswith(HEADER_TAGS) and not sec_segments and not sections:
            header_lines.append(line)
            continue
        if line.startswith("#EXTINF:"):
            length = float(line.split(":", 1)[1].split(",")[0])
            sec_lines.append(line)
        elif line.startswith("#EXT-X-BYTERANGE:"):
            pending = line.partition(":")[2]
        elif line.startswith(("#EXT-X-KEY:", "#EXT-X-MAP:")):
            fields = attributes(line)
            if line.startswith("#EXT-X-KEY:") and fields.get("METHOD") == "NONE":
                active_key = None
                if not sec_segments and sec_key is None:
                    sec_key = None
                sec_lines.append(line)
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
            rendered_tag = (
                line.partition(":")[0]
                + ":"
                + ",".join(
                    f'{k}="{v}"'
                    if k in {"URI", "KEYFORMAT", "KEYFORMATVERSIONS"}
                    else f"{k}={v}"
                    for k, v in fields.items()
                )
            )
            if line.startswith("#EXT-X-KEY:"):
                active_key = rendered_tag
                if not sec_segments:
                    sec_key = active_key
            else:
                active_map = rendered_tag
                if not sec_segments:
                    sec_map = active_map
            sec_part_names.add(part.name)
            sec_lines.append(rendered_tag)
        elif "URI=" in line and line.startswith("#"):
            raise Error("HLS 含当前工具无法离线处理的外部轨道或地址")
        elif not line.startswith("#"):
            if length is None or length <= 0:
                raise Error("HLS 分片缺少正的时长")
            segment = add(line, span(pending, line) if pending else None)
            segments.append((segment, length))
            sec_segments.append((segment, length))
            sec_part_names.add(segment.name)
            sec_lines.append(segment.name)
            length, pending = None, None
        else:
            sec_lines.append(line)

    flush_section()
    if not segments:
        raise Error("HLS 清单没有视频分片")

    playlist = Playlist(
        content="",
        parts=list(parts_by_name.values()),
        segments=segments,
        duration=sum(d for _, d in segments),
        advertised=advertised,
        header_lines=header_lines,
        sections=sections,
        parts_by_name=parts_by_name,
        discontinuities=discontinuities,
    )
    rendered, all_parts, total_duration = playlist.render()
    playlist.content = rendered
    playlist.parts = all_parts
    playlist.duration = total_duration
    return playlist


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


def detect_media_kind(http, address, headers):
    if is_hls(address):
        return "hls"

    def peek():
        with http.open(address, {**headers, "Range": "bytes=0-511"}) as response:
            ctype = response.headers.get("Content-Type", "").lower()
            head = response.read(512)
            return ctype, head

    try:
        ctype, head = http.retry(address, peek)
    except Error:
        return "file"
    if "mpegurl" in ctype or "m3u8" in ctype or head.lstrip().startswith(b"#EXTM3U"):
        return "hls"
    return "file"


def _ffmpeg_env(proxy):
    env = dict(os.environ)
    for key in (
        "http_proxy",
        "https_proxy",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "all_proxy",
        "ALL_PROXY",
        "no_proxy",
        "NO_PROXY",
    ):
        env.pop(key, None)
    if proxy in (None, "direct"):
        env["NO_PROXY"] = "*"
        env["no_proxy"] = "*"
    elif proxy != "system":
        env["http_proxy"] = proxy
        env["https_proxy"] = proxy
    return env


def _ffmpeg_header_args(headers):
    if not headers:
        return []
    return ["-headers", "".join(f"{k}: {v}\r\n" for k, v in headers.items())]


def run_media(args, env=None):
    try:
        result = subprocess.run(
            args, capture_output=True, text=True, check=False, env=env
        )
    except FileNotFoundError:
        raise Error(f"请安装 {args[0]}") from None
    if result.returncode:
        raise Error(f"{args[0]} 执行失败: {result.stderr.strip()[-1000:]}")
    return result.stdout


def probe(path, protocol_whitelist=None, headers=None, env=None):
    cmd = ["ffprobe", "-v", "error"]
    if protocol_whitelist:
        cmd.extend(["-protocol_whitelist", protocol_whitelist])
    cmd.extend(_ffmpeg_header_args(headers))
    cmd.extend(
        [
            "-show_entries",
            "format=duration,size:stream=codec_type,codec_name,width,height,r_frame_rate,sample_rate,channels:stream_tags=language,title",
            "-of",
            "json",
            str(path),
        ]
    )
    return json.loads(run_media(cmd, env=env))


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


def _fetch_part_bytes(http, root, part, headers, max_bytes=None):
    scoped = media_headers(root, part.url, headers)
    if part.byte_range:
        start, end = part.byte_range
        if max_bytes:
            end = min(end, start + max_bytes - 1)
        scoped["Range"] = f"bytes={start}-{end}"
    elif max_bytes:
        scoped["Range"] = f"bytes=0-{max_bytes - 1}"

    def fetch():
        with http.open(part.url, scoped) as response:
            if part.byte_range and response.status != 206:
                raise Error("站点未返回点播分片的指定范围")
            limit = max_bytes if max_bytes and not part.byte_range else 32 * 1024 * 1024
            return response.read(limit)

    return http.retry(part.url, fetch)


def probe_segment(
    http, root, part, headers, key_line=None, map_line=None, parts_by_name=None
):
    if key_line or map_line:
        with tempfile.TemporaryDirectory(prefix="tvbox-probe-") as tmp:
            tmpdir = Path(tmp)
            for tag_line in (map_line, key_line):
                if not tag_line:
                    continue
                for name in _line_part_names(tag_line):
                    ref_part = (parts_by_name or {}).get(name)
                    if ref_part:
                        (tmpdir / name).write_bytes(
                            _fetch_part_bytes(http, root, ref_part, headers)
                        )
            (tmpdir / part.name).write_bytes(
                _fetch_part_bytes(http, root, part, headers)
            )
            mini = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:10"]
            if map_line:
                mini.append(map_line)
            if key_line:
                mini.append(key_line)
            mini.extend(["#EXTINF:5,", part.name, "#EXT-X-ENDLIST"])
            mini_path = tmpdir / "probe.m3u8"
            mini_path.write_text("\n".join(mini) + "\n", encoding="utf-8")
            return probe(mini_path, protocol_whitelist=LOCAL_PROTOCOLS).get(
                "streams", []
            )
    data = _fetch_part_bytes(http, root, part, headers, max_bytes=500000)
    suffix = "." + part.name.rpartition(".")[2] if "." in part.name else ".ts"
    with tempfile.NamedTemporaryFile(suffix=suffix) as scratch:
        scratch.write(data)
        scratch.flush()
        return probe(scratch.name).get("streams", [])


def video_signature(streams):
    for stream in streams:
        if stream.get("codec_type") == "video":
            return (
                stream.get("codec_name", ""),
                stream.get("width", 0),
                stream.get("height", 0),
                stream.get("r_frame_rate", ""),
            )
    return None


def find_ad_sections(http, address, headers, playlist):
    if len(playlist.sections) <= 1:
        return set(), {}
    main_sec = max(playlist.sections, key=lambda s: s.duration)
    candidates = [
        s
        for s in playlist.sections
        if s.index != main_sec.index
        and s.duration <= 60.0
        and s.duration < playlist.duration * 0.20
        and len(s.segments) <= 15
    ]
    if not candidates:
        return set(), {}
    try:
        main_streams = probe_segment(
            http,
            address,
            main_sec.segments[0][0],
            headers,
            key_line=main_sec.key_line,
            map_line=main_sec.map_line,
            parts_by_name=playlist.parts_by_name,
        )
        main_sig = video_signature(main_streams)
    except Error:
        return set(), {}
    if not main_sig:
        return set(), {}

    ad_indices = set()
    details = {}
    for sec in candidates:
        try:
            cand_streams = probe_segment(
                http,
                address,
                sec.segments[0][0],
                headers,
                key_line=sec.key_line,
                map_line=sec.map_line,
                parts_by_name=playlist.parts_by_name,
            )
            cand_sig = video_signature(cand_streams)
        except Error:
            continue
        is_ad = bool(cand_sig and cand_sig[1:] != main_sig[1:])
        details[sec.index] = {
            "section": sec.index,
            "offset_seconds": round(sec.start_offset, 1),
            "duration_seconds": round(sec.duration, 1),
            "segments": len(sec.segments),
            "resolution": f"{cand_sig[1]}x{cand_sig[2]}" if cand_sig else "",
            "fps": cand_sig[3] if cand_sig else "",
            "is_ad_mismatch": is_ad,
        }
        if is_ad:
            ad_indices.add(sec.index)
    return ad_indices, details


def inspect_hls(http, address, headers, max_height=0):
    playlist = hls(http, address, headers, max_height)
    main_sec = max(playlist.sections, key=lambda s: s.duration)
    target = main_sec.duration * 0.90
    elapsed = 0.0
    chosen_part = main_sec.segments[-1][0]
    for part, duration in main_sec.segments:
        chosen_part = part
        if elapsed + duration >= target:
            break
        elapsed += duration
    out = {
        "duration_seconds": round(playlist.duration, 3),
        "segments": len(playlist.segments),
        "advertised_resolution": playlist.advertised,
        "discontinuities": playlist.discontinuities,
        "sections": len(playlist.sections),
        "sample_offset_seconds": round(main_sec.start_offset + elapsed, 3),
    }
    try:
        out["sample_streams"] = probe_segment(
            http,
            address,
            chosen_part,
            headers,
            key_line=main_sec.key_line,
            map_line=main_sec.map_line,
            parts_by_name=playlist.parts_by_name,
        )
    except Error as exc:
        out["sample_error"] = str(exc)

    ad_indices, details = find_ad_sections(http, address, headers, playlist)
    if details:
        out["discontinuity_candidates"] = list(details.values())
        if ad_indices:
            stripped_dur = sum(
                playlist.sections[i].duration for i in ad_indices
            )
            out["suspected_ad_seconds"] = round(stripped_dur, 1)
            out["clean_duration_seconds"] = round(
                playlist.duration - stripped_dur, 1
            )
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
            if ranged:
                try:
                    info = probe(
                        address,
                        headers=headers,
                        env=_ffmpeg_env(getattr(http, "proxy", "direct")),
                    )
                    result["sample_streams"] = info.get("streams", [])
                    if info.get("format", {}).get("duration"):
                        result["sample_duration_seconds"] = float(
                            info["format"]["duration"]
                        )
                    return result
                except Error:
                    pass
            result["sample"] = "文件头不足以判断音视频信息，成品验收时再核验"
    return result


def fetch_part(http, root, part, headers, directory, check_stop=lambda: None):
    check_stop()
    path = directory / part.name
    if path.is_file() and path.stat().st_size > 0:
        return path.stat().st_size
    temp = path.with_suffix(path.suffix + ".part")
    scoped = media_headers(root, part.url, headers)
    if part.byte_range:
        start, end = part.byte_range
        scoped["Range"] = f"bytes={start}-{end}"

    def copy():
        check_stop()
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
                while True:
                    check_stop()
                    data = response.read(256 * 1024)
                    if not data:
                        break
                    output.write(data)
            actual = temp.stat().st_size
            if not actual or length is not None and actual != length:
                raise IncompleteRead(b"", (length or 1) - actual)
        temp.replace(path)
        return actual

    return http.retry(part.url, copy)


def download_hls(
    http,
    address,
    headers,
    directory,
    workers,
    minimum,
    max_height=0,
    strip_ads=False,
    progress=lambda **kw: None,
    *,
    check_stop=lambda: None,
):
    check_stop()
    playlist = hls(http, address, headers, max_height)
    ad_indices = set()
    stripped_segments = 0
    stripped_seconds = 0.0
    if strip_ads and len(playlist.sections) > 1 and "#EXT-X-KEY:" not in playlist.content:
        ad_indices, _ = find_ad_sections(http, address, headers, playlist)
        if ad_indices:
            stripped_segments = sum(
                len(playlist.sections[i].segments) for i in ad_indices
            )
            stripped_seconds = sum(
                playlist.sections[i].duration for i in ad_indices
            )

    content, parts, clean_duration = playlist.render(ad_indices)
    if clean_duration < minimum:
        raise Error(
            f"HLS 清单只有 {clean_duration:.1f} 秒，低于审核下限 {minimum:.1f} 秒"
        )
    (directory / "index.m3u8").write_text(content, encoding="utf-8")
    total = len(parts)
    started = time.monotonic()
    total_bytes = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        tasks = [
            pool.submit(fetch_part, http, address, part, headers, directory, check_stop)
            for part in parts
        ]
        try:
            for count, task in enumerate(as_completed(tasks), 1):
                total_bytes += task.result()
                if count % 10 == 0 or count == total:
                    elapsed = max(0.05, time.monotonic() - started)
                    progress(
                        parts=count,
                        total_parts=total,
                        bytes=total_bytes,
                        speed_kbps=round(total_bytes / 1024 / elapsed, 1),
                        stripped_ad_segments=stripped_segments,
                        stripped_ad_seconds=round(stripped_seconds, 1),
                    )
        except BaseException:
            for task in tasks:
                task.cancel()
            raise
    check_stop()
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
    media = validate(output, clean_duration, minimum, max_height)
    if stripped_segments:
        media["stripped_ad_segments"] = stripped_segments
        media["stripped_ad_seconds"] = round(stripped_seconds, 1)
    return output, media


def download_file(
    http, address, headers, directory, minimum, max_height=0, progress=lambda **kw: None,
    *, check_stop=lambda: None,
):
    partial = directory / "media.part"
    state = directory / "file-resume.json"
    identity = hashlib.sha256(address.encode()).hexdigest()

    def fetch():
        check_stop()
        previous = read_json(state) if state.exists() else {}
        offset = partial.stat().st_size if partial.exists() else 0
        scoped = dict(headers)
        if previous.get("identity") != identity or not previous.get("validator"):
            offset = 0
        if offset:
            scoped.update(
                Range=f"bytes={offset}-", **{"If-Range": previous["validator"]}
            )
        started = time.monotonic()
        start_offset = offset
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
                start_offset = 0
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
                    check_stop()
                    data = response.read(1024 * 1024)
                    if not data:
                        break
                    output.write(data)
                    offset += len(data)
                    if offset % (16 * 1024 * 1024) < len(data):
                        elapsed = max(0.05, time.monotonic() - started)
                        progress(
                            bytes=offset,
                            total_bytes=total,
                            speed_kbps=round(
                                (offset - start_offset) / 1024 / elapsed, 1
                            ),
                        )
            if total is not None and partial.stat().st_size != total:
                raise IncompleteRead(b"", total - partial.stat().st_size)

    saved = read_json(state) if state.exists() else {}
    if not (
        partial.exists()
        and saved.get("identity") == identity
        and saved.get("total") == partial.stat().st_size
    ):
        http.retry(address, fetch)
    check_stop()
    media = validate(partial, None, minimum, max_height)
    suffix = urlsplit(address).path.rpartition(".")[2].lower()
    if suffix not in {"mp4", "mkv", "webm", "ts", "mov", "avi", "m4v"}:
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


def extract_sample(
    http, address, headers, out_dir, at_seconds=None, duration=12, max_height=0
):
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    frame_path = out_dir / "frame.jpg"
    audio_path = out_dir / "audio.mp3"
    kind = detect_media_kind(http, address, headers)

    with tempfile.TemporaryDirectory(prefix="tvbox-sample-") as tmp:
        tmpdir = Path(tmp)
        media_env = None
        audio_seek_args = []
        if kind == "hls":
            playlist = hls(http, address, headers, max_height)
            main_sec = max(playlist.sections, key=lambda s: s.duration)
            target = (
                float(at_seconds)
                if at_seconds is not None
                else min(360.0, main_sec.duration * 0.15)
            )
            target = max(0.0, min(target, max(0.0, main_sec.duration - duration)))
            elapsed = 0.0
            picked = []
            picked_start = 0.0
            for part, seg_dur in main_sec.segments:
                if elapsed + seg_dur < target and not picked:
                    elapsed += seg_dur
                    continue
                if not picked:
                    picked_start = elapsed
                picked.append((part, seg_dur))
                elapsed += seg_dur
                if sum(d for _, d in picked) >= duration + 2:
                    break
            if not picked:
                picked = main_sec.segments[:1]
                picked_start = 0.0

            need_refs = set()
            for tag_line in (main_sec.map_line, main_sec.key_line):
                if tag_line:
                    need_refs.update(_line_part_names(tag_line))
            for name in need_refs:
                ref_part = playlist.parts_by_name.get(name)
                if ref_part:
                    (tmpdir / name).write_bytes(
                        _fetch_part_bytes(http, address, ref_part, headers)
                    )
            mini = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:15"]
            if main_sec.map_line:
                mini.append(main_sec.map_line)
            if main_sec.key_line:
                mini.append(main_sec.key_line)
            for part, seg_dur in picked:
                (tmpdir / part.name).write_bytes(
                    _fetch_part_bytes(http, address, part, headers)
                )
                mini.append(f"#EXTINF:{seg_dur:.6f},")
                mini.append(part.name)
            mini.append("#EXT-X-ENDLIST")
            source_path = tmpdir / "sample.m3u8"
            source_path.write_text("\n".join(mini) + "\n", encoding="utf-8")
            clip_dur = min(float(duration), sum(d for _, d in picked))
            seek_in_clip = min(2.0, clip_dur / 2)
            actual_offset = main_sec.start_offset + picked_start
            discontinuities = playlist.discontinuities
            proto_args = ["-protocol_whitelist", LOCAL_PROTOCOLS]
            header_args = []
            input_target = str(source_path)
            info = probe(source_path, protocol_whitelist=LOCAL_PROTOCOLS)
        else:
            chunk = _fetch_part_bytes(
                http,
                address,
                Part(address, "sample.bin"),
                headers,
                max_bytes=6 * 1024 * 1024,
            )
            source_path = tmpdir / "sample.bin"
            source_path.write_bytes(chunk)
            discontinuities = 0
            proto_args = []
            try:
                info = probe(source_path)
                raw_dur = float((info.get("format") or {}).get("duration") or duration)
                clip_dur = min(float(duration), max(1.0, raw_dur))
                seek_in_clip = min(2.0, clip_dur / 2)
                actual_offset = 0.0
                header_args = []
                input_target = str(source_path)
            except Error:
                media_env = _ffmpeg_env(getattr(http, "proxy", "direct"))
                info = probe(address, headers=headers, env=media_env)
                raw_dur = float((info.get("format") or {}).get("duration") or duration)
                target = (
                    float(at_seconds)
                    if at_seconds is not None
                    else min(360.0, raw_dur * 0.15)
                )
                target = max(0.0, min(target, max(0.0, raw_dur - duration)))
                clip_dur = min(float(duration), max(1.0, raw_dur - target))
                seek_in_clip = target + min(2.0, clip_dur / 2)
                actual_offset = target
                audio_seek_args = ["-ss", f"{target:.3f}"]
                header_args = _ffmpeg_header_args(headers)
                input_target = address

        run_media(
            [
                "ffmpeg",
                "-nostdin",
                "-hide_banner",
                "-v",
                "error",
                "-y",
                *proto_args,
                *header_args,
                "-ss",
                f"{seek_in_clip:.3f}",
                "-i",
                input_target,
                "-frames:v",
                "1",
                "-q:v",
                "3",
                str(frame_path),
            ],
            env=media_env,
        )
        run_media(
            [
                "ffmpeg",
                "-nostdin",
                "-hide_banner",
                "-v",
                "error",
                "-y",
                *proto_args,
                *header_args,
                *audio_seek_args,
                "-i",
                input_target,
                "-vn",
                "-t",
                f"{clip_dur:.3f}",
                "-c:a",
                "libmp3lame",
                "-b:a",
                "96k",
                str(audio_path),
            ],
            env=media_env,
        )
    return {
        "frame": str(frame_path.resolve()),
        "audio": str(audio_path.resolve()),
        "offset_seconds": round(actual_offset, 2),
        "duration_seconds": round(clip_dur, 2),
        "streams": info.get("streams", []),
        "discontinuities": discontinuities,
    }

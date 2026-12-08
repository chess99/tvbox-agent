"""读取 TVBox 订阅，并将采集接口的搜索与选集整理成统一字段。"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from pathlib import Path
import re
import time
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
import xml.etree.ElementTree as ET

from .adapters import ADAPTERS
from .common import Error, HTTP, url_http

JSON_TOKENS = re.compile(r'"(?:\\.|[^"\\])*"|//[^\r\n]*|/\*[\s\S]*?\*/|,(?=\s*[}\]])')
ENVELOPE = re.compile(rb"[A-Za-z0-9]{8}\*\*")
EPISODE = re.compile(
    r"^(?:第\s*|S\d+E|EP?\s*)?(\d{1,4})(?:\s*[集话期])?(?:\s*[\[(（][^\]）)]*[\])）])?$",
    re.I,
)


def config_json(data):
    data = data.lstrip(b"\xef\xbb\xbf \r\n\t")
    if not data.startswith((b"{", b"[", b"//", b"/*")):
        wrapped = ENVELOPE.search(data)
        if wrapped:
            try:
                data = base64.b64decode(
                    b"".join(data[wrapped.end() :].split()), validate=True
                )
            except binascii.Error as exc:
                raise Error("订阅的图片封装中没有有效的 Base64 配置") from exc
    text = data.decode("utf-8-sig").strip()
    text = JSON_TOKENS.sub(
        lambda token: token[0] if token[0].startswith('"') else "", text
    )
    text = JSON_TOKENS.sub(lambda token: "" if token[0] == "," else token[0], text)
    return json.loads(text)


def resolve(origin, value):
    if urlsplit(origin).scheme in {"http", "https"}:
        return urljoin(origin, value)
    if value.startswith(("http://", "https://")):
        return value
    return str((Path(origin).parent / value).expanduser().resolve())


def _read_cached(address, http, headers, cache_dir, cache_ttl, refresh):
    if not cache_dir or cache_ttl <= 0:
        return http.get(address, headers)
    key = hashlib.sha256(address.encode("utf-8")).hexdigest()[:24]
    meta_file = cache_dir / f"{key}.json"
    body_file = cache_dir / f"{key}.bin"
    if not refresh and meta_file.is_file() and body_file.is_file():
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            if time.time() - float(meta.get("fetched", 0)) < cache_ttl:
                return str(meta.get("origin") or address), body_file.read_bytes()
        except (OSError, ValueError):
            pass
    origin, data = http.get(address, headers)
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        body_file.write_bytes(data)
        meta_file.write_text(
            json.dumps({"origin": origin, "fetched": time.time()}, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        pass
    return origin, data


def read_subscription(address, http, headers, cache_dir=None, cache_ttl=0, refresh=False):
    if address.startswith(("http://", "https://")):
        origin, data = _read_cached(
            address, http, headers, cache_dir, cache_ttl, refresh
        )
    else:
        path = Path(address).expanduser().resolve()
        origin, data = str(path), path.read_bytes()
    try:
        parsed = config_json(data)
    except (UnicodeError, ValueError) as exc:
        raise Error("订阅没有返回可识别的 TVBox JSON 配置") from exc
    if not isinstance(parsed, dict):
        raise Error("订阅根节点必须是对象")
    return origin, parsed


class Catalog:
    def __init__(self, config, fast_api=False):
        self.config = config
        api_opts = config.api_options if fast_api else config.options
        self.http = HTTP(api_opts, proxy=config.proxy)
        self.media_http = HTTP(config.options, proxy=config.media_proxy)
        self.cache_dir = config.cache_dir
        self.cache_ttl = config.options["cache_ttl"]
        self.sites = {}
        self.errors = {}

    def load(self, prefix=None, refresh=False):
        for name, entry in self.config.data["subscriptions"].items():
            if prefix is not None and name != prefix.split("/")[0]:
                continue
            if isinstance(entry, str):
                entry = {"url": entry}
            sub_proxy = entry.get("proxy", self.config.proxy)
            sub_http = (
                self.http
                if sub_proxy == self.config.proxy
                else HTTP(self.config.api_options, proxy=sub_proxy)
            )
            try:
                location = resolve(str(self.config.path), entry["url"])
                self.add(
                    name,
                    location,
                    entry.get("headers", {}),
                    frozenset(),
                    sub_http,
                    refresh=refresh,
                )
            except (Error, OSError, ValueError, KeyError) as exc:
                self.errors[name] = str(exc)
        return self

    def add(self, prefix, location, headers, seen, sub_http=None, refresh=False):
        if location in seen:
            raise Error("多仓订阅存在循环引用")
        sub_http = sub_http or self.http
        origin, document = read_subscription(
            location,
            sub_http,
            headers,
            cache_dir=self.cache_dir,
            cache_ttl=self.cache_ttl,
            refresh=refresh,
        )
        for site in document.get("sites", []):
            if "key" not in site:
                continue
            key = f"{prefix}/{site['key']}"
            if key in self.sites:
                raise Error(f"站点键重复 {key}")
            override = self.config.data.get("site_overrides", {}).get(key, {})
            self.sites[key] = Site(
                key,
                {**site, **override},
                origin,
                self.http,
                media_http=self.media_http,
            )
        for index, child in enumerate(document.get("urls", []), 1):
            name = str(child.get("name") or index).replace("/", "_")
            key = f"{prefix}/{name}"
            try:
                address = resolve(origin, child["url"])
                inherited = (
                    headers
                    if urlsplit(address).netloc == urlsplit(origin).netloc
                    else {}
                )
                self.add(
                    key,
                    address,
                    inherited,
                    seen | {location, origin},
                    sub_http,
                    refresh=refresh,
                )
            except (Error, OSError, ValueError, KeyError) as exc:
                self.errors[key] = str(exc)

    def site(self, key):
        if key not in self.sites:
            raise Error(f"找不到站点 {key}，请查看 sources 输出")
        return self.sites[key]


def cms_response(data):
    data = data.lstrip(b"\xef\xbb\xbf \r\n\t")
    if data.startswith(b"<?xml") or data.startswith(b"<rss"):
        root = ET.fromstring(data)
        rows = []
        for entry in root.findall(".//video"):
            values = {
                k: entry.findtext(v, "")
                for k, v in {
                    "vod_id": "id",
                    "vod_name": "name",
                    "vod_year": "year",
                    "vod_actor": "actor",
                    "vod_lang": "lang",
                    "vod_area": "area",
                    "vod_remarks": "note",
                    "vod_content": "des",
                    "vod_total": "total",
                }.items()
            }
            definitions = entry.findall("./dl/dd")
            values["vod_play_from"] = "$$$".join(x.get("flag", "") for x in definitions)
            values["vod_play_url"] = "$$$".join(x.text or "" for x in definitions)
            rows.append(values)
        container = root.find(".//list")
        return {
            "list": rows,
            "pagecount": container.get("pagecount", 1) if container is not None else 1,
        }
    return json.loads(data)


def normalize_year(value):
    text = str(value or "").strip()
    if not text:
        return ""
    match = re.match(r"^(\d{4})(?:\D|$)", text)
    return match[1] if match else text


def video_summary(row):
    return {
        "id": str(row.get("vod_id", "")),
        "title": str(row.get("vod_name", "")),
        "year": normalize_year(row.get("vod_year", "")),
        "actors": str(row.get("vod_actor", ""))[:300],
        "language": str(row.get("vod_lang", "")),
        "area": str(row.get("vod_area", "")),
        "remarks": str(row.get("vod_remarks", "")),
        "reported_total": row.get("vod_total", ""),
    }


def number(label):
    match = EPISODE.fullmatch(label.strip())
    return int(match[1]) if match else None


def _format_spans(numbers):
    if not numbers:
        return ""
    spans = []
    start = prev = numbers[0]
    for n in numbers[1:]:
        if n == prev + 1:
            prev = n
        else:
            spans.append(f"{start}" if start == prev else f"{start}-{prev}")
            start = prev = n
    spans.append(f"{start}" if start == prev else f"{start}-{prev}")
    return ", ".join(spans)


def summarize_line(line):
    episodes = line["episodes"]
    counts = {}
    unnumbered = []
    for ep in episodes:
        n = ep["number"]
        if n is None:
            unnumbered.append(ep["label"])
        else:
            counts[n] = counts.get(n, 0) + 1
    numbers = sorted(counts)
    duplicates = sorted(n for n, c in counts.items() if c > 1)
    missing = (
        sorted(set(range(numbers[0], numbers[-1] + 1)) - set(numbers))
        if numbers
        else []
    )
    sample_labels = (
        [episodes[0]["label"], episodes[-1]["label"]]
        if len(episodes) > 1
        else [ep["label"] for ep in episodes]
    )
    return {
        "index": line["index"],
        "name": line["name"],
        "count": len(episodes),
        "numbered_count": len(numbers),
        "range": _format_spans(numbers),
        "missing": missing[:20],
        "duplicates": duplicates[:20],
        "unnumbered": unnumbered[:10],
        "sample_labels": sample_labels,
    }


def lines_of(row):
    names = str(row.get("vod_play_from") or "").split("$$$")
    groups = str(row.get("vod_play_url") or "").split("$$$")
    lines = []
    for i, group in enumerate(groups):
        episodes = []
        for pair in group.split("#"):
            pair = pair.strip()
            if not pair:
                continue
            label, sep, address = pair.partition("$")
            if not sep:
                label, address = "正片", label
            episodes.append(
                {"label": label.strip(), "number": number(label), "id": address.strip()}
            )
        if episodes:
            lines.append(
                {
                    "index": i + 1,
                    "name": names[i] if i < len(names) else "",
                    "episodes": episodes,
                }
            )
    return lines


class Site:
    def __init__(self, key, site, origin, http, media_http=None):
        self.key, self.site, self.origin, self.http = key, site, origin, http
        self.media_http = media_http or http
        self.name = site.get("name", key)
        self.kind = str(site.get("type", ""))
        self.headers = site.get("headers", site.get("header", {})) or {}
        self.parser = site.get("playUrl") or ""
        self.api = str(site.get("api", ""))
        self.adapter = None
        self.support = ""
        if self.kind in {"0", "1", "4"} and self.api.startswith(
            ("http://", "https://")
        ):
            self.support = "cms" if self.kind != "4" else "t4"
        elif self.api in {"csp_T4", "csp_T4Guard"}:
            try:
                from .fty import t4_extension

                config = t4_extension(site.get("ext"))
                self.api = resolve(origin, config["siteUrl"].replace("\\/", "/"))
                self.parser = config.get("playUrl") or ""
                url_http(self.api)
                self.support = "cms"
            except (Error, ImportError, KeyError, ValueError):
                self.support = ""
        elif self.api in ADAPTERS:
            self.adapter = ADAPTERS[self.api](site, self.http, origin)
            self.support = self.adapter.name

    def info(self):
        return {
            "key": self.key,
            "name": self.name,
            "type": self.kind,
            "supported": bool(self.support),
            "searchable": str(self.site.get("searchable", 1)) != "0",
            "adapter": self.support or "unsupported",
        }

    def call(self, **parameters):
        if not self.support:
            raise Error(f"{self.key} 需要插件运行时或本地 HTTP 接口映射")
        parsed = urlsplit(self.api)
        query = dict(parse_qsl(parsed.query, keep_blank_values=True))
        query.update(parameters)
        url = urlunsplit(parsed._replace(query=urlencode(query)))
        _, data = self.http.get(url, self.headers)
        try:
            return cms_response(data)
        except (ValueError, ET.ParseError) as exc:
            raise Error("站点没有返回可识别的采集接口数据") from exc

    def search(self, word, page=1):
        if self.adapter is not None:
            return self.adapter.search(word, page)
        if self.support == "t4":
            data = self.call(wd=word, pg=page)
        else:
            data = self.call(ac="detail", wd=word, pg=page)
        return {
            "page": page,
            "pages": data.get("pagecount", 1),
            "results": [video_summary(r) for r in data.get("list", [])],
        }

    def detail(self, video):
        if self.adapter is not None:
            return self.adapter.detail(video)
        entries = self.call(ac="detail", ids=video).get("list", [])
        row = next(
            (entry for entry in entries if str(entry.get("vod_id")) == video), None
        )
        if row is None:
            raise Error("站点没有返回该剧集 ID 的详情")
        return {**video_summary(row), "lines": lines_of(row)}

    def play(self, line, episode, max_height=0):
        if self.adapter is not None:
            return self.adapter.play(line, episode, max_height=max_height)
        if self.support == "t4":
            reply = self.call(flag=line["name"], play=episode["id"])
        else:
            reply = {"url": episode["id"], "playUrl": self.parser}
        url = reply.get("url")
        if isinstance(url, list) and len(url) >= 2:
            url = url[-1]
        if not isinstance(url, str) or not url:
            raise Error("线路没有返回媒体地址")
        if reply.get("parse") not in (0, "0", None, False) or reply.get("playUrl"):
            raise Error("线路需要额外的页面解析器，请选择直接媒体线路")
        extra = reply.get("header") or {}
        if isinstance(extra, str):
            extra = json.loads(extra)
        return url_http(url), {**self.headers, **extra}

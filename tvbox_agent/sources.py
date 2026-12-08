"""读取 TVBox 订阅，并将采集接口的搜索与选集整理成统一字段。"""

from __future__ import annotations

import base64
import binascii
import json
from pathlib import Path
import re
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
import xml.etree.ElementTree as ET

from .common import Error, HTTP, url_http

JSON_TOKENS = re.compile(r'"(?:\\.|[^"\\])*"|//[^\r\n]*|/\*[\s\S]*?\*/|,(?=\s*[}\]])')
ENVELOPE = re.compile(rb"[A-Za-z0-9]{8}\*\*")
EPISODE = re.compile(r"^(?:第\s*|S\d+E|EP?\s*)?(\d{1,4})(?:\s*集)?$", re.I)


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


def read_subscription(address, http, headers):
    if address.startswith(("http://", "https://")):
        origin, data = http.get(address, headers)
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
    def __init__(self, config):
        self.config = config
        self.http = HTTP(config.options)
        self.sites = {}
        self.errors = {}

    def load(self, prefix=None):
        for name, entry in self.config.data["subscriptions"].items():
            if prefix is not None and name != prefix.split("/")[0]:
                continue
            if isinstance(entry, str):
                entry = {"url": entry}
            try:
                location = resolve(str(self.config.path), entry["url"])
                self.add(name, location, entry.get("headers", {}), frozenset())
            except (Error, OSError, ValueError, KeyError) as exc:
                self.errors[name] = str(exc)
        return self

    def add(self, prefix, location, headers, seen):
        if location in seen:
            raise Error("多仓订阅存在循环引用")
        origin, document = read_subscription(location, self.http, headers)
        for site in document.get("sites", []):
            if "key" not in site:
                continue
            key = f"{prefix}/{site['key']}"
            if key in self.sites:
                raise Error(f"站点键重复 {key}")
            override = self.config.data.get("site_overrides", {}).get(key, {})
            self.sites[key] = Site(key, {**site, **override}, origin, self.http)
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
                self.add(key, address, inherited, seen | {location, origin})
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


def video_summary(row):
    return {
        "id": str(row.get("vod_id", "")),
        "title": str(row.get("vod_name", "")),
        "year": str(row.get("vod_year", "")),
        "actors": str(row.get("vod_actor", ""))[:300],
        "language": str(row.get("vod_lang", "")),
        "area": str(row.get("vod_area", "")),
        "remarks": str(row.get("vod_remarks", "")),
        "reported_total": row.get("vod_total", ""),
    }


def number(label):
    match = EPISODE.fullmatch(label.strip())
    return int(match[1]) if match else None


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
    def __init__(self, key, site, origin, http):
        self.key, self.site, self.origin, self.http = key, site, origin, http
        self.name = site.get("name", key)
        self.kind = str(site.get("type", ""))
        self.headers = site.get("headers", site.get("header", {})) or {}
        self.parser = site.get("playUrl") or ""
        self.api = str(site.get("api", ""))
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
        data = self.call(ac="detail", wd=word, pg=page)
        return {
            "page": page,
            "pages": data.get("pagecount", 1),
            "results": [video_summary(r) for r in data.get("list", [])],
        }

    def detail(self, video):
        entries = self.call(ac="detail", ids=video).get("list", [])
        row = next(
            (entry for entry in entries if str(entry.get("vod_id")) == video), None
        )
        if row is None:
            raise Error("站点没有返回该剧集 ID 的详情")
        return {**video_summary(row), "lines": lines_of(row)}

    def play(self, line, episode):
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

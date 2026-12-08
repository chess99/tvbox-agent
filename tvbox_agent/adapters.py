# SPDX-License-Identifier: GPL-3.0-only
"""纯标准库实现的扩展站点适配器。

协议格式参考自映匣 tvbox-silicon-2026 的站点脚本规范，
避免引入 Node/QuickJS 运行时，且不绕过验证码、PoW 或登录态限制。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
from html import unescape
import json
import os
import re
import time
from urllib.parse import quote, urljoin

from .common import Error, url_http


def _strip_tags(text):
    return unescape(re.sub(r"<[^>]+>", "", text or "")).strip()


def _normalize_scheme(address, default_scheme="https"):
    text = str(address or "").strip()
    if not text:
        return ""
    if "://" in text:
        return text.rstrip("/")
    if ":" in text:
        protocol, _, rest = text.partition(":")
        if protocol in {"http", "https"}:
            return f"{protocol}://{rest.lstrip('/')}".rstrip("/")
    return f"{default_scheme}://{text.lstrip('/')}".rstrip("/")


class Adapter:
    name = "adapter"

    def __init__(self, site_dict, http, origin=""):
        self.site = site_dict
        self.http = http
        self.origin = origin
        self.ext = site_dict.get("ext")

    def search(self, word, page=1):
        raise NotImplementedError

    def detail(self, video):
        raise NotImplementedError

    def play(self, line, episode, max_height=0):
        raise NotImplementedError


class WenCaiAdapter(Adapter):
    """文才影视 (csp_WenCai / csp_JpysGuard) 匿名签名 API 适配器。"""

    name = "wencai"
    DEFAULT_HOST = "https://www.hkybqufgh.com"
    KEY = "cb808529bae6b6be45ecfab29a4889bc"
    PLAY_UA = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/117.0.0.0 Safari/537.36"
    )
    HEIGHT_HINTS = (("4k", 2160), ("蓝光", 1080), ("超清", 1080), ("高清", 720), ("标清", 480))

    def __init__(self, site_dict, http, origin=""):
        super().__init__(site_dict, http, origin)
        self._host = None

    def _resolve_host(self):
        if self._host:
            return self._host
        ext_text = ""
        if isinstance(self.ext, str):
            ext_text = self.ext
        elif isinstance(self.ext, dict):
            ext_text = str(self.ext.get("siteUrl") or self.ext.get("url") or "")
        for entry in ext_text.split(","):
            candidate = entry.strip()
            if not candidate.startswith("http"):
                continue
            address = _normalize_scheme(candidate)
            try:
                status, _ = self.http.head(address)
                if 200 <= status < 400:
                    self._host = address
                    return self._host
            except Error:
                continue
        self._host = self.DEFAULT_HOST
        return self._host

    def _api(self, path, signed):
        host = self._resolve_host()
        t = str(int(time.time() * 1000))
        raw = f"{signed}{'&' if signed else ''}key={self.KEY}&t={t}"
        md5_hex = hashlib.md5(raw.encode("utf-8")).hexdigest()
        sig = hashlib.sha1(md5_hex.encode("utf-8")).hexdigest()
        headers = {
            "sign": sig,
            "T": t,
            "Deviceid": "Deviceid",
            "User-Agent": "okhttp/4.9.3",
        }
        _, data = self.http.get(f"{host}/api/mw-movie/anonymous/{path}", headers)
        try:
            return json.loads(data.decode("utf-8"))
        except ValueError as exc:
            raise Error("文才接口返回非 JSON 数据") from exc

    @staticmethod
    def _summary(row):
        from .sources import normalize_year

        return {
            "id": str(row.get("vodId", "")),
            "title": str(row.get("vodName") or ""),
            "year": normalize_year(row.get("vodYear")),
            "actors": str(row.get("vodActor") or "")[:300],
            "language": str(row.get("vodLang") or ""),
            "area": str(row.get("vodArea") or ""),
            "remarks": str(row.get("vodVersion") or row.get("vodRemarks") or ""),
            "reported_total": row.get("vodTotal", ""),
        }

    def search(self, word, page=1):
        encoded = quote(word, safe="")
        payload = self._api(
            f"video/searchByWord?keyword={encoded}&pageNum={page}&pageSize=20",
            f"keyword={word}&pageNum={page}&pageSize=20",
        )
        result = (payload.get("data") or {}).get("result") or {}
        rows = [
            row
            for row in (result.get("list") or [])
            if row.get("vodClass") != "伦理"
        ]
        total = int(result.get("total") or len(rows) or 0)
        pages = max(1, (total + 19) // 20) if total else 1
        return {
            "page": page,
            "pages": pages,
            "results": [self._summary(r) for r in rows],
        }

    def detail(self, video):
        from .sources import number

        data = (self._api(f"video/detail?id={video}", f"id={video}").get("data")) or {}
        if not data:
            raise Error("文才站点没有返回该剧集详情")
        episodes = []
        for idx, ep in enumerate(data.get("episodeList") or [], 1):
            label = str(ep.get("name") or f"第{idx}集").strip()
            nid = ep.get("nid", 0)
            episodes.append(
                {
                    "label": label,
                    "number": number(label),
                    "id": f"{video}@{nid}",
                }
            )
        lines = [{"index": 1, "name": "文才", "episodes": episodes}] if episodes else []
        return {**self._summary(data), "lines": lines}

    def _pick_stream(self, items, max_height):
        valid = [item for item in items if isinstance(item, dict) and item.get("url")]
        if not valid:
            return ""
        if not max_height:
            return str(valid[0]["url"])

        def height_of(item):
            label = str(item.get("resolutionName") or item.get("resolution") or "").lower()
            for token, h in self.HEIGHT_HINTS:
                if token in label:
                    return h
            m = re.search(r"(\d{3,4})", label)
            return int(m[1]) if m else 1080

        eligible = [item for item in valid if height_of(item) <= max_height]
        chosen = eligible[0] if eligible else valid[-1]
        return str(chosen["url"])

    def play(self, line, episode, max_height=0):
        vid, _, nid = str(episode["id"]).partition("@")
        data = (
            self._api(
                f"v2/video/episode/url?id={vid}&nid={nid}",
                f"id={vid}&nid={nid}",
            ).get("data")
            or {}
        )
        url = self._pick_stream(data.get("list") or [], max_height)
        if not url:
            raise Error("文才线路没有返回媒体地址")
        host = self._resolve_host()
        return url_http(url), {
            "User-Agent": self.PLAY_UA,
            "Origin": host,
            "Referer": host,
        }


class AppRJAdapter(Adapter):
    """热播 APP (csp_AppRJ / csp_AppTTGuard) v3 multipart API 适配器。"""

    name = "apprj"
    DEFAULT_HOST = "http://v.rbotv.cn"
    SALT = "7gp0bnd2sr85ydii2j32pcypscoc4w6c7g5spl"
    MEDIA_RE = re.compile(
        r"https?://[^\s]+\.(?:m3u8|mp4|flv|avi|mkv|rmvb|wmv|mpg|mpeg|mov|ts)", re.I
    )

    def __init__(self, site_dict, http, origin=""):
        super().__init__(site_dict, http, origin)
        raw = self.ext
        if isinstance(raw, str):
            try:
                raw = json.loads(raw or "{}")
            except ValueError:
                raw = {}
        host = (raw.get("url") if isinstance(raw, dict) else None) or self.DEFAULT_HOST
        self.base = _normalize_scheme(host, default_scheme="http")

    @classmethod
    def _sign(cls, timestamp):
        return hashlib.md5((cls.SALT + timestamp).encode("utf-8")).hexdigest()

    def _post(self, path, fields):
        timestamp = str(int(time.time()))
        all_fields = {"timestamp": timestamp, "sign": self._sign(timestamp), **fields}
        boundary = "okhttp" + os.urandom(6).hex()
        body = (
            "".join(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n'
                f"{'' if v is None else v}\r\n"
                for k, v in all_fields.items()
            )
            + f"--{boundary}--\r\n"
        )
        headers = {
            "User-Agent": "okhttp-okgo/jeasonlzy",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        }
        _, data = self.http.post(f"{self.base}/v3/{path}", body, headers)
        try:
            return json.loads(data.decode("utf-8")).get("data") or {}
        except ValueError as exc:
            raise Error("热播接口返回非 JSON 数据") from exc

    @staticmethod
    def _summary(row):
        from .sources import normalize_year

        return {
            "id": str(row.get("vod_id", "")),
            "title": str(row.get("vod_name") or ""),
            "year": normalize_year(row.get("vod_year")),
            "actors": str(row.get("vod_actor") or "")[:300],
            "language": str(row.get("vod_lang") or ""),
            "area": str(row.get("vod_area") or ""),
            "remarks": str(row.get("vod_remarks") or ""),
            "reported_total": row.get("vod_total", ""),
        }

    def search(self, word, page=1):
        data = self._post(
            "home/search",
            {"keyword": word, "limit": "20", "page": str(page)},
        )
        rows = data.get("list") or []
        return {
            "page": page,
            "pages": 1,
            "results": [self._summary(r) for r in rows],
        }

    def detail(self, video):
        from .sources import number

        data = self._post("home/vod_details", {"vod_id": video})
        if not data or not data.get("vod_name"):
            raise Error("热播站点没有返回该剧集详情")
        lines = []
        for idx, line in enumerate(data.get("vod_play_list") or [], 1):
            parses = [str(p) for p in (line.get("parse_urls") or []) if p]
            ua = str(line.get("ua") or "")
            episodes = []
            for item in line.get("urls") or []:
                label = str(item.get("name") or "正片").strip()
                payload = json.dumps(
                    {
                        "parses": parses,
                        "url": str(item.get("url") or ""),
                        "ua": ua,
                    },
                    ensure_ascii=False,
                )
                episodes.append(
                    {"label": label, "number": number(label), "id": payload}
                )
            if episodes:
                lines.append(
                    {
                        "index": idx,
                        "name": str(line.get("name") or f"线路{idx}"),
                        "episodes": episodes,
                    }
                )
        return {**self._summary(data), "lines": lines}

    def play(self, line, episode, max_height=0):
        spec = json.loads(episode["id"])
        url = spec.get("url") or ""
        ua = spec.get("ua") or ""
        for parse in spec.get("parses") or []:
            timestamp = str(int(time.time()))
            target = (
                f"{_normalize_scheme(parse, 'http')}{url}"
                f"&sign={self._sign(timestamp)}&timestamp={timestamp}"
            )
            try:
                _, data = self.http.get(target, {"Referer": ""})
                answer = json.loads(data.decode("utf-8"))
                candidate = str(answer.get("url") or "")
                if answer.get("UA"):
                    ua = str(answer["UA"])
                if candidate and not re.search(
                    r"url=http|\.js|\.css|\.html", candidate, re.I
                ) and self.MEDIA_RE.search(candidate):
                    url = candidate
                    break
            except (Error, ValueError):
                continue
        if not url.startswith("http"):
            raise Error("热播线路没有返回有效媒体地址")
        headers = {"User-Agent": ua} if ua else {}
        return url_http(_normalize_scheme(url, "https")), headers


class BttwooAdapter(Adapter):
    """比特影视 (csp_Bttwoo / csp_BttwooGuard) HTML + HMAC 播放签名适配器。"""

    name = "bttwoo"
    DEFAULT_HOST = "https://www.bttwo.life/"
    UA = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )
    KEY = b"nbmovie2024secretkey"
    CARD_RE = re.compile(
        r'<div[^>]*class="[^"]*group relative[^"]*"[^>]*>(.*?)</a>\s*</div>',
        re.S,
    )
    EPISODE_RE = re.compile(
        r'<a\s+[^>]*href="/(play/[^"]+)"[^>]*@click\.prevent="handleEpisodeClick\([^)]*\'(\d+)\'[^)]*\)"[^>]*>(.*?)</a>',
        re.S,
    )

    def __init__(self, site_dict, http, origin=""):
        super().__init__(site_dict, http, origin)
        raw = self.ext
        if isinstance(raw, str):
            try:
                raw = json.loads(raw or "{}")
            except ValueError:
                raw = {}
        host = (
            raw.get("siteUrl") if isinstance(raw, dict) else None
        ) or self.DEFAULT_HOST
        self.host = host.rstrip("/") + "/"

    def _page(self, url, referer=None):
        headers = {"User-Agent": self.UA}
        if referer:
            headers["Referer"] = referer
        _, data = self.http.get(url, headers)
        return data.decode("utf-8", errors="replace")

    def search(self, word, page=1):
        html = self._page(f"{self.host}search?q={quote(word, safe='')}")
        results = []
        seen = set()
        # 搜索页每个卡片在 <div ... data-vod-id ...> 内含 href="/play/..." 与 alt="..."
        for m in re.finditer(
            r'<div[^>]*data-vod-id[^>]*>(.*?)</div>\s*</div>', html, re.S
        ):
            block = m[1]
            if re.search(r">\s*VIP\s*<", block):
                continue
            href = re.search(r'href="/(play/[^"]+)"', block)
            alt = re.search(r'<img[^>]*alt="([^"]+)"', block)
            if not href or not alt:
                continue
            vid = href[1]
            if vid in seen:
                continue
            seen.add(vid)
            results.append(
                {
                    "id": vid,
                    "title": unescape(alt[1]).strip(),
                    "year": "",
                    "actors": "",
                    "language": "",
                    "area": "",
                    "remarks": "",
                    "reported_total": "",
                }
            )
        if not results:
            for href, alt in re.findall(
                r'href="/(play/[^"]+)"[^>]*>.*?<img[^>]*alt="([^"]+)"', html, re.S
            ):
                if href in seen:
                    continue
                seen.add(href)
                results.append(
                    {
                        "id": href,
                        "title": unescape(alt).strip(),
                        "year": "",
                        "actors": "",
                        "language": "",
                        "area": "",
                        "remarks": "",
                        "reported_total": "",
                    }
                )
        return {"page": 1, "pages": 1, "results": results}

    def detail(self, video):
        from .sources import normalize_year, number

        page_url = urljoin(self.host, video.lstrip("/"))
        html = self._page(page_url, page_url)
        h1 = re.search(r"<h1[^>]*>(.*?)</h1>", html, re.S)
        if not h1:
            raise Error("比特站点没有返回该剧集页面")
        title = _strip_tags(h1[1])
        year_m = re.search(r"(?:年份|年代)[^0-9]{0,20}(\d{4})", html)
        actor_m = re.search(
            r"主演\s*</div>\s*<div[^>]*>(.*?)</div>", html, re.S
        )
        lang_m = re.search(r"语言\s*</div>\s*<div[^>]*>(.*?)</div>", html, re.S)
        area_m = re.search(r"地区\s*</div>\s*<div[^>]*>(.*?)</div>", html, re.S)
        userlink_m = re.search(r"userlink:'([^']*)'", html)
        userlink = userlink_m[1] if userlink_m else ""

        line_names = {}
        for idx, name in re.findall(
            r"@click=\"switchLine\((\d+)\)\"[^>]*>(.*?)</button>", html, re.S
        ):
            clean = _strip_tags(name)
            if clean:
                line_names[int(idx)] = clean

        grouped = {}
        for m in re.finditer(r"<a\s+([^>]*handleEpisodeClick[^>]*)>(.*?)</a>", html, re.S):
            attrs, inner = m[1], m[2]
            href_m = re.search(r'href="/(play/[^"]+)"', attrs)
            click_m = re.search(r"handleEpisodeClick\(.*?,\s*'(\d+)'", attrs)
            line_m = re.search(r'data-line="(\d+)"', attrs)
            if not href_m or not click_m:
                continue
            line_idx = int(line_m[1]) if line_m else 1
            label_m = re.search(r'<span[^>]*x-show[^>]*>(.*?)</span>', inner, re.S)
            label = _strip_tags(label_m[1] if label_m else inner) or "正片"
            payload = json.dumps(
                {
                    "play_id": click_m[1],
                    "userlink": userlink,
                    "playUrl": href_m[1],
                },
                ensure_ascii=False,
            )
            grouped.setdefault(line_idx, []).append(
                {"label": label, "number": number(label), "id": payload}
            )

        lines = [
            {
                "index": i,
                "name": line_names.get(line_idx, f"线路{line_idx}"),
                "episodes": eps,
            }
            for i, (line_idx, eps) in enumerate(sorted(grouped.items()), 1)
        ]
        return {
            "id": video,
            "title": title,
            "year": normalize_year(year_m[1] if year_m else ""),
            "actors": _strip_tags(actor_m[1])[:300] if actor_m else "",
            "language": _strip_tags(lang_m[1]) if lang_m else "",
            "area": _strip_tags(area_m[1]) if area_m else "",
            "remarks": "",
            "reported_total": len(lines[0]["episodes"]) if lines else "",
            "lines": lines,
        }

    @classmethod
    def _play_key(cls, userlink):
        if not userlink or userlink == "0":
            return "0"
        raw = userlink.encode("utf-8")
        xored = bytes(cls.KEY[i % len(cls.KEY)] ^ b for i, b in enumerate(raw))
        return base64.urlsafe_b64encode(xored).decode("ascii")

    def play(self, line, episode, max_height=0):
        spec = json.loads(episode["id"])
        video_slug = str(spec["playUrl"]).removeprefix("play/")
        play_id = str(spec["play_id"])
        ms = str(int(time.time() * 1000))
        sig = hmac.new(
            video_slug.encode("utf-8"),
            f"{play_id}:{ms}:{video_slug}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:32]
        k = self._play_key(spec.get("userlink", ""))
        url = (
            f"{self.host}video/play?p={play_id}&v={video_slug}"
            f"&q=1080&s={sig}&t={ms}&k={k}"
        )
        _, data = self.http.get(url, {"User-Agent": self.UA})
        try:
            answer = json.loads(data.decode("utf-8"))
        except ValueError as exc:
            raise Error("比特播放接口返回非 JSON 数据") from exc
        qualities = [
            q
            for q in ((answer.get("data") or {}).get("quality_urls") or [])
            if q.get("url") and not q.get("locked") and not q.get("isvip")
        ]
        if not qualities:
            raise Error("比特线路没有返回可用的播放地址")
        qualities.sort(key=lambda q: int(q.get("bitrate") or 0))
        if max_height:
            eligible = [
                q for q in qualities if int(q.get("bitrate") or 0) <= max_height
            ]
            chosen = eligible[-1] if eligible else qualities[0]
        else:
            chosen = qualities[-1]
        return url_http(str(chosen["url"])), {"User-Agent": self.UA}


ADAPTERS = {
    "csp_WenCai": WenCaiAdapter,
    "csp_JpysGuard": WenCaiAdapter,
    "csp_AppRJ": AppRJAdapter,
    "csp_AppTTGuard": AppRJAdapter,
    "csp_Bttwoo": BttwooAdapter,
    "csp_BttwooGuard": BttwooAdapter,
}

"""本地配置、文件写入和 HTTP 请求。"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import http.client
import json
import os
from pathlib import Path
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import re

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = ROOT / ".local" / "settings.json"
USER_AGENT = "okhttp/3.12.13"
TRANSIENT = {408, 425, 429, 500, 502, 503, 504}
PRIVATE_HEADERS = {"authorization", "cookie", "proxy-authorization"}


class Error(Exception):
    pass


class RefreshNeeded(Error):
    pass


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=path.parent,
        prefix=f".{path.name}.",
        delete=False,
    ) as file:
        temp = Path(file.name)
        try:
            json.dump(value, file, ensure_ascii=False, indent=2)
            file.write("\n")
            file.close()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def filename(value):
    clean = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "_", value).strip(" .")
    if not clean or clean in {".", ".."}:
        raise Error("文件名为空")
    return clean[:120]


@dataclass
class Config:
    path: Path
    data: dict

    @classmethod
    def load(cls, path):
        path = Path(path).expanduser().resolve()
        if not path.is_file():
            raise Error(f"请将 settings.example.json 复制到 {path} 并添加订阅")
        data = read_json(path)
        if not isinstance(data.get("subscriptions"), dict):
            raise Error("subscriptions 必须是对象")
        return cls(path, data)

    @property
    def output(self):
        value = self.data.get("output", ".local/downloads")
        return (ROOT / Path(value).expanduser()).resolve()

    @property
    def options(self):
        raw = self.data.get("download", {})
        settings = dict(workers=4, attempts=5, timeout=20, max_height=0)
        for key in settings:
            value = raw.get(key, settings[key])
            lower = 0 if key == "max_height" else 1
            if type(value) is not int or value < lower:
                raise Error(f"download.{key} 必须是大于等于 {lower} 的整数")
            settings[key] = value
        return settings


def url_http(value):
    parts = urlsplit(value)
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.username is not None
    ):
        raise Error("媒体和远程接口必须使用 HTTP(S) 地址")
    host = (
        "[" + parts.hostname + "]"
        if ":" in parts.hostname
        else parts.hostname.encode("idna").decode("ascii")
    )
    return urlunsplit(
        (
            parts.scheme,
            host + (f":{parts.port}" if parts.port else ""),
            quote(parts.path, safe="/%:@!$&'()*+,;=-._~"),
            quote(parts.query, safe="=&?%/:+;,@!$'()*[]-._~"),
            "",
        )
    )


def public_headers(headers):
    return {k: v for k, v in headers.items() if k.lower() not in PRIVATE_HEADERS}


class Redirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        previous = urlsplit(req.full_url)
        current = urlsplit(newurl)
        target = super().redirect_request(req, fp, code, msg, headers, url_http(newurl))
        if target is not None and (
            previous.scheme,
            previous.hostname,
            previous.port,
        ) != (current.scheme, current.hostname, current.port):
            for key in list(target.headers):
                if key.lower() in PRIVATE_HEADERS:
                    target.remove_header(key)
        return target


def retry_after(value, attempt):
    if value and value.strip().isdigit():
        return min(int(value), 30)
    return min(0.5 * 2**attempt, 12)


class HTTP:
    def __init__(self, options=None):
        options = options or {}
        self.attempts = options.get("attempts", 5)
        self.timeout = options.get("timeout", 20)

    @contextmanager
    def open(self, url, headers=None):
        req = Request(
            url_http(url),
            headers={
                "User-Agent": USER_AGENT,
                "Accept-Encoding": "identity",
                **(headers or {}),
            },
        )
        with build_opener(Redirects()).open(req, timeout=self.timeout) as response:
            yield response

    def retry(self, url, action):
        host = urlsplit(url).hostname
        for attempt in range(self.attempts):
            delay = retry_after(None, attempt)
            try:
                return action()
            except HTTPError as exc:
                if exc.code in {401, 403, 410}:
                    raise RefreshNeeded(f"{host} 返回 HTTP {exc.code}") from None
                failure = f"{host} 返回 HTTP {exc.code}"
                delay = retry_after(exc.headers.get("Retry-After"), attempt)
                if exc.code not in TRANSIENT:
                    raise Error(failure) from None
            except (
                URLError,
                TimeoutError,
                ConnectionError,
                http.client.HTTPException,
            ) as exc:
                failure = f"{host} 连接或读取失败 ({type(exc).__name__})"
            if attempt + 1 < self.attempts:
                time.sleep(delay)
        raise Error(f"{failure}，已尝试 {self.attempts} 次")

    def get(self, url, headers=None, limit=16 * 1024 * 1024):
        def receive():
            with self.open(url, headers) as response:
                data = response.read(limit + 1)
                if len(data) > limit:
                    raise Error("配置或清单超过读取上限")
                declared = response.headers.get("Content-Length")
                if declared and int(declared) != len(data):
                    raise http.client.IncompleteRead(data, int(declared) - len(data))
                return response.url, data

        return self.retry(url, receive)

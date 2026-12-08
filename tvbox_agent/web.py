"""零依赖本地 Web 监控面板与 SSE 实时服务。"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import webbrowser

from . import jobs
from .common import Error, ROOT, read_json, timestamp, write_json

ASSET = Path(__file__).with_name("dashboard.html")
LOCAL_ORIGIN = re.compile(r"^https?://(?:127\.0\.0\.1|localhost)(?::\d+)?$", re.I)
LOCAL_HOST = re.compile(r"^(?:127\.0\.0\.1|localhost)(?::\d+)?$", re.I)


def build_overview(config):
    parent = jobs.state_root(config)
    rows = []
    stats = {
        "total_jobs": 0,
        "active": 0,
        "completed": 0,
        "failed": 0,
        "total_bytes": 0,
        "current_speed_kbps": 0.0,
    }
    if parent.is_dir():
        for folder in parent.glob("*"):
            if not (folder / "plan.json").is_file():
                continue
            snap = jobs.snapshot(folder)
            compact = jobs.compact_snapshot(snap)
            summary = compact["summary"]
            stats["total_jobs"] += 1
            st = compact["status"]
            if st in {"running", "starting"}:
                stats["active"] += 1
            elif st == "completed":
                stats["completed"] += 1
            elif st in {"failed", "interrupted"}:
                stats["failed"] += 1
            stats["total_bytes"] += summary["total_bytes"]
            if summary.get("current") and summary["current"].get("speed_kbps"):
                stats["current_speed_kbps"] = round(
                    stats["current_speed_kbps"] + summary["current"]["speed_kbps"], 1
                )
            rows.append(
                {
                    "id": compact["id"],
                    "status": compact["status"],
                    "stem": compact["plan"]["stem"],
                    "site": compact["plan"]["site"],
                    "line_name": compact["plan"]["line_name"],
                    "created": compact["plan"].get("created"),
                    "updated": compact["updated"],
                    "error": compact["error"],
                    "summary": summary,
                }
            )
    rows.sort(
        key=lambda r: (
            0 if r["status"] in {"running", "starting"} else 1,
            -(jobs._parse_iso(r.get("created")) or 0.0),
        )
    )
    return {
        "meta": {
            "proxy": config.proxy,
            "media_proxy": config.media_proxy,
            "output": str(config.output),
            "platform": sys.platform,
        },
        "stats": stats,
        "jobs": rows,
    }


def build_job_detail(config, ident):
    folder = jobs.work_dir(config, ident)
    snap = jobs.snapshot(folder)
    return {
        **snap,
        "id": snap["plan"]["id"],
        "summary": jobs.summarize(snap),
        "log_tail": jobs.read_log_tail(folder, lines=120),
    }


def _overview_signature(overview):
    return tuple(
        (
            j["id"],
            j["status"],
            j["updated"],
            j["summary"]["completed"],
            j["summary"]["total_bytes"],
            (j["summary"].get("current") or {}).get("speed_kbps"),
        )
        for j in overview["jobs"]
    )


def _open_folder(path):
    target = Path(path)
    if not target.is_dir():
        raise Error(f"输出目录尚未创建：{target}")
    opener = (
        "open"
        if sys.platform == "darwin"
        else "xdg-open"
        if shutil.which("xdg-open")
        else None
    )
    if not opener:
        raise Error("当前系统不支持打开目录")
    subprocess.Popen(
        [opener, str(target)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return {"opened": str(target)}


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, RequestHandlerClass, config):
        self.config = config
        self.stop_event = threading.Event()
        super().__init__(server_address, RequestHandlerClass)

    def shutdown(self):
        self.stop_event.set()
        super().shutdown()


def make_handler(config):
    html_bytes = ASSET.read_bytes()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            pass

        def _send(self, code, body, ctype="application/json; charset=utf-8"):
            data = (
                body
                if isinstance(body, bytes)
                else json.dumps(body, ensure_ascii=False).encode("utf-8")
            )
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _check_origin(self):
            origin = self.headers.get("Origin")
            if origin and not LOCAL_ORIGIN.fullmatch(origin.strip()):
                self._send(403, {"error": "拒绝非本机来源的写操作请求"})
                return False
            host = self.headers.get("Host", "")
            if host and not LOCAL_HOST.fullmatch(host.strip()):
                self._send(403, {"error": "拒绝非本机 Host 请求"})
                return False
            return True

        def _read_json_body(self):
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0:
                return {}
            if length > 64 * 1024:
                raise Error("请求体过大")
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            try:
                if path == "/":
                    return self._send(200, html_bytes, "text/html; charset=utf-8")
                if path == "/api/overview":
                    return self._send(200, build_overview(config))
                if path == "/api/events":
                    return self._stream_events()
                if path.startswith("/api/jobs/"):
                    ident = path.removeprefix("/api/jobs/").strip("/")
                    return self._send(200, build_job_detail(config, ident))
                return self._send(404, {"error": "接口不存在"})
            except Error as exc:
                code = 404 if "找不到任务" in str(exc) else 400
                return self._send(code, {"error": str(exc)})
            except Exception as exc:
                return self._send(500, {"error": str(exc)})

        def do_POST(self):
            if not self._check_origin():
                return
            path = self.path.split("?", 1)[0]
            parts = [p for p in path.split("/") if p]
            if len(parts) != 4 or parts[0] != "api" or parts[1] != "jobs":
                return self._send(404, {"error": "接口不存在"})
            ident, action = parts[2], parts[3]
            try:
                if action == "stop":
                    return self._send(200, jobs.stop(config, ident))
                if action == "retry":
                    return self._send(200, jobs.start(config, ident))
                if action == "verify":
                    body = self._read_json_body()
                    folder = jobs.work_dir(config, ident)
                    return self._send(200, jobs.audit(folder, bool(body.get("hash"))))
                if action == "open":
                    folder = jobs.work_dir(config, ident)
                    plan = read_json(folder / "plan.json")
                    return self._send(200, _open_folder(plan["output"]))
                return self._send(404, {"error": "未知操作"})
            except Error as exc:
                code = 404 if "找不到任务" in str(exc) else 400
                return self._send(code, {"error": str(exc)})
            except ValueError:
                return self._send(400, {"error": "JSON 请求体无效"})

        def _stream_events(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            stop_event = self.server.stop_event
            last_sig = None
            last_ping = time.monotonic()
            try:
                while not stop_event.is_set():
                    overview = build_overview(config)
                    sig = _overview_signature(overview)
                    if sig != last_sig:
                        payload = json.dumps(overview, ensure_ascii=False)
                        self.wfile.write(
                            f"event: overview\ndata: {payload}\n\n".encode("utf-8")
                        )
                        self.wfile.flush()
                        last_sig = sig
                        last_ping = time.monotonic()
                    elif time.monotonic() - last_ping >= 15.0:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        last_ping = time.monotonic()
                    interval = 0.8 if overview["stats"]["active"] > 0 else 2.5
                    if stop_event.wait(interval):
                        break
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    return Handler


def create_server(config, host="127.0.0.1", port=8765, fallback_free_port=True):
    handler = make_handler(config)
    try:
        return DashboardServer((host, port), handler, config)
    except OSError:
        if not fallback_free_port or port == 0:
            raise
        return DashboardServer((host, 0), handler, config)


def _ui_paths(config):
    root = jobs.state_root(config)
    return root / "ui.json", root / "ui.lock", root / "ui.log"


def _port_open(host, port):
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def ui_status(config):
    info_file, _, _ = _ui_paths(config)
    if not info_file.is_file():
        return {"status": "stopped"}
    try:
        info = read_json(info_file)
    except (OSError, ValueError):
        return {"status": "stopped"}
    pid = info.get("pid")
    host = info.get("host", "127.0.0.1")
    port = info.get("port")
    if jobs.process_alive(pid) and type(port) is int and _port_open(host, port):
        return {"status": "running", **info}
    return {"status": "stopped"}


def ui_run_foreground(config, host="127.0.0.1", port=8765, open_browser=False):
    info_file, _, _ = _ui_paths(config)
    server = create_server(config, host, port, fallback_free_port=True)
    bound_host, bound_port = server.server_address[:2]
    url = f"http://{bound_host}:{bound_port}"
    write_json(
        info_file,
        {
            "pid": os.getpid(),
            "host": bound_host,
            "port": bound_port,
            "url": url,
            "started_at": timestamp(),
        },
    )

    def handle_signal(signum, frame):
        server.stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, handle_signal)
        signal.signal(signal.SIGINT, handle_signal)

    if open_browser:
        threading.Timer(0.25, lambda: webbrowser.open(url)).start()
    print(f"TVBox Web 控制台已启动: {url}", flush=True)
    try:
        server.serve_forever(poll_interval=0.4)
    finally:
        server.server_close()
        info_file.unlink(missing_ok=True)


def ui_start_daemon(config, host="127.0.0.1", port=8765, open_browser=False):
    info_file, lock_file, log_file = _ui_paths(config)
    with jobs.lock(lock_file, wait=True):
        current = ui_status(config)
        if current["status"] == "running":
            if open_browser:
                webbrowser.open(current["url"])
            return current
        info_file.unlink(missing_ok=True)
        log_file.parent.mkdir(parents=True, exist_ok=True)
        with log_file.open("ab") as log:
            process = subprocess.Popen(
                [
                    sys.executable,
                    str(ROOT / "run_tvbox.py"),
                    "--config",
                    str(config.path),
                    "_ui_server",
                    "--host",
                    host,
                    "--port",
                    str(port),
                ],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
            )
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        current = ui_status(config)
        if current["status"] == "running" and current.get("pid") == process.pid:
            if open_browser:
                webbrowser.open(current["url"])
            return current
        if not jobs.process_alive(process.pid):
            break
        time.sleep(0.08)
    raise Error("Web 控制台启动失败，请检查 ui.log")


def ui_stop_daemon(config):
    info_file, lock_file, _ = _ui_paths(config)
    with jobs.lock(lock_file, wait=True):
        current = ui_status(config)
        pid = current.get("pid")
        if current["status"] == "running" and pid:
            try:
                os.killpg(pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline and jobs.process_alive(pid):
                time.sleep(0.08)
        info_file.unlink(missing_ok=True)
    return {"status": "stopped"}

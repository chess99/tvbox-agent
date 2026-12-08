import base64
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from tvbox_agent.common import Error, HTTP
from tvbox_agent.jobs import index_episodes
from tvbox_agent.media import download_file, make_playlist
from tvbox_agent.sources import config_json

ROOT = Path(__file__).resolve().parent.parent


class ConfigurationTests(unittest.TestCase):
    def test_subscription_wrappers(self):
        nested = b'{//comment\n"sites":[{"name":"example // /*","api":"https://example.invalid","type":1,},],}'
        envelope = b"\xff\xd8xyz\xff\xd9Abcd1234**" + base64.b64encode(nested)
        self.assertEqual(config_json(nested), config_json(envelope))
        self.assertEqual(config_json(nested)["sites"][0]["name"], "example // /*")

    def test_episode_count_rejects_gap(self):
        with self.assertRaisesRegex(Error, "缺集"):
            index_episodes(
                {
                    "episodes": [
                        {"number": 1, "label": "第1集"},
                        {"number": 3, "label": "第3集"},
                    ]
                },
                3,
            )

    def test_hls_uses_sequence_and_ranges(self):
        source = (
            "#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:27\n#EXTINF:4,\n#EXT-X-BYTERANGE:30@5\np.ts\n"
            "#EXTINF:4,\n#EXT-X-BYTERANGE:30\np.ts\n#EXT-X-ENDLIST\n"
        )
        parsed = make_playlist(source, "https://example.invalid/video.m3u8", "")
        self.assertEqual(
            [part.byte_range for part in parsed.parts], [(5, 34), (35, 64)]
        )
        self.assertIn("#EXT-X-MEDIA-SEQUENCE:27", parsed.content)
        self.assertNotIn("#EXT-X-BYTERANGE", parsed.content)


@unittest.skipUnless(
    shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 FFmpeg 与 ffprobe"
)
class DownloadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix="tvbox-workspace-test-")
        cls.root = Path(cls.temporary.name)
        try:
            cls.server = ThreadingHTTPServer(("127.0.0.1", 0), cls.handler())
        except PermissionError:
            cls.temporary.cleanup()
            raise RuntimeError("测试需要连接本机回环地址")
        cls.address = f"http://127.0.0.1:{cls.server.server_port}"
        cls.requests = Counter()
        cls.ranges = []
        cls.offline = set()
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cmd = [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x96:rate=12",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440",
            "-t",
            "5",
            "-c:v",
            "libx264",
            "-g",
            "12",
            "-c:a",
            "aac",
            "-y",
            str(cls.root / "original.mp4"),
        ]
        subprocess.run(cmd, check=True, capture_output=True)
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-i",
                str(cls.root / "original.mp4"),
                "-c",
                "copy",
                "-hls_time",
                "1",
                "-hls_playlist_type",
                "vod",
                str(cls.root / "episode.m3u8"),
            ],
            check=True,
            capture_output=True,
        )
        cls.direct = (cls.root / "original.mp4").read_bytes() + b"\0" * (
            2 * 1024 * 1024
        )
        cls.config = cls.root / "config.json"
        cls.config.write_text(
            json.dumps(
                {
                    "subscriptions": {"test": cls.address + "/box.json"},
                    "output": str(cls.root / "output"),
                    "state": str(cls.root / "jobs"),
                    "download": {"workers": 2, "attempts": 3, "timeout": 3},
                }
            )
        )

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.temporary.cleanup()

    @classmethod
    def handler(cls):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, data, ctype="application/json", status=200, headers=None):
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                parts = urlsplit(self.path)
                path = parts.path
                cls.requests[path] += 1
                if path in cls.offline:
                    return self.reply(b"not found", "text/plain", 404)
                if path == "/box.json":
                    return self.reply(
                        json.dumps(
                            {"urls": [{"name": "子仓", "url": "index.json"}]}
                        ).encode()
                    )
                if path == "/index.json":
                    return self.reply(
                        json.dumps(
                            {
                                "sites": [
                                    {
                                        "key": "demo",
                                        "name": "示例",
                                        "type": 1,
                                        "api": cls.address + "/api",
                                    }
                                ]
                            }
                        ).encode()
                    )
                if path == "/api":
                    return self.reply(
                        json.dumps(
                            {
                                "list": [
                                    {
                                        "vod_id": 123,
                                        "vod_name": "测试剧",
                                        "vod_year": "2026",
                                        "vod_actor": "测试演员",
                                        "vod_play_from": "测试线",
                                        "vod_play_url": "第1集$"
                                        + cls.address
                                        + "/episode.m3u8",
                                    }
                                ]
                            },
                            ensure_ascii=False,
                        ).encode()
                    )
                if path == "/file.mp4":
                    cls.ranges.append(self.headers.get("Range"))
                    if cls.requests[path] == 1:
                        self.send_response(200)
                        self.send_header("Content-Type", "video/mp4")
                        self.send_header("Content-Length", str(len(cls.direct)))
                        self.send_header("ETag", '"fixture"')
                        self.end_headers()
                        self.wfile.write(cls.direct[: 1024 * 1024 + 4096])
                        self.connection.shutdown(socket.SHUT_WR)
                        self.close_connection = True
                        return
                    value = self.headers.get("Range")
                    if value:
                        offset = int(value[6:-1])
                        return self.reply(
                            cls.direct[offset:],
                            "video/mp4",
                            206,
                            {
                                "Content-Range": f"bytes {offset}-{len(cls.direct) - 1}/{len(cls.direct)}",
                                "ETag": '"fixture"',
                            },
                        )
                    return self.reply(
                        cls.direct, "video/mp4", headers={"ETag": '"fixture"'}
                    )
                file = cls.root / path.lstrip("/")
                if file.is_file():
                    if file.name == "episode0.ts" and cls.requests[path] == 1:
                        return self.reply(
                            b"temporarily unavailable",
                            "text/plain",
                            503,
                            {"Retry-After": "0"},
                        )
                    return self.reply(
                        file.read_bytes(),
                        "application/vnd.apple.mpegurl"
                        if file.suffix == ".m3u8"
                        else "video/mp2t",
                    )
                return self.reply(b"not found", "text/plain", 404)

        return Handler

    def cli(self, *args):
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                str(ROOT / "run_tvbox.py"),
                "--config",
                str(self.config),
                *args,
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=20,
        )
        return json.loads(result.stdout)

    def plan(self, *more):
        return self.cli(
            "plan",
            "--site",
            "test/子仓/demo",
            "--video",
            "123",
            "--line",
            "1",
            "--expected-episodes",
            "1",
            "--min-minutes",
            "0.06",
            "--review",
            "人工确认测试版本",
            *more,
        )

    def wait(self, id):
        deadline = time.monotonic() + 22
        while time.monotonic() < deadline:
            current = self.cli("status", id)
            if current["status"] in {"completed", "failed", "interrupted"}:
                return current
            time.sleep(0.15)
        self.fail("后台任务在测试时限内没有结束")

    def test_background_hls_and_fragment_retry(self):
        hits = self.cli("search", "测试剧")["sites"][0]["results"]
        self.assertEqual(hits[0]["year"], "2026")
        found = self.cli(
            "probe", "--site", "test/子仓/demo", "--video", "123", "--line", "1"
        )
        self.assertEqual(found["samples"][0]["sample_streams"][0]["height"], 96)
        ident = self.plan()["id"]
        self.assertEqual(self.cli("start", ident)["status"], "starting")
        result = self.wait(ident)
        self.assertEqual(result["status"], "completed", result)
        self.assertGreaterEqual(self.requests["/episode0.ts"], 2)
        self.assertTrue(self.cli("verify", ident, "--hash")["complete"])
        self.assertEqual(self.cli("retry", ident)["status"], "completed")

    def test_short_manifest_fails_and_never_publishes(self):
        ident = self.cli(
            "plan",
            "--site",
            "test/子仓/demo",
            "--video",
            "123",
            "--line",
            "1",
            "--expected-episodes",
            "1",
            "--min-minutes",
            "40",
            "--title",
            "太短",
            "--review",
            "测试门槛",
        )["id"]
        self.cli("start", ident)
        result = self.wait(ident)
        self.assertEqual(result["status"], "failed", result)
        self.assertIn("低于审核下限", result["episodes"]["1"]["error"])
        self.assertFalse(list((self.root / "output" / "太短 (2026)").glob("*.mp4")))

    def test_retry_reuses_downloaded_hls_fragments(self):
        playlist = (self.root / "episode.m3u8").read_text().splitlines()
        names = ["/" + line for line in playlist if line and not line.startswith("#")]
        ident = self.plan("--title", "重试测试")["id"]
        self.offline.add(names[-1])
        try:
            self.cli("start", ident)
            self.assertEqual(self.wait(ident)["status"], "failed")
        finally:
            self.offline.discard(names[-1])
        first_fragment_requests = self.requests[names[0]]
        self.cli("retry", ident)
        result = self.wait(ident)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(self.requests[names[0]], first_fragment_requests)

    def test_http_resume_validates_range_and_digest(self):
        dest = self.root / "direct"
        dest.mkdir()
        output, info, suffix = download_file(
            HTTP({"attempts": 3, "timeout": 3}), self.address + "/file.mp4", {}, dest, 4
        )
        self.assertEqual(suffix, "mp4")
        self.assertEqual(output.read_bytes(), self.direct)
        self.assertEqual(self.ranges, [None, f"bytes={1024 * 1024 + 4096}-"])

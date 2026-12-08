import base64
from collections import Counter
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from tvbox_agent import web
from tvbox_agent.adapters import AppRJAdapter, BttwooAdapter, WenCaiAdapter
from tvbox_agent.common import Config, Error, HTTP
from tvbox_agent.jobs import index_episodes, publish_candidate, summarize
from tvbox_agent.media import download_file, download_hls, extract_sample, inspect_file, inspect_hls, make_playlist
from tvbox_agent.sources import config_json, normalize_year, number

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

    def test_hls_keeps_original_iv_and_initialization_key_after_a_cut(self):
        source = (
            '#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:27\n'
            '#EXT-X-KEY:METHOD=AES-128,URI="init.key",IV=0x0011\n'
            '#EXT-X-MAP:URI="init.mp4"\n'
            '#EXT-X-KEY:METHOD=AES-128,URI="video.key"\n'
            '#EXTINF:4,\nfirst.m4s\n#EXT-X-DISCONTINUITY\n'
            '#EXT-X-KEY:METHOD=AES-128,URI="rotated.key"\n'
            '#EXTINF:1,\nshort.m4s\n#EXT-X-DISCONTINUITY\n'
            '#EXTINF:4,\nlast.m4s\n'
            '#EXT-X-KEY:METHOD=NONE\n#EXTINF:4,\nclear.m4s\n#EXT-X-ENDLIST\n'
        )
        parsed = make_playlist(source, "https://example.invalid/video.m3u8", "")
        content, parts, duration = parsed.render({1})
        self.assertEqual(duration, 12)
        self.assertIn(f"IV=0x{27:032x}", content)
        self.assertIn(f"IV=0x{29:032x}", content)
        self.assertNotIn(f"IV=0x{28:032x}", content)
        self.assertIn("#EXT-X-KEY:METHOD=NONE", content)
        self.assertEqual(
            {p.url.rsplit('/', 1)[1] for p in parts},
            {"init.key", "init.mp4", "video.key", "rotated.key", "first.m4s", "last.m4s", "clear.m4s"},
        )
        last = parsed.sections[-1].segments[0]
        mini, refs, _ = parsed.render_segments([[last]], ["#EXTM3U"])
        self.assertLess(mini.index("IV=0x0011"), mini.index("#EXT-X-MAP"))
        self.assertLess(mini.index("#EXT-X-MAP"), mini.index(f"IV=0x{29:032x}"))
        self.assertEqual(len(refs), 4)

    def test_year_and_episode_normalization(self):
        self.assertEqual(normalize_year("2001-10-15"), "2001")
        self.assertEqual(normalize_year(" 2025 "), "2025")
        self.assertEqual(number("第01集(蓝光)"), 1)
        self.assertEqual(number("第12话 [1080P]"), 12)
        self.assertEqual(number("S01E03"), 3)
        self.assertIsNone(number("4K高清"))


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
        cls.queries = []
        cls.ranges = []
        cls.offline = set()
        cls.holds = {}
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
            "8",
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
        # 合成 1 秒不同分辨率与帧率的广告分片用于测试中插广告剔除
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=320x180:rate=30",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=880",
                "-t",
                "1",
                "-c:v",
                "libx264",
                "-g",
                "15",
                "-c:a",
                "aac",
                "-f",
                "mpegts",
                "-y",
                str(cls.root / "ad.ts"),
            ],
            check=True,
            capture_output=True,
        )
        orig_lines = (cls.root / "episode.m3u8").read_text().splitlines()
        ad_lines = []
        inserted = False
        for line in orig_lines:
            if not inserted and line == "episode2.ts":
                ad_lines.append(line)
                ad_lines.extend(
                    [
                        "#EXT-X-DISCONTINUITY",
                        "#EXTINF:1.000000,",
                        "ad.ts",
                        "#EXT-X-DISCONTINUITY",
                    ]
                )
                inserted = True
            else:
                ad_lines.append(line)
        (cls.root / "ad_episode.m3u8").write_text("\n".join(ad_lines) + "\n")
        # 合成超过 6MB 且 moov 位于文件尾部的 MP4，测试远端 ffprobe/ffmpeg 回退
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=1280x720:rate=24",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440",
                "-t",
                "5",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-qp",
                "4",
                "-c:a",
                "aac",
                "-y",
                str(cls.root / "tail_moov.mp4"),
            ],
            check=True,
            capture_output=True,
        )
        cls.tail_moov = (cls.root / "tail_moov.mp4").read_bytes()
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
                try:
                    self.wfile.write(data)
                except BrokenPipeError:
                    pass

            def do_GET(self):
                parts = urlsplit(self.path)
                path = parts.path
                cls.requests[path] += 1
                cls.queries.append((path, parts.query))
                if path in cls.holds:
                    entered, release = cls.holds[path]
                    entered.set()
                    release.wait(5)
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
                                    },
                                    {
                                        "key": "t4demo",
                                        "name": "T4示例",
                                        "type": 4,
                                        "api": cls.address + "/t4",
                                    },
                                ]
                            }
                        ).encode()
                    )
                if path == "/t4":
                    qs = parse_qs(parts.query)
                    if "wd" in qs:
                        return self.reply(
                            json.dumps(
                                {
                                    "list": [
                                        {
                                            "vod_id": 456,
                                            "vod_name": "T4剧",
                                            "vod_year": "2024",
                                        }
                                    ]
                                },
                                ensure_ascii=False,
                            ).encode()
                        )
                    return self.reply(
                        json.dumps(
                            {
                                "list": [
                                    {
                                        "vod_id": 456,
                                        "vod_name": "T4剧",
                                        "vod_year": "2024",
                                        "vod_play_from": "线路A",
                                        "vod_play_url": "第1集$ep1",
                                    }
                                ]
                            },
                            ensure_ascii=False,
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
                                        "vod_play_from": "测试线$$$广告线",
                                        "vod_play_url": "第1集$"
                                        + cls.address
                                        + "/episode.m3u8$$$第1集$"
                                        + cls.address
                                        + "/ad_episode.m3u8",
                                    }
                                ]
                            },
                            ensure_ascii=False,
                        ).encode()
                    )
                if path == "/tail_moov.mp4":
                    total = len(cls.tail_moov)
                    value = self.headers.get("Range")
                    if value and value.startswith("bytes="):
                        start_s, _, end_s = value[6:].partition("-")
                        start = int(start_s)
                        end = int(end_s) if end_s else total - 1
                        end = min(end, total - 1)
                        return self.reply(
                            cls.tail_moov[start : end + 1],
                            "video/mp4",
                            206,
                            {
                                "Content-Range": f"bytes {start}-{end}/{total}",
                                "Accept-Ranges": "bytes",
                            },
                        )
                    return self.reply(
                        cls.tail_moov, "video/mp4", headers={"Accept-Ranges": "bytes"}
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
            env={**os.environ, "TVBOX_NO_NOTIFY": "1"},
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
            if current["status"] in {"completed", "failed", "interrupted", "stopped"}:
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

    def test_direct_proxy_ignores_environment_proxy(self):
        old_http = os.environ.get("HTTP_PROXY")
        old_https = os.environ.get("HTTPS_PROXY")
        os.environ["HTTP_PROXY"] = "http://127.0.0.1:1"
        os.environ["HTTPS_PROXY"] = "http://127.0.0.1:1"
        try:
            _, data = HTTP({"attempts": 1, "timeout": 3}, proxy="direct").get(
                self.address + "/box.json"
            )
            self.assertIn(b"index.json", data)
        finally:
            if old_http is None:
                os.environ.pop("HTTP_PROXY", None)
            else:
                os.environ["HTTP_PROXY"] = old_http
            if old_https is None:
                os.environ.pop("HTTPS_PROXY", None)
            else:
                os.environ["HTTPS_PROXY"] = old_https

    def test_hls_ad_stripping_probe_and_download(self):
        probed = self.cli(
            "probe", "--site", "test/子仓/demo", "--video", "123", "--line", "2"
        )
        sample = probed["samples"][0]
        self.assertTrue(self.plan()["strip_ads"])
        self.assertFalse(self.plan("--keep-ads")["strip_ads"])
        self.assertTrue(self.plan("--strip-ads")["strip_ads"])
        self.assertEqual(sample["discontinuities"], 2)
        self.assertTrue(
            any(c["is_ad_mismatch"] for c in sample["discontinuity_candidates"])
        )
        dest = self.root / "adstrip"
        dest.mkdir()
        output, info = download_hls(
            HTTP({"attempts": 2, "timeout": 3}),
            self.address + "/ad_episode.m3u8",
            {},
            dest,
            2,
            4.0,
            strip_ads=True,
        )
        self.assertEqual(info.get("stripped_ad_segments"), 1)
        video_stream = next(
            s for s in info["streams"] if s["codec_type"] == "video"
        )
        self.assertEqual((video_stream["width"], video_stream["height"]), (160, 96))
        self.assertLess(float(info["format"]["duration"]), 8.6)

    @unittest.skipUnless(shutil.which("openssl"), "需要 OpenSSL 生成 AES-128 测试数据")
    def test_encrypted_hls_ad_cut_and_late_sample(self):
        raw = (self.root / "ad_episode.m3u8").read_text().splitlines()
        keys = [bytes(range(16)), bytes(range(16, 32))]
        for index, key in enumerate(keys):
            (self.root / f"fixture-{index}.key").write_bytes(key)
        lines = []
        sequence = 27
        for line in raw:
            if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
                lines.append(f"#EXT-X-MEDIA-SEQUENCE:{sequence}")
            elif line and not line.startswith("#"):
                key_index = int(sequence >= 31)
                if sequence in {27, 31}:
                    lines.append(f'#EXT-X-KEY:METHOD=AES-128,URI="fixture-{key_index}.key"')
                encrypted = f"encrypted-{sequence}.ts"
                subprocess.run(
                    ["openssl", "enc", "-aes-128-cbc", "-K", keys[key_index].hex(),
                     "-iv", f"{sequence:032x}", "-in", str(self.root / line),
                     "-out", str(self.root / encrypted)],
                    capture_output=True, check=True,
                )
                lines.append(encrypted)
                sequence += 1
            else:
                lines.append(line)
        (self.root / "encrypted.m3u8").write_text("\n".join(lines) + "\n")
        http = HTTP({"attempts": 2, "timeout": 3})
        url = self.address + "/encrypted.m3u8"
        result = inspect_hls(http, url, {})
        self.assertIn("sample_streams", result, result)
        self.assertTrue(any(s["codec_type"] == "video" for s in result["sample_streams"]))
        self.assertEqual(result["suspected_ad_seconds"], 1)
        dest = self.root / "encrypted-output"
        dest.mkdir()
        _, info = download_hls(http, url, {}, dest, 2, 4.0, strip_ads=True)
        self.assertEqual(info["stripped_ad_segments"], 1)
        edited = (dest / "index.m3u8").read_text()
        self.assertNotIn(f"IV=0x{30:032x}", edited)
        self.assertIn(f"IV=0x{31:032x}", edited)
        sample = extract_sample(http, url, {}, dest / "sample", at_seconds=2, duration=2)
        self.assertGreater(Path(sample["frame"]).stat().st_size, 0)
        self.assertGreater(Path(sample["audio"]).stat().st_size, 0)

    def test_compact_show_sample_stop_cache_and_t4_search(self):
        compact = self.cli("show", "--site", "test/子仓/demo", "--video", "123")
        self.assertNotIn("episodes", compact["lines"][0])
        self.assertEqual(compact["lines"][0]["range"], "1")
        full = self.cli("show", "--site", "test/子仓/demo", "--video", "123", "--full")
        self.assertEqual(len(full["lines"][0]["episodes"]), 1)

        sampled = self.cli(
            "sample",
            "--site",
            "test/子仓/demo",
            "--video",
            "123",
            "--line",
            "1",
            "--duration",
            "2",
        )
        self.assertTrue(Path(sampled["frame"]).stat().st_size > 0)
        self.assertTrue(Path(sampled["audio"]).stat().st_size > 0)

        before_box = self.requests["/box.json"]
        self.cli("sources")
        self.assertEqual(self.requests["/box.json"], before_box)
        self.cli("sources", "--refresh")
        self.assertGreater(self.requests["/box.json"], before_box)

        self.cli("search", "T4", "--site", "test/子仓/t4demo")
        t4_queries = [q for p, q in self.queries if p == "/t4"]
        self.assertTrue(t4_queries)
        self.assertNotIn("ac=detail", t4_queries[-1])

        ident = self.plan("--title", "停止测试")["id"]
        entered, release = threading.Event(), threading.Event()
        self.holds["/episode0.ts"] = entered, release
        try:
            self.cli("start", ident)
            self.assertTrue(entered.wait(5))
            stopped = self.cli("stop", ident)
            self.assertEqual(stopped["status"], "stopping")
        finally:
            release.set()
            self.holds.pop("/episode0.ts", None)
        self.assertEqual(self.wait(ident)["status"], "stopped")
        self.cli("retry", ident)
        self.assertEqual(self.wait(ident)["status"], "completed")

    def test_tail_moov_http_inspect_and_sample(self):
        self.assertGreater(len(self.tail_moov), 6 * 1024 * 1024)
        http = HTTP({"attempts": 2, "timeout": 3}, proxy="direct")
        url = self.address + "/tail_moov.mp4"
        info = inspect_file(http, url, {})
        self.assertTrue(info["range"])
        self.assertTrue(
            any(s["codec_type"] == "video" for s in info.get("sample_streams", []))
        )
        self.assertGreater(info.get("sample_duration_seconds", 0), 4.0)
        sample_dir = self.root / "tail_sample"
        sampled = extract_sample(http, url, {}, sample_dir, at_seconds=1.0, duration=2.0)
        self.assertGreater(Path(sampled["frame"]).stat().st_size, 0)
        self.assertGreater(Path(sampled["audio"]).stat().st_size, 0)


class AdapterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), cls.handler())
        cls.address = f"http://127.0.0.1:{cls.server.server_port}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    @classmethod
    def handler(cls):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, payload, ctype="application/json"):
                body = (
                    payload.encode("utf-8")
                    if isinstance(payload, str)
                    else json.dumps(payload, ensure_ascii=False).encode("utf-8")
                )
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_HEAD(self):
                self.send_response(200)
                self.end_headers()

            def do_GET(self):
                parts = urlsplit(self.path)
                qs = parse_qs(parts.query)
                if parts.path == "/api/mw-movie/anonymous/video/searchByWord":
                    return self.reply(
                        {
                            "data": {
                                "result": {
                                    "total": 1,
                                    "list": [
                                        {
                                            "vodId": 131030,
                                            "vodName": "寻秦记2001",
                                            "vodYear": "2001",
                                            "vodLang": "粤语",
                                        }
                                    ],
                                }
                            }
                        }
                    )
                if parts.path == "/api/mw-movie/anonymous/video/detail":
                    return self.reply(
                        {
                            "data": {
                                "vodId": 131030,
                                "vodName": "寻秦记2001",
                                "vodYear": "2001",
                                "episodeList": [{"name": "1", "nid": 99}],
                            }
                        }
                    )
                if parts.path == "/api/mw-movie/anonymous/v2/video/episode/url":
                    return self.reply(
                        {
                            "data": {
                                "list": [
                                    {
                                        "resolutionName": "蓝光",
                                        "url": cls.address + "/wc.m3u8",
                                    }
                                ]
                            }
                        }
                    )
                if parts.path == "/search":
                    return self.reply(
                        '<div data-vod-id="1"><a href="/play/abc"><img alt="比特片"/></a></div>',
                        "text/html",
                    )
                if parts.path == "/play/abc":
                    return self.reply(
                        "<h1>比特片</h1><div>年份</div><div>2001</div>"
                        "<script>var x={userlink:'u1',};</script>"
                        "<a href=\"/play/abc\" @click.prevent=\"handleEpisodeClick($el.getAttribute('href'), '1017', 1, 1)\" data-line=\"1\">"
                        "<span x-show=\"showEpisode(1)\">第1集</span></a>",
                        "text/html",
                    )
                if parts.path == "/video/play":
                    expected = hmac.new(
                        b"abc",
                        f"1017:{qs['t'][0]}:abc".encode(),
                        hashlib.sha256,
                    ).hexdigest()[:32]
                    if qs["s"][0] != expected:
                        return self.reply({"code": 403})
                    return self.reply(
                        {
                            "code": 200,
                            "data": {
                                "quality_urls": [
                                    {"bitrate": 1080, "url": cls.address + "/bt.mp4"}
                                ]
                            },
                        }
                    )
                if parts.path == "/parse":
                    return self.reply({"url": cls.address + "/rj.m3u8", "UA": "TestUA"})
                return self.reply({})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                if self.path == "/v3/home/search":
                    return self.reply(
                        {"data": {"list": [{"vod_id": 7, "vod_name": "热播剧", "vod_year": "2020"}]}}
                    )
                if self.path == "/v3/home/vod_details":
                    return self.reply(
                        {
                            "data": {
                                "vod_name": "热播剧",
                                "vod_year": "2020",
                                "vod_play_list": [
                                    {
                                        "name": "线1",
                                        "parse_urls": [cls.address + "/parse?url="],
                                        "urls": [{"name": "第1集", "url": "raw1"}],
                                    }
                                ],
                            }
                        }
                    )
                return self.reply({})

        return Handler

    def test_wencai_apprj_and_bttwoo_adapters(self):
        http = HTTP({"attempts": 1, "timeout": 3})

        wc = WenCaiAdapter({"ext": self.address}, http)
        self.assertEqual(wc.search("寻秦记")["results"][0]["id"], "131030")
        wc_detail = wc.detail("131030")
        self.assertEqual(wc_detail["lines"][0]["episodes"][0]["number"], 1)
        wc_url, _ = wc.play(wc_detail["lines"][0], wc_detail["lines"][0]["episodes"][0])
        self.assertTrue(wc_url.endswith("/wc.m3u8"))

        rj = AppRJAdapter({"ext": {"url": self.address}}, http)
        self.assertEqual(rj.search("热播剧")["results"][0]["id"], "7")
        rj_detail = rj.detail("7")
        rj_url, rj_hdr = rj.play(rj_detail["lines"][0], rj_detail["lines"][0]["episodes"][0])
        self.assertTrue(rj_url.endswith("/rj.m3u8"))
        self.assertEqual(rj_hdr["User-Agent"], "TestUA")

        bt = BttwooAdapter({"ext": {"siteUrl": self.address}}, http)
        self.assertEqual(bt.search("比特片")["results"][0]["id"], "play/abc")
        bt_detail = bt.detail("play/abc")
        self.assertEqual(bt_detail["year"], "2001")
        bt_url, _ = bt.play(bt_detail["lines"][0], bt_detail["lines"][0]["episodes"][0])
        self.assertTrue(bt_url.endswith("/bt.mp4"))


class DashboardAndPublishTests(unittest.TestCase):
    def test_zero_copy_publish_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cand = root / "video.mp4"
            temp = root / ".video.part"
            dest = root / "final.mp4"
            cand.write_bytes(b"payload-123")
            publish_candidate(cand, temp, dest)
            self.assertEqual(dest.read_bytes(), b"payload-123")
            self.assertEqual(cand.stat().st_ino, dest.stat().st_ino)
            with self.assertRaisesRegex(Error, "目标文件已存在"):
                publish_candidate(cand, temp, dest)

    def test_summarize_timing_and_eta(self):
        running_data = {
            "status": "running",
            "started_at": "2026-12-08T18:00:00+00:00",
            "updated": "2026-12-08T18:05:00+00:00",
            "plan": {
                "id": "0123456789ab",
                "created": "2026-12-08T18:00:00+00:00",
                "episodes": [1, 2, 3, 4],
            },
            "episodes": {
                "1": {"status": "completed", "size": 1024 * 1024 * 100},
                "2": {
                    "status": "downloading",
                    "bytes": 1024 * 1024 * 50,
                    "total_bytes": 1024 * 1024 * 100,
                    "speed_kbps": 10240.0,
                },
            },
        }
        s_run = summarize(running_data)
        self.assertEqual(s_run["progress_pct"], 37.5)
        self.assertIsNotNone(s_run["eta_seconds"])
        self.assertGreater(s_run["eta_seconds"], 0)

        done_data = {
            "status": "completed",
            "started_at": "2026-12-08T18:00:00+00:00",
            "finished_at": "2026-12-08T18:01:40+00:00",
            "updated": "2026-12-08T18:01:40+00:00",
            "plan": {
                "id": "0123456789ab",
                "created": "2026-12-08T18:00:00+00:00",
                "episodes": [1, 2],
            },
            "episodes": {
                "1": {"status": "completed", "size": 1024 * 1000},
                "2": {"status": "completed", "size": 1024 * 1000},
            },
        }
        s_done = summarize(done_data)
        self.assertEqual(s_done["progress_pct"], 100.0)
        self.assertEqual(s_done["elapsed_seconds"], 100.0)
        self.assertEqual(s_done["avg_speed_kbps"], 20.0)
        self.assertIsNone(s_done["eta_seconds"])

    def test_web_dashboard_api_sse_and_csrf(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "settings.json"
            out_dir = root / "downloads" / "测试剧 (2026)"
            out_dir.mkdir(parents=True)
            ep_file = out_dir / "测试剧 (2026).mp4"
            ep_file.write_bytes(b"abc123")
            job_id = "abcdef012345"
            job_dir = root / "jobs" / job_id
            job_dir.mkdir(parents=True)
            (job_dir / "plan.json").write_text(
                json.dumps(
                    {
                        "id": job_id,
                        "created": "2026-12-08T18:00:00+00:00",
                        "site": "test/demo",
                        "video": "1",
                        "line": 1,
                        "line_name": "线路1",
                        "expected_episodes": 1,
                        "episodes": [1],
                        "labels": {"1": "第1集"},
                        "stem": "测试剧 (2026)",
                        "output": str(out_dir),
                        "min_seconds": 60,
                        "max_height": 0,
                        "strip_ads": True,
                        "review": "确认版本",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (job_dir / "state.json").write_text(
                json.dumps(
                    {
                        "status": "completed",
                        "started_at": "2026-12-08T18:00:00+00:00",
                        "finished_at": "2026-12-08T18:00:10+00:00",
                        "updated": "2026-12-08T18:00:10+00:00",
                        "episodes": {
                            "1": {
                                "status": "completed",
                                "label": "第1集",
                                "file": str(ep_file),
                                "size": 6,
                                "sha256": hashlib.sha256(b"abc123").hexdigest(),
                                "duration_seconds": 120.0,
                                "streams": [],
                            }
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (job_dir / "worker.log").write_text("[02:00:10] E01 已验证\n", encoding="utf-8")
            cfg_path.write_text(
                json.dumps(
                    {
                        "subscriptions": {},
                        "state": str(root / "jobs"),
                        "output": str(root / "downloads"),
                    }
                ),
                encoding="utf-8",
            )
            cfg = Config.load(cfg_path)
            srv = web.create_server(cfg, "127.0.0.1", 0)
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            opener = build_opener(ProxyHandler({}))
            try:
                with opener.open(Request(base + "/"), timeout=5) as r:
                    self.assertEqual(r.status, 200)
                    self.assertIn(b"TVBox Agent", r.read())

                with opener.open(Request(base + "/api/overview"), timeout=5) as r:
                    ov = json.loads(r.read().decode("utf-8"))
                self.assertEqual(ov["meta"]["media_proxy"], "direct")
                self.assertEqual(ov["jobs"][0]["id"], job_id)

                with opener.open(Request(base + f"/api/jobs/{job_id}"), timeout=5) as r:
                    detail = json.loads(r.read().decode("utf-8"))
                self.assertIn("E01 已验证", detail["log_tail"][0])

                with opener.open(Request(base + "/api/events"), timeout=5) as r:
                    self.assertIn("text/event-stream", r.headers.get("Content-Type", ""))
                    event_line = r.readline().decode("utf-8")
                    data_line = r.readline().decode("utf-8")
                    self.assertEqual(event_line.strip(), "event: overview")
                    payload = json.loads(data_line.removeprefix("data: "))
                    self.assertEqual(payload["stats"]["completed"], 1)

                verify_req = Request(
                    base + f"/api/jobs/{job_id}/verify",
                    data=b'{"hash": true}',
                    headers={"Content-Type": "application/json", "Origin": base},
                    method="POST",
                )
                with opener.open(verify_req, timeout=5) as r:
                    v_res = json.loads(r.read().decode("utf-8"))
                self.assertTrue(v_res["complete"])

                for headers in ({}, {"Origin": "http://127.0.0.1:80"}):
                    request = Request(
                        base + f"/api/jobs/{job_id}/verify", data=b"{}",
                        headers={"Content-Type": "application/json", **headers},
                    )
                    with self.assertRaises(HTTPError) as ctx:
                        opener.open(request, timeout=5)
                    self.assertEqual(ctx.exception.code, 403)
                    ctx.exception.close()

                request = Request(base + "/api/overview", headers={"Host": "other.example"})
                with self.assertRaises(HTTPError) as ctx:
                    opener.open(request, timeout=5)
                self.assertEqual(ctx.exception.code, 403)
                ctx.exception.close()
            finally:
                srv.shutdown()
                srv.server_close()
                thread.join(timeout=3)

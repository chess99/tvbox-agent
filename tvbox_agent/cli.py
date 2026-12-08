"""面向 Agent 的 JSON 命令行。"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import sys
from urllib.request import getproxies

from . import jobs
from .common import Config, DEFAULT_CONFIG, Error, ROOT, filename
from .media import detect_media_kind, extract_sample, inspect_file, inspect_hls
from .sources import Catalog, summarize_line


def display(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def parser():
    cli = argparse.ArgumentParser(description="搜索 TVBox 订阅、核查候选、后台下载")
    cli.add_argument("--config", default=DEFAULT_CONFIG, type=Path, help="本地配置文件")
    sub = cli.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="创建 Git 忽略的本地配置")
    sources_cmd = sub.add_parser("sources", help="列出站点和可用的接口类型")
    sources_cmd.add_argument("--refresh", action="store_true", help="忽略缓存强制刷新订阅")
    sub.add_parser("doctor", help="检查 FFmpeg、ffprobe、代理和配置")

    search = sub.add_parser("search", help="搜索并返回标题、年份、演员和站点 ID")
    search.add_argument("query")
    search.add_argument("--site", action="append", default=[])
    search.add_argument("--page", type=int, default=1)
    search.add_argument("--refresh", action="store_true", help="刷新订阅缓存")

    show = sub.add_parser("show", help="核对版本、线路和分集汇总")
    show.add_argument("--full", action="store_true", help="包含完整分集列表")
    assess = sub.add_parser("probe", help="抽查 HLS 时长、分片数量、广告段落和后段媒体")
    sample = sub.add_parser("sample", help="抽取指定集的截图与音频切片供人工多模态核验")
    plan = sub.add_parser("plan", help="记录人工核查结果并创建待下载任务")

    for command in (show, assess, sample, plan):
        command.add_argument("--site", required=True)
        command.add_argument("--video", required=True)
    for command in (assess, sample, plan):
        command.add_argument("--line", type=int, required=True)
        command.add_argument("--max-height", type=int)

    assess.add_argument("--episode", type=int, action="append")
    sample.add_argument("--episode", type=int, default=1)
    sample.add_argument("--at", type=float, help="抽取起始秒数，默认靠前正片")
    sample.add_argument("--duration", type=float, default=12.0, help="音频抽取秒数")
    sample.add_argument("--out", type=Path, help="输出样本目录")

    plan.add_argument("--expected-episodes", type=int, required=True)
    plan.add_argument("--min-minutes", type=float, required=True)
    plan.add_argument("--review", required=True, help="版本、集数与时长的核查依据")
    plan.add_argument("--episodes", help="默认整套，也可指定 1,3 或 1-3")
    plan.add_argument("--title")
    plan.add_argument("--year")
    plan.add_argument("--output", help="任务的父目录")
    plan.add_argument("--keep-ads", action="store_true", help="保留 HLS 中插广告段落")

    for action in ("start", "retry", "stop", "status", "verify", "_worker"):
        cmd = sub.add_parser(action)
        cmd.add_argument("id")
        if action == "status":
            cmd.add_argument("--full", action="store_true", help="输出完整分集记录")
        if action == "verify":
            cmd.add_argument("--hash", action="store_true", help="逐文件复算 SHA-256")

    sub.add_parser("jobs", help="查看本地任务摘要")
    return cli


def find(config, args):
    if args.page < 1:
        raise Error("页码至少为 1")
    catalog = Catalog(config, fast_api=True)
    if args.site:
        for root in dict.fromkeys(key.split("/")[0] for key in args.site):
            catalog.load(root, refresh=args.refresh)
        sites = [catalog.site(site) for site in args.site]
    else:
        sites = [
            s
            for s in catalog.load(refresh=args.refresh).sites.values()
            if s.support and s.info()["searchable"]
        ]

    def search(site):
        try:
            result = site.search(args.query, args.page)
            return {"site": site.key, **result}
        except (Error, OSError, ValueError) as exc:
            return {"site": site.key, "error": str(exc)}

    with ThreadPoolExecutor(max_workers=8) as pool:
        return {
            "query": args.query,
            "sites": list(pool.map(search, sites)),
            "subscription_errors": catalog.errors,
        }


def sanitized_detail(detail, full=False):
    lines = []
    for line in detail["lines"]:
        if full:
            lines.append(
                {
                    **line,
                    "episodes": [
                        {k: v for k, v in episode.items() if k != "id"}
                        for episode in line["episodes"]
                    ],
                }
            )
        else:
            lines.append(summarize_line(line))
    return {**detail, "lines": lines}


def _episode_map(line):
    eps = {
        episode["number"]: episode
        for episode in line["episodes"]
        if episode["number"] is not None
    }
    if not eps and len(line["episodes"]) == 1:
        eps[1] = line["episodes"][0]
    return eps


def examine(config, args):
    catalog = Catalog(config, fast_api=(args.command in {"show", "probe"}))
    site = catalog.load(args.site).site(args.site)
    detail = site.detail(args.video)
    if args.command == "show":
        return sanitized_detail(detail, full=args.full)
    line = jobs.choose_line(detail, args.line)
    eps = _episode_map(line)
    numbers = sorted(eps)
    if not numbers:
        raise Error("此线路没有可识别的集号")
    if args.max_height is not None and args.max_height < 0:
        raise Error("--max-height 不能为负数")
    height = (
        args.max_height if args.max_height is not None else config.options["max_height"]
    )
    media_http = site.media_http
    if args.command == "sample":
        if args.episode not in eps:
            raise Error(f"找不到第 {args.episode} 集")
        address, headers = site.play(line, eps[args.episode], max_height=height)
        slug = filename(f"{args.site}_{args.video}_L{args.line}_E{args.episode}")
        out_dir = (
            args.out.expanduser().resolve()
            if args.out
            else config.state_dir.parent / "samples" / slug
        )
        sampled = extract_sample(
            media_http,
            address,
            headers,
            out_dir,
            at_seconds=args.at,
            duration=args.duration,
            max_height=height,
        )
        return {
            "site": args.site,
            "video": args.video,
            "line": line["index"],
            "episode": args.episode,
            **sampled,
        }

    checks = []
    selection = args.episode or list(
        dict.fromkeys((numbers[0], numbers[len(numbers) // 2], numbers[-1]))
    )
    for n in selection:
        if n not in eps:
            raise Error(f"找不到第 {n} 集")
        try:
            address, headers = site.play(line, eps[n], max_height=height)
            result = (
                inspect_hls(media_http, address, headers, height)
                if detect_media_kind(media_http, address, headers) == "hls"
                else inspect_file(media_http, address, headers)
            )
        except Error as exc:
            result = {"error": str(exc)}
        checks.append({"episode": n, **result})
    return {
        "site": args.site,
        "video": args.video,
        "line": line["index"],
        "samples": checks,
    }


def dispatch(args):
    if args.command == "init":
        args.config.parent.mkdir(parents=True, exist_ok=True)
        with (
            (ROOT / "settings.example.json").open("rb") as src,
            args.config.open("xb") as dest,
        ):
            shutil.copyfileobj(src, dest)
        return {"config": str(args.config.resolve())}
    if args.command == "doctor":
        info = {
            "python": sys.version.split()[0],
            "ffmpeg": shutil.which("ffmpeg"),
            "ffprobe": shutil.which("ffprobe"),
            "config": str(args.config),
            "configured": args.config.is_file(),
            "system_proxy_detected": getproxies(),
        }
        if args.config.is_file():
            cfg = Config.load(args.config)
            info["proxy"] = cfg.proxy
            info["media_proxy"] = cfg.media_proxy
            info["cache_dir"] = str(cfg.cache_dir)
        return info
    config = Config.load(args.config)
    if args.command == "sources":
        catalog = Catalog(config, fast_api=True).load(refresh=args.refresh)
        sites = [s.info() for s in catalog.sites.values()]
        return {
            "summary": {
                "total": len(sites),
                "supported": sum(1 for s in sites if s["supported"]),
                "searchable_supported": sum(
                    1 for s in sites if s["supported"] and s["searchable"]
                ),
            },
            "sites": sites,
            "subscription_errors": catalog.errors,
        }
    if args.command == "search":
        return find(config, args)
    if args.command in {"show", "probe", "sample"}:
        return examine(config, args)
    if args.command == "plan":
        if (
            not 1 <= args.expected_episodes <= 9999
            or not 0 < args.min_minutes < 24 * 60
            or (args.max_height is not None and args.max_height < 0)
        ):
            raise Error("预期集数、最短时长或分辨率上限无效")
        if not args.review.strip():
            raise Error("请记录审核依据")
        return jobs.create(config, args)
    if args.command in {"start", "retry"}:
        return jobs.start(config, args.id)
    if args.command == "stop":
        return jobs.stop(config, args.id)
    if args.command == "jobs":
        parent = jobs.state_root(config)
        rows = []
        for p in sorted(parent.glob("*")):
            if not (p / "plan.json").is_file():
                continue
            snap = jobs.snapshot(p)
            plan = snap["plan"]
            rows.append(
                {
                    "id": plan["id"],
                    "status": snap["status"],
                    "stem": plan["stem"],
                    "site": plan["site"],
                    "line_name": plan["line_name"],
                    "output": plan["output"],
                    "summary": jobs.summarize(snap),
                    "updated": snap.get("updated"),
                    "error": snap.get("error"),
                }
            )
        return rows
    if args.command == "_worker":
        jobs.worker(config, args.id)
        return None
    folder = jobs.work_dir(config, args.id)
    if args.command == "status":
        snap = jobs.snapshot(folder)
        return snap if args.full else jobs.compact_snapshot(snap)
    return jobs.audit(folder, args.hash)


def main():
    args = parser().parse_args()
    try:
        reply = dispatch(args)
    except (Error, ValueError, OSError, KeyError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    if reply is not None:
        display(reply)
    return 0

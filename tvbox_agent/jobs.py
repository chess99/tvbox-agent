"""下载计划、可重试任务和成品校验。"""

from __future__ import annotations

from contextlib import contextmanager
import errno
import fcntl
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import uuid

from .common import (
    Error,
    RefreshNeeded,
    ROOT,
    filename,
    read_json,
    timestamp,
    write_json,
)
from .media import download_file, download_hls, is_hls, run_media
from .sources import Catalog

ID = re.compile(r"^[0-9a-f]{12}$")


def state_root(config):
    return (ROOT / Path(config.data.get("state", ".local/jobs")).expanduser()).resolve()


def work_dir(config, ident):
    if not ID.fullmatch(ident):
        raise Error("任务 ID 格式无效")
    path = state_root(config) / ident
    if not (path / "plan.json").is_file():
        raise Error(f"找不到任务 {ident}")
    return path


def choose_line(detail, index):
    line = next((line for line in detail["lines"] if line["index"] == index), None)
    if not line:
        raise Error("线路不存在，请先查看 show 输出")
    return line


def index_episodes(line, expected):
    episodes = line["episodes"]
    if expected == 1 and len(episodes) == 1 and episodes[0]["number"] is None:
        return {1: episodes[0]}
    numbered = {}
    ignored = []
    for episode in episodes:
        n = episode["number"]
        if n is None:
            if re.search(
                r"预告|花絮|特辑|番外|采访|PV|trailer", episode["label"], re.I
            ):
                ignored.append(episode["label"])
                continue
            raise Error(f"当前线路含有无法安全编号的条目 {episode['label']!r}")
        if n in numbered:
            raise Error(f"当前线路有重复集号 {n}")
        numbered[n] = episode
    needed = set(range(1, expected + 1))
    if set(numbered) != needed:
        raise Error(
            f"预期 {expected} 集，缺集 {sorted(needed - set(numbered))}，额外集号 {sorted(set(numbered) - needed)}"
        )
    return numbered


def parse_numbers(expression, expected):
    if not expression:
        return list(range(1, expected + 1))
    selected = set()
    for token in expression.split(","):
        span = token.strip().split("-")
        if len(span) not in {1, 2} or any(not x.isdecimal() for x in span):
            raise Error("集号格式请用 1、1,3 或 1-3")
        first, last = int(span[0]), int(span[-1])
        if not 1 <= first <= last <= expected:
            raise Error("所选集号超出计划范围")
        selected.update(range(first, last + 1))
    return sorted(selected)


def create(config, args):
    detail = Catalog(config).load(args.site).site(args.site).detail(args.video)
    line = choose_line(detail, args.line)
    numbered = index_episodes(line, args.expected_episodes)
    selection = parse_numbers(args.episodes, args.expected_episodes)
    title = filename(args.title or detail["title"])
    year = args.year or detail["year"]
    if year and not re.fullmatch(r"[0-9]{4}", year):
        raise Error("年份不明确时，请用 --year 指定")
    stem = f"{title} ({year})" if year else title
    ident = uuid.uuid4().hex[:12]
    folder = state_root(config) / ident
    out = Path(args.output).expanduser().resolve() if args.output else config.output
    data = {
        "id": ident,
        "created": timestamp(),
        "config": str(config.path),
        "site": args.site,
        "video": args.video,
        "catalog_title": detail["title"],
        "catalog_year": detail["year"],
        "catalog_actors": detail["actors"],
        "line": args.line,
        "line_name": line["name"],
        "expected_episodes": args.expected_episodes,
        "episodes": selection,
        "labels": {str(n): numbered[n]["label"] for n in selection},
        "stem": stem,
        "output": str(out / stem),
        "min_seconds": args.min_minutes * 60,
        "max_height": args.max_height
        if args.max_height is not None
        else config.options["max_height"],
        "review": args.review,
    }
    folder.mkdir(parents=True, exist_ok=False)
    write_json(folder / "plan.json", data)
    write_json(
        folder / "state.json",
        {"status": "planned", "episodes": {}, "updated": timestamp()},
    )
    return data


@contextmanager
def lock(path, wait=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            raise Error("已有进程正在处理该任务或输出目录") from None
        try:
            yield
        finally:
            fcntl.flock(file, fcntl.LOCK_UN)


def process_alive(pid):
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def snapshot(folder):
    plan = read_json(folder / "plan.json")
    state = read_json(folder / "state.json")
    if state["status"] in {"running", "starting"}:
        try:
            with lock(folder / "worker.lock"):
                state = read_json(folder / "state.json")
                if state["status"] == "running":
                    state["status"] = "interrupted"
                if state["status"] == "starting" and not process_alive(
                    state.get("pid")
                ):
                    state["status"] = "interrupted"
        except Error:
            state = read_json(folder / "state.json")
    return {"plan": plan, **state}


def start(config, ident):
    folder = work_dir(config, ident)
    with lock(folder / "worker.lock"):
        state = read_json(folder / "state.json")
        if state["status"] == "completed":
            return snapshot(folder)
        if state["status"] == "starting" and process_alive(state.get("pid")):
            raise Error("任务已经启动")
        state.update(status="starting", updated=timestamp())
        try:
            with (folder / "worker.log").open("ab") as log:
                process = subprocess.Popen(
                    [
                        sys.executable,
                        str(ROOT / "run_tvbox.py"),
                        "--config",
                        str(config.path),
                        "_worker",
                        ident,
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                    start_new_session=True,
                )
        except OSError:
            state.update(status="interrupted", updated=timestamp())
            write_json(folder / "state.json", state)
            raise
        state["pid"] = process.pid
        write_json(folder / "state.json", state)
    return {
        "id": ident,
        "status": "starting",
        "pid": process.pid,
        "state_file": str(folder / "state.json"),
    }


def digest(path):
    check = hashlib.sha256()
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            check.update(block)
    return check.hexdigest()


def publish(temporary, path):
    # 同一挂载点上链接是无覆盖发布。SMB 等不支持硬链接时，在输出目录锁内改名。
    try:
        os.link(temporary, path)
    except OSError as exc:
        if exc.errno not in {
            errno.EPERM,
            errno.EACCES,
            errno.ENOTSUP,
            errno.EOPNOTSUPP,
            errno.EXDEV,
        }:
            raise
        if path.exists():
            raise Error(f"目标文件已存在 {path.name}")
        temporary.rename(path)
    finally:
        temporary.unlink(missing_ok=True)


def same_file(path, entry, checksum):
    return (
        path.is_file()
        and path.stat().st_size == entry["size"]
        and (not checksum or digest(path) == entry["sha256"])
    )


def verify_tail(path, info):
    duration = float(info["format"]["duration"])
    run_media(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            "-ss",
            str(max(0, duration - 12)),
            "-i",
            str(path),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-t",
            "1",
            "-f",
            "null",
            "-",
        ]
    )


def worker(config, ident):
    folder = work_dir(config, ident)
    plan = read_json(folder / "plan.json")
    output = Path(plan["output"])
    output_lock = hashlib.sha256(str(output).encode()).hexdigest()
    with lock(folder / "worker.lock", wait=True):
        state = read_json(folder / "state.json")
        if state["status"] == "completed":
            return
        state.update(status="running", pid=os.getpid())

        def save():
            state["updated"] = timestamp()
            write_json(folder / "state.json", state)

        save()
        try:
            with lock(state_root(config) / "output-locks" / f"{output_lock}.lock"):
                execute(config, plan, folder, output, state, save)
        except (Error, OSError, ValueError) as exc:
            state["error"] = str(exc)
            state["status"] = "failed"
            save()
            print(state["error"], flush=True)
            raise


def execute(config, plan, folder, output, state, save):
    site = Catalog(config).load(plan["site"]).site(plan["site"])
    detail = site.detail(plan["video"])
    line = choose_line(detail, plan["line"])
    fingerprints = [
        (detail["title"], plan["catalog_title"]),
        (detail["year"], plan["catalog_year"]),
        (detail["actors"], plan["catalog_actors"]),
        (line["name"], plan["line_name"]),
    ]
    if any(new != old for new, old in fingerprints):
        raise Error("站点上的版本信息或线路名称已变，请重新审核")
    indexed = index_episodes(line, plan["expected_episodes"])
    if any(indexed[n]["label"] != plan["labels"][str(n)] for n in plan["episodes"]):
        raise Error("分集标题已变，请重新审核")
    state.pop("error", None)
    state["total"] = len(plan["episodes"])
    output.mkdir(parents=True, exist_ok=True)
    for n in plan["episodes"]:
        entry = state["episodes"].setdefault(str(n), {})
        attempt_episode(
            site, config.options, folder, output, plan, line, indexed[n], n, entry, save
        )
    state["status"] = (
        "completed"
        if all(result["status"] == "completed" for result in state["episodes"].values())
        else "failed"
    )
    save()


def attempt_episode(site, options, folder, output, plan, line, episode, n, entry, save):
    scratch = folder / f"episode-{n:03d}"
    scratch.mkdir(exist_ok=True)
    basename = (
        f"{plan['stem']} - S01E{n:02d}"
        if plan["expected_episodes"] > 1
        else plan["stem"]
    )
    temporary = output / f".{basename}.{plan['id']}.part"
    try:
        if entry.get("status") in {"completed", "publishing"}:
            file = Path(entry["file"])
            if file.exists():
                if not same_file(file, entry, entry["status"] == "publishing"):
                    raise Error(f"现有目标文件与任务记录不符 {file.name}")
                entry["status"] = "completed"
                entry.pop("error", None)
                save()
                shutil.rmtree(scratch, ignore_errors=True)
                return
        entry.clear()
        entry.update(status="downloading", label=episode["label"])
        save()

        def progress(**data):
            entry.update(data)
            save()

        for refresh in range(2):
            address, headers = site.play(line, episode)
            try:
                if is_hls(address):
                    candidate, info = download_hls(
                        site.http,
                        address,
                        headers,
                        scratch,
                        options["workers"],
                        plan["min_seconds"],
                        plan["max_height"],
                        progress,
                    )
                    extension = "mp4"
                else:
                    candidate, info, extension = download_file(
                        site.http,
                        address,
                        headers,
                        scratch,
                        plan["min_seconds"],
                        plan["max_height"],
                        progress,
                    )
                break
            except RefreshNeeded:
                if refresh:
                    raise
        path = output / f"{basename}.{extension}"
        if path.exists():
            raise Error(f"目标文件已存在 {path.name}")
        verify_tail(candidate, info)
        entry.update(
            status="publishing",
            file=str(path),
            size=candidate.stat().st_size,
            sha256=digest(candidate),
            duration_seconds=float(info["format"]["duration"]),
            streams=info["streams"],
        )
        save()
        shutil.copyfile(candidate, temporary)
        if temporary.stat().st_size != entry["size"]:
            raise Error("写入目标目录时文件长度不一致")
        publish(temporary, path)
        entry["status"] = "completed"
        save()
        shutil.rmtree(scratch, ignore_errors=True)
        print(f"E{n:02d} 已验证 {path.name}", flush=True)
    except (Error, OSError, ValueError) as exc:
        temporary.unlink(missing_ok=True)
        # 成品可能已发布，保留记录供下一次按哈希判断能否恢复。
        if entry.get("status") != "publishing" or not Path(entry["file"]).is_file():
            entry["status"] = "failed"
        entry["error"] = str(exc)
        save()
        print(f"E{n:02d} {exc}", flush=True)


def audit(folder, checksum):
    snapshot_data = snapshot(folder)
    rows = []
    for n, entry in sorted(
        snapshot_data["episodes"].items(), key=lambda item: int(item[0])
    ):
        if entry["status"] == "completed":
            rows.append(
                {
                    "episode": int(n),
                    "file": entry["file"],
                    "ok": same_file(Path(entry["file"]), entry, checksum),
                }
            )
    return {
        "id": snapshot_data["plan"]["id"],
        "checked": len(rows),
        "complete": snapshot_data["status"] == "completed"
        and len(rows) == len(snapshot_data["plan"]["episodes"])
        and all(row["ok"] for row in rows),
        "files": rows,
    }

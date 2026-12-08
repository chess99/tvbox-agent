"""下载计划、可重试任务和成品校验。"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time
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
from .media import detect_media_kind, download_file, download_hls, run_media
from .sources import Catalog, _format_spans

ID = re.compile(r"^[0-9a-f]{12}$")
ACTIVE = {"starting", "running", "stopping"}


class StoppedError(Error):
    pass


def state_root(config):
    return config.state_dir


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
        "strip_ads": (
            False
            if getattr(args, "keep_ads", False)
            else True
            if getattr(args, "strip_ads", False)
            else config.options["strip_ads"]
        ),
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


def _parse_iso(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _log(text):
    stamp = datetime.now().strftime("%H:%M:%S")
    print(f"[{stamp}] {text}", flush=True)


def read_log_tail(folder, lines=100):
    log_file = Path(folder) / "worker.log"
    if not log_file.is_file():
        return []
    try:
        text = log_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return text.splitlines()[-lines:]


def notify_desktop(config, title, message):
    if (
        not config.options.get("notify", True)
        or sys.platform != "darwin"
        or os.environ.get("TVBOX_NO_NOTIFY") == "1"
    ):
        return
    script_bin = shutil.which("osascript")
    if not script_bin:
        return
    esc = lambda s: str(s).replace("\\", "\\\\").replace('"', '\\"')
    script = f'display notification "{esc(message)}" with title "{esc(title)}"'
    try:
        subprocess.Popen(
            [script_bin, "-e", script],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        pass


def summarize(data):
    plan = data["plan"]
    episodes = data.get("episodes", {})
    planned = plan.get("episodes", [])
    total = len(planned)
    counts = {"completed": 0, "downloading": 0, "publishing": 0, "failed": 0}
    total_bytes = 0
    completed_bytes = 0
    stripped_ads = 0
    current = None
    frac_current = 0.0
    for ep_key, entry in episodes.items():
        st = entry.get("status", "")
        if st in counts:
            counts[st] += 1
        ep_bytes = int(entry.get("size") or entry.get("bytes") or 0)
        total_bytes += ep_bytes
        if st == "completed":
            completed_bytes += ep_bytes
        stripped_ads += int(entry.get("stripped_ad_segments") or 0)
        if st in {"downloading", "publishing"} and current is None:
            current = {
                "episode": int(ep_key),
                "status": st,
                "parts": entry.get("parts"),
                "total_parts": entry.get("total_parts"),
                "bytes": entry.get("bytes"),
                "total_bytes": entry.get("total_bytes"),
                "speed_kbps": entry.get("speed_kbps"),
            }
            current = {k: v for k, v in current.items() if v is not None}
            if st == "publishing":
                frac_current = 0.98
            elif entry.get("total_bytes"):
                frac_current = min(
                    0.99, (entry.get("bytes") or 0) / max(1, entry["total_bytes"])
                )
            elif entry.get("total_parts"):
                frac_current = min(
                    0.99, (entry.get("parts") or 0) / max(1, entry["total_parts"])
                )
    pending = max(0, total - sum(counts.values()))

    status = data.get("status", "")
    start_ts = _parse_iso(data.get("started_at")) or _parse_iso(plan.get("created"))
    end_ts = _parse_iso(data.get("finished_at"))
    if end_ts is None and status not in ACTIVE:
        end_ts = _parse_iso(data.get("updated"))
    if start_ts is not None:
        ref_end = end_ts if end_ts is not None else time.time()
        elapsed_seconds = round(max(0.0, ref_end - start_ts), 1)
    else:
        elapsed_seconds = 0.0

    progress_pct = (
        round(min(100.0, ((counts["completed"] + frac_current) / total) * 100.0), 1)
        if total
        else 0.0
    )
    avg_speed_kbps = (
        round(total_bytes / 1024 / elapsed_seconds, 1)
        if elapsed_seconds > 0.5 and total_bytes > 0
        else 0.0
    )

    estimated_total_bytes = None
    if counts["completed"] > 0 and completed_bytes > 0:
        avg_ep_bytes = completed_bytes / counts["completed"]
        estimated_total_bytes = int(avg_ep_bytes * total)
    elif current and current.get("total_bytes"):
        estimated_total_bytes = int(current["total_bytes"] * total)

    eta_seconds = None
    if status in {"running", "starting"}:
        speed = (current or {}).get("speed_kbps") or avg_speed_kbps
        if estimated_total_bytes and speed and speed > 0:
            remaining_bytes = max(0, estimated_total_bytes - total_bytes)
            eta_seconds = round(remaining_bytes / 1024 / speed, 1)
        elif counts["completed"] > 0 and elapsed_seconds > 0:
            avg_ep_time = elapsed_seconds / (counts["completed"] + frac_current)
            eta_seconds = round(
                max(0.0, (total - counts["completed"] - frac_current) * avg_ep_time), 1
            )

    return {
        "total": total,
        **counts,
        "pending": pending,
        "progress_pct": progress_pct,
        "total_bytes": total_bytes,
        "estimated_total_bytes": estimated_total_bytes,
        "elapsed_seconds": elapsed_seconds,
        "avg_speed_kbps": avg_speed_kbps,
        "eta_seconds": eta_seconds,
        "stripped_ad_segments": stripped_ads,
        "current": current,
    }


def compact_snapshot(data):
    plan = {
        k: v for k, v in data["plan"].items() if k not in {"labels", "episodes"}
    }
    raw_eps = data["plan"].get("episodes", [])
    plan["episode_count"] = len(raw_eps)
    plan["episodes_range"] = _format_spans(raw_eps)
    pending_or_failed = {
        k: v
        for k, v in data.get("episodes", {}).items()
        if v.get("status") != "completed" or v.get("error")
    }
    return {
        "id": plan["id"],
        "status": data["status"],
        "pid": data.get("pid"),
        "started_at": data.get("started_at"),
        "finished_at": data.get("finished_at"),
        "updated": data.get("updated"),
        "error": data.get("error"),
        "summary": summarize(data),
        "plan": plan,
        "episodes": pending_or_failed,
    }


def stop(config, ident):
    folder = work_dir(config, ident)
    state = snapshot(folder)
    if state["status"] in ACTIVE:
        if not state.get("run_id"):
            raise Error("该任务由旧版本启动，支持停止的新任务会在下次启动时启用")
        stop_file(folder, state["run_id"]).touch(exist_ok=True)
    return compact_snapshot(snapshot(folder))


def stop_file(folder, run_id):
    if not re.fullmatch(r"[0-9a-f]{32}", run_id):
        raise Error("运行标识无效")
    return folder / f"stop-{run_id}"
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
        if state["status"] in ACTIVE and state.get("run_id") and stop_file(folder, state["run_id"]).is_file():
            state["status"] = "stopping"
    return {"plan": plan, **state}


def start(config, ident):
    folder = work_dir(config, ident)
    with lock(folder / "worker.lock"):
        state = read_json(folder / "state.json")
        if state["status"] == "completed":
            return snapshot(folder)
        if state["status"] == "starting" and process_alive(state.get("pid")):
            raise Error("任务已经启动")
        run_id = uuid.uuid4().hex
        state.update(status="starting", updated=timestamp(), run_id=run_id)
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
                        "--run-id",
                        run_id,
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


def publish_candidate(candidate, temporary, path):
    # 同文件系统零拷贝硬链接发布；跨文件系统或 SMB 不支持硬链接时退回临时文件拷贝+改名。
    try:
        os.link(candidate, path)
        return
    except FileExistsError:
        raise Error(f"目标文件已存在 {path.name}") from None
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
    shutil.copyfile(candidate, temporary)
    if temporary.stat().st_size != candidate.stat().st_size:
        raise Error("写入目标目录时文件长度不一致")
    publish(temporary, path)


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


def worker(config, ident, run_id):
    folder = work_dir(config, ident)
    stop = stop_file(folder, run_id)
    plan = read_json(folder / "plan.json")
    output = Path(plan["output"])
    output_lock = hashlib.sha256(str(output).encode()).hexdigest()

    def check_stop():
        if stop.is_file():
            raise StoppedError("任务已手动停止")

    def handle_term(signum, frame):
        stop.touch(exist_ok=True)

    signal.signal(signal.SIGTERM, handle_term)
    with lock(folder / "worker.lock", wait=True):
        state = read_json(folder / "state.json")
        if state["status"] != "starting" or state.get("run_id") != run_id:
            return
        now_iso = timestamp()
        state.setdefault("started_at", now_iso)
        state.pop("finished_at", None)
        state.update(status="running", pid=os.getpid())

        def save():
            state["updated"] = timestamp()
            write_json(folder / "state.json", state)

        save()
        try:
            with lock(state_root(config) / "output-locks" / f"{output_lock}.lock"):
                execute(config, plan, folder, output, state, save, check_stop)
            state["finished_at"] = timestamp()
            save()
            done_count = sum(
                1 for e in state["episodes"].values() if e.get("status") == "completed"
            )
            total_count = len(plan["episodes"])
            if state["status"] == "completed":
                notify_desktop(
                    config,
                    f"TVBox 下载完成 · {plan['stem']}",
                    f"全部 {done_count}/{total_count} 集已验证保存",
                )
            else:
                notify_desktop(
                    config,
                    f"TVBox 下载异常 · {plan['stem']}",
                    f"已完成 {done_count}/{total_count} 集，部分分集失败",
                )
        except StoppedError as exc:
            state["error"] = str(exc)
            state["status"] = "stopped"
            state["finished_at"] = timestamp()
            save()
            _log(state["error"])
        except (Error, OSError, ValueError) as exc:
            state["error"] = str(exc)
            state["status"] = "failed"
            state["finished_at"] = timestamp()
            save()
            _log(state["error"])
            notify_desktop(config, f"TVBox 下载失败 · {plan['stem']}", str(exc)[:120])
            raise
        finally:
            stop.unlink(missing_ok=True)


def execute(config, plan, folder, output, state, save, check_stop):
    check_stop()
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
        check_stop()
        entry = state["episodes"].setdefault(str(n), {})
        attempt_episode(
            site, config.options, folder, output, plan, line, indexed[n], n, entry, save, check_stop
        )
    state["status"] = (
        "completed"
        if all(result["status"] == "completed" for result in state["episodes"].values())
        else "failed"
    )
    save()


def attempt_episode(site, options, folder, output, plan, line, episode, n, entry, save, check_stop):
    scratch = folder / f"episode-{n:03d}"
    scratch.mkdir(exist_ok=True)
    basename = (
        f"{plan['stem']} - S01E{n:02d}"
        if plan["expected_episodes"] > 1
        else plan["stem"]
    )
    temporary = output / f".{basename}.{plan['id']}.part"
    ep_started = time.monotonic()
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
        entry.update(
            status="downloading",
            label=episode["label"],
            started_at=timestamp(),
        )
        save()

        def progress(**data):
            entry.update(data)
            save()

        media_http = getattr(site, "media_http", site.http)
        for refresh in range(2):
            check_stop()
            address, headers = site.play(
                line, episode, max_height=plan["max_height"]
            )
            try:
                if detect_media_kind(media_http, address, headers) == "hls":
                    candidate, info = download_hls(
                        media_http,
                        address,
                        headers,
                        scratch,
                        options["workers"],
                        plan["min_seconds"],
                        plan["max_height"],
                        strip_ads=plan.get(
                            "strip_ads", plan.get("strip_ads_confirmed", True)
                        ),
                        progress=progress,
                        check_stop=check_stop,
                    )
                    extension = "mp4"
                else:
                    candidate, info, extension = download_file(
                        media_http,
                        address,
                        headers,
                        scratch,
                        plan["min_seconds"],
                        plan["max_height"],
                        progress,
                        check_stop=check_stop,
                    )
                break
            except RefreshNeeded:
                if refresh:
                    raise
        path = output / f"{basename}.{extension}"
        if path.exists():
            raise Error(f"目标文件已存在 {path.name}")
        verify_tail(candidate, info)
        check_stop()
        entry.update(
            status="publishing",
            file=str(path),
            size=candidate.stat().st_size,
            sha256=digest(candidate),
            duration_seconds=float(info["format"]["duration"]),
            streams=info["streams"],
        )
        if info.get("stripped_ad_segments"):
            entry["stripped_ad_segments"] = info["stripped_ad_segments"]
            entry["stripped_ad_seconds"] = info["stripped_ad_seconds"]
        save()
        publish_candidate(candidate, temporary, path)
        entry["status"] = "completed"
        entry["finished_at"] = timestamp()
        entry["elapsed_seconds"] = round(time.monotonic() - ep_started, 2)
        save()
        shutil.rmtree(scratch, ignore_errors=True)
        _log(f"E{n:02d} 已验证 {path.name}")
    except StoppedError:
        temporary.unlink(missing_ok=True)
        if entry.get("status") == "downloading":
            entry["status"] = "stopped"
        save()
        raise
    except (Error, OSError, ValueError) as exc:
        temporary.unlink(missing_ok=True)
        # 成品可能已发布，保留记录供下一次按哈希判断能否恢复。
        if entry.get("status") != "publishing" or not Path(entry["file"]).is_file():
            entry["status"] = "failed"
        entry["error"] = str(exc)
        entry["finished_at"] = timestamp()
        entry["elapsed_seconds"] = round(time.monotonic() - ep_started, 2)
        save()
        _log(f"E{n:02d} {exc}")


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

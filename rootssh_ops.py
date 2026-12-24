#!/usr/bin/env python3
"""车机 Root SSH 的业务操作：配置开关、自定义命令、文件管理、AI 帮改。"""
from __future__ import annotations

import atexit
import base64
import codecs
import csv
import io
import json
import os
import posixpath
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

import rootssh_kit as rsk

CATALOG_PATH = rsk.ASSET_DIR / "catalog.tsv"
MAX_EDIT_BYTES = 1_000_000
MAX_TRANSFER_BYTES = 8 * 1024 * 1024
MAX_OUTPUT_CHARS = 1_000_000


class OpsError(Exception):
    """可展示给用户的错误。"""


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _tunnel_error() -> str:
    return "隧道未连通：请先在「① U 盘 / SSH 通道」启动 SSH 并完成 U 盘触发"


def _tunnel_ready() -> bool:
    return rsk.tunnel_port_open()


# --------------------------------------------------------------------------- #
# 车机配置目录（catalog.tsv，320 项）
# --------------------------------------------------------------------------- #
_catalog_lock = threading.Lock()
_catalog_cache: dict = {"mtime": None, "items": []}


def load_catalog() -> list[dict]:
    with _catalog_lock:
        try:
            mtime = CATALOG_PATH.stat().st_mtime
        except OSError:
            return []
        if _catalog_cache["mtime"] == mtime and _catalog_cache["items"]:
            return [dict(it) for it in _catalog_cache["items"]]
        items: list[dict] = []
        try:
            with CATALOG_PATH.open(encoding="utf-8") as fh:
                for line in fh:
                    line = line.rstrip("\n")
                    if not line.strip():
                        continue
                    parts = line.split("\t")
                    while len(parts) < 7:
                        parts.append("")
                    key = parts[0].strip()
                    if not key:
                        continue
                    items.append({
                        "key": key, "kind": parts[1].strip(), "module": parts[2].strip(),
                        "desc": parts[3].strip(), "default": parts[4].strip(),
                        "option_on": parts[5].strip(), "option_off": parts[6].strip(),
                    })
        except OSError:
            return []
        _catalog_cache["mtime"] = mtime
        _catalog_cache["items"] = items
        return [dict(it) for it in items]


def catalog_map() -> dict:
    return {it["key"]: it for it in load_catalog()}


# --------------------------------------------------------------------------- #
# 配置读写：ldvs 读当前值 / sdv 写入并回读校验 / 备份与变更记录
# --------------------------------------------------------------------------- #
def _backup_dir() -> Path:
    path = rsk.runtime_dir() / "backups"
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def initial_path() -> Path:
    return _backup_dir() / "initial_config.json"


def changes_csv() -> Path:
    return _backup_dir() / "config_changes.csv"


def _bool_same(a, b) -> bool:
    def norm(x):
        return str(x).strip().lower() in ("true", "1", "on", "yes", "开")
    return norm(a) == norm(b)


def _looks_changed(cur, ini) -> bool:
    if ini is None or cur == "":
        return False
    if _bool_same(cur, ini):
        return False
    return str(cur).strip() != str(ini).strip()


def parse_ldvs(text: str) -> dict:
    """ldvs 输出解析：每行 key=value，忽略含空白的键名与噪声行。"""
    vals: dict = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not key or " " in key:
            continue
        vals[key] = value
    return vals


def read_live() -> tuple[dict | None, str | None]:
    res = rsk.run_ssh(
        "printf '__TRS_BEGIN__\\n'; /usr/local/bin/ldvs; printf '\\n__TRS_END__\\n'",
        timeout=30,
    )
    out = res["stdout"]
    if res["rc"] != 0 or "__TRS_BEGIN__" not in out or "__TRS_END__" not in out:
        err = (res["stderr"] or res["stdout"] or "").strip() or "隧道未连通或 ldvs 执行失败"
        if res["rc"] == 124:
            err = "隧道未连通或 ldvs 执行超时"
        return None, err[:300]
    body = out.split("__TRS_BEGIN__", 1)[1].split("__TRS_END__", 1)[0]
    return parse_ldvs(body), None


def load_initial() -> dict:
    path = initial_path()
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("vals", {}) or {}
    except Exception:  # noqa: BLE001
        return {}


def save_initial(vals: dict) -> Path:
    path = initial_path()
    if not path.exists():
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps({"ts": _now_iso(), "vals": vals}, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return path


def log_change(key: str, old: str, new: str, ok: bool, note: str = "") -> None:
    path = changes_csv()
    newfile = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        if newfile:
            writer.writerow(["time", "key", "old", "new", "result", "note"])
        writer.writerow([_now_iso(), key, old, new, "ok" if ok else "fail", note])


def _validate_config_key(key) -> str:
    if not isinstance(key, str) or not key.strip():
        raise OpsError("缺少配置键名")
    key = key.strip()
    if key not in catalog_map():
        raise OpsError(f"配置项不在内置候选表中：{key}")
    return key


def _validate_config_value(value) -> str:
    if not isinstance(value, str):
        value = str(value)
    value = value.strip()
    if not value:
        raise OpsError("写入值不能为空")
    if len(value) > 128:
        raise OpsError("写入值过长（上限 128 字符）")
    if any(not (0x20 <= ord(ch) <= 0x7E) for ch in value):
        raise OpsError("写入值只能包含可打印 ASCII 字符，不能含换行或控制字符")
    return value


def write_item(key, value, live: dict | None = None) -> dict:
    """写单项：sdv 写入 → ldvs 回读校验 → 记录变更日志。"""
    try:
        key = _validate_config_key(key)
        value = _validate_config_value(value)
    except OpsError as exc:
        return {"ok": False, "msg": str(exc), "error": str(exc)}
    if live is None:
        live, err = read_live()
        if live is None:
            return {"ok": False, "msg": "离线不可写：" + (err or ""), "error": "离线不可写：" + (err or "")}
    old = live.get(key, "")
    cmd = (
        "printf '__TRS_SDV_BEGIN__\\n'; /usr/local/bin/sdv %s %s; "
        "echo \"__TRS_RC=$?\"; printf '__TRS_SDV_END__\\n'"
    ) % (rsk.shq(key), rsk.shq(value))
    res = rsk.run_ssh(cmd, timeout=25)
    out = res["stdout"]
    m = re.search(r"__TRS_RC=(-?\d+)", out)
    sdv_rc = int(m.group(1)) if m else None
    live2, _ = read_live()
    now = live2.get(key, "") if live2 else ""
    ok = bool(sdv_rc == 0 and (now != "" or value == "") and (
        _bool_same(now, value) or str(now).strip() == str(value).strip()))
    log_change(key, old, value, ok, "sdv_rc=%s readback=%s" % (sdv_rc, now))
    detail = (out or res["stderr"] or "").strip()[:400]
    return {
        "ok": ok, "key": key, "value": value, "sdv_rc": sdv_rc, "old": old, "now": now,
        "raw": detail, "msg": "" if ok else (f"写入后回读不一致（当前 {now or '空'}）" if sdv_rc == 0 else f"sdv 返回码 {sdv_rc}"),
    }


def dump_config() -> dict:
    items = load_catalog()
    up = rsk.tunnel_up()
    live = None
    err = None
    if up:
        live, err = read_live()
    if live:
        save_initial(live)
    elif err is None and not up:
        err = None
    initial = load_initial()
    initial_exists = initial_path().exists()
    out: list[dict] = []
    changed = 0
    for it in items:
        key = it["key"]
        cur = (live or {}).get(key, it["default"])
        ini = initial.get(key)
        is_changed = _looks_changed(cur, ini)
        if is_changed:
            changed += 1
        out.append({
            "key": key, "kind": it["kind"], "module": it["module"], "desc": it["desc"],
            "default": it["default"], "current": cur, "initial": ini,
            "changed": is_changed, "editable": True,
        })
    return {
        "tunnel": up, "offline": live is None, "error": err,
        "total": len(items), "editable": len(items), "changed": changed,
        "items": out, "initial_saved": initial_exists,
        "backup_dir": str(_backup_dir()),
    }


def restore_item(key: str) -> dict:
    try:
        key = _validate_config_key(key)
    except OpsError as exc:
        return {"ok": False, "msg": str(exc), "error": str(exc)}
    initial = load_initial()
    if key not in initial:
        return {"ok": False, "msg": "无初读值（尚未在隧道连通后读取过车机配置）", "error": "无初读值"}
    res = write_item(key, initial[key])
    res["restored_value"] = initial[key]
    if res.get("ok"):
        res["msg"] = f"已还原 {key} 初读值"
    return res


def restore_all() -> dict:
    d = dump_config()
    if d["offline"]:
        return {"ok": False, "error": "离线：隧道未连通或无法读取车机当前值" + (f"（{d['error']}）" if d.get("error") else ""),
                "restored": 0, "failed": 0}
    changed = [it for it in d["items"] if it["changed"] and it["initial"] is not None]
    if not changed:
        return {"ok": True, "restored": 0, "failed": 0, "total": 0, "results": [], "message": "没有需要还原的已改动项"}
    results = []
    ok_n = bad_n = 0
    for it in changed:
        res = restore_item(it["key"])
        good = bool(res.get("ok"))
        ok_n += 1 if good else 0
        bad_n += 0 if good else 1
        results.append({"key": it["key"], "ok": good, "value": it["initial"], "msg": res.get("msg") or res.get("error") or ""})
    return {"ok": True, "restored": ok_n, "failed": bad_n, "total": len(changed), "results": results,
            "message": f"还原完成：成功 {ok_n}，失败 {bad_n}"}


def export_csv() -> dict:
    d = dump_config()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["可改", "原始键名", "当前值", "初读值", "中文说明", "模块", "类别"])
    for it in d["items"]:
        writer.writerow([
            "是" if it["editable"] else "否", it["key"], it["current"],
            it["initial"] if it["initial"] is not None else "",
            it["desc"], it["module"], it["kind"],
        ])
    content = "\ufeff" + buf.getvalue()
    export_dir = rsk.runtime_dir() / "exports"
    export_dir.mkdir(parents=True, exist_ok=True)
    filename = f"tesla_config_{datetime.now():%Y%m%d_%H%M%S}.csv"
    path = export_dir / filename
    path.write_bytes(content.encode("utf-8"))
    return {"ok": True, "filename": filename, "path": str(path), "content": content,
            "count": len(d["items"]), "tunnel": d["tunnel"], "offline": d["offline"],
            "changed": d["changed"]}


def probe_car() -> dict:
    cmds = {
        "file": "file /usr/local/bin/sdv /usr/local/bin/ldvs 2>&1",
        "sdv_usage": "/usr/local/bin/sdv 2>&1 | head -40",
        "sdv_strings": "strings /usr/local/bin/sdv 2>/dev/null | grep -iE 'usage|set|value|das|config|vehicle' | head -30",
        "ldvs_head": "/usr/local/bin/ldvs 2>&1 | head -20",
    }
    out: dict = {}
    for name, cmd in cmds.items():
        res = rsk.run_ssh(cmd, timeout=20)
        out[name] = (res["stdout"] or res["stderr"] or "").strip()[:1500]
    return {"ok": True, "tunnel": rsk.tunnel_up(), "result": out}


# --------------------------------------------------------------------------- #
# 自定义命令（异步任务 + 流式输出 + 停止）
# --------------------------------------------------------------------------- #
_cmd_lock = threading.Lock()
_cmd_jobs: dict = {}
_cmd_seq = 0


def _spawn_ssh_command(cmd: str):
    exe = rsk._exe("ssh")
    args = rsk.ssh_base_args()
    return subprocess.Popen(
        [exe, *args, "root@127.0.0.1", cmd],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )


def _cmd_public(job: dict) -> dict:
    return {
        "id": job["id"], "command": job["command"], "state": job["state"],
        "output": job["output"], "rc": job["rc"], "error": job["error"],
        "started_at": job["started_at"], "finished_at": job["finished_at"],
        "elapsed": round((job["finished_at"] or time.time()) - job["started_at"], 2),
    }


def _cmd_append(job: dict, text: str) -> None:
    with _cmd_lock:
        if len(job["output"]) < MAX_OUTPUT_CHARS:
            room = MAX_OUTPUT_CHARS - len(job["output"])
            job["output"] += text[:room]


def _kill_cmd_job(job: dict, reason: str) -> None:
    proc = job.get("proc")
    if reason == "timeout":
        job["timed_out"] = True
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass


def start_command(command, timeout: float = 120) -> dict:
    if not isinstance(command, str) or not command.strip():
        return {"ok": False, "error": "请输入要执行的命令"}
    cmd = command.strip()
    if len(cmd) > 4000:
        return {"ok": False, "error": "命令过长（上限 4000 字符）"}
    if "\x00" in cmd:
        return {"ok": False, "error": "命令不能包含 NUL 字符"}
    if not _tunnel_ready():
        return {"ok": False, "error": _tunnel_error()}
    try:
        rsk._exe("ssh")
        rsk.ssh_base_args()
    except rsk.KitError as exc:
        return {"ok": False, "error": str(exc)}
    try:
        timeout = max(5.0, min(float(timeout or 120), 600.0))
    except (TypeError, ValueError):
        timeout = 120.0

    job_id = uuid.uuid4().hex[:10]
    job = {
        "id": job_id, "command": cmd, "state": "running", "output": "", "rc": None,
        "error": None, "started_at": time.time(), "finished_at": None, "proc": None,
        "stop_requested": False, "timed_out": False,
    }
    with _cmd_lock:
        # 清理过期任务
        if len(_cmd_jobs) > 16:
            finished = sorted((j for j in _cmd_jobs.values() if j["state"] != "running"), key=lambda j: j["started_at"])
            for old in finished[: max(0, len(_cmd_jobs) - 10)]:
                _cmd_jobs.pop(old["id"], None)
        _cmd_jobs[job_id] = job

    def runner():
        try:
            proc = _spawn_ssh_command(cmd)
        except Exception as exc:  # noqa: BLE001
            with _cmd_lock:
                job["state"] = "error"
                job["error"] = f"启动 ssh 失败：{exc}"
                job["output"] += f"[启动失败] {exc}\n"
                job["finished_at"] = time.time()
            return
        job["proc"] = proc
        if job["stop_requested"]:
            _kill_cmd_job(job, "stop")
        timer = threading.Timer(timeout, lambda: _kill_cmd_job(job, "timeout"))
        timer.daemon = True
        timer.start()
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        fd = proc.stdout.fileno() if proc.stdout is not None else None
        try:
            while fd is not None:
                try:
                    chunk = os.read(fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                _cmd_append(job, decoder.decode(chunk))
            tail = decoder.decode(b"", final=True)
            if tail:
                _cmd_append(job, tail)
        finally:
            timer.cancel()
            try:
                rc = proc.wait(timeout=5)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
                rc = proc.poll()
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
            except Exception:  # noqa: BLE001
                pass
            if job["stop_requested"]:
                _cmd_append(job, "\n[已停止]\n")
                state = "stopped"
            elif job["timed_out"]:
                _cmd_append(job, "\n[执行超时，已终止]\n")
                state = "timeout"
                job["error"] = "执行超时"
            else:
                state = "done"
            with _cmd_lock:
                job["rc"] = rc
                job["state"] = state
                job["finished_at"] = time.time()
                job["proc"] = None

    threading.Thread(target=runner, daemon=True, name=f"rootssh-cmd-{job_id}").start()
    return {"ok": True, "job": _cmd_public(job)}


def command_job_status(job_id: str) -> dict:
    with _cmd_lock:
        job = _cmd_jobs.get(str(job_id or ""))
        if not job:
            return {"ok": False, "error": "任务不存在或已过期"}
        return {"ok": True, "job": _cmd_public(job)}


def stop_command(job_id: str) -> dict:
    with _cmd_lock:
        job = _cmd_jobs.get(str(job_id or ""))
    if not job:
        return {"ok": False, "error": "任务不存在"}
    if job["state"] != "running":
        return {"ok": True, "job": _cmd_public(job), "message": "任务已结束"}
    job["stop_requested"] = True
    _kill_cmd_job(job, "stop")
    return {"ok": True, "message": "已请求停止", "job": _cmd_public(job)}


def shutdown_commands() -> None:
    with _cmd_lock:
        jobs = list(_cmd_jobs.values())
    for job in jobs:
        proc = job.get("proc")
        if job["state"] == "running" and proc is not None and proc.poll() is None:
            job["stop_requested"] = True
            try:
                proc.terminate()
            except Exception:  # noqa: BLE001
                pass


atexit.register(shutdown_commands)


# --------------------------------------------------------------------------- #
# 文件管理（通过 SSH 的 stdin/stdout 传输，不依赖车机 scp/sftp 命令）
# --------------------------------------------------------------------------- #
def _check_remote_path(path) -> str:
    if not isinstance(path, str):
        raise OpsError("路径无效")
    path = path.strip()
    if not path:
        raise OpsError("路径不能为空")
    if any(ch in path for ch in ("\x00", "\r", "\n")):
        raise OpsError("路径不能包含控制字符")
    if not path.startswith("/"):
        raise OpsError("请输入绝对路径（以 / 开头）")
    norm = posixpath.normpath(path)
    if not norm.startswith("/"):
        raise OpsError("路径无效")
    return norm


def _human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def _remote_size(path: str) -> tuple[int | None, str | None]:
    res = rsk.run_ssh("wc -c < " + rsk.shq(path), timeout=15)
    if res["rc"] != 0:
        return None, (res["stderr"] or res["stdout"] or "无法读取文件大小").strip()[:200]
    m = re.search(r"(\d+)", res["stdout"])
    if not m:
        return None, "无法解析文件大小"
    return int(m.group(1)), None


def parse_ls_output(output: str) -> list[dict]:
    entries: list[dict] = []
    for raw in output.replace("\r", "").split("\n"):
        line = raw.rstrip()
        if not line.strip() or line.startswith("total "):
            continue
        parts = line.split(None, 8)
        if len(parts) < 9:
            continue
        mode, size_raw, name = parts[0], parts[4], parts[8]
        is_link = " -> " in name
        if is_link:
            name = name.split(" -> ", 1)[0]
        if name in (".", ".."):
            continue
        try:
            size = int(size_raw)
        except ValueError:
            size = 0
        is_dir = mode.startswith("d")
        entries.append({
            "name": name, "is_dir": bool(is_dir), "is_link": bool(is_link),
            "mode": mode, "size": size, "size_human": _human_size(size),
        })
    entries.sort(key=lambda e: (0 if e["is_dir"] else 1, e["name"].lower()))
    return entries


def list_dir(path: str) -> dict:
    try:
        p = _check_remote_path(path or "/")
    except OpsError as exc:
        return {"ok": False, "error": str(exc)}
    if not _tunnel_ready():
        return {"ok": False, "error": _tunnel_error(), "path": p}
    res = rsk.run_ssh("LC_ALL=C ls -la " + rsk.shq(p) + " 2>&1", timeout=20)
    out = res["stdout"]
    if res["rc"] != 0 or any(x in out for x in ("Permission denied", "Connection refused", "No such file", "not found")):
        first = next((ln.strip() for ln in out.replace("\r", "").split("\n") if ln.strip()), "")
        if res["rc"] == 124:
            return {"ok": False, "error": "读取超时（隧道未连通？）", "path": p}
        return {"ok": False, "error": first or "读取目录失败（请检查路径与隧道）", "path": p}
    entries = parse_ls_output(out)
    truncated = len(entries) > 400
    if truncated:
        entries = entries[:400]
    return {"ok": True, "path": p, "entries": entries, "count": len(entries), "truncated": truncated}


def read_file(path: str, max_bytes: int = MAX_EDIT_BYTES) -> dict:
    try:
        p = _check_remote_path(path)
    except OpsError as exc:
        return {"ok": False, "error": str(exc)}
    if not _tunnel_ready():
        return {"ok": False, "error": _tunnel_error(), "path": p}
    size, err = _remote_size(p)
    if size is None:
        return {"ok": False, "error": f"读取失败：{err}", "path": p}
    if size > max_bytes:
        return {"ok": False, "error": f"文件过大（{_human_size(size)}，在线编辑上限 {_human_size(max_bytes)}），请用「导出选中」下载", "path": p, "size": size}
    raw = rsk.ssh_raw("cat " + rsk.shq(p), timeout=30)
    if raw["rc"] != 0:
        msg = (raw["stderr"] or raw["stdout"] or b"").decode("utf-8", "replace").strip()
        return {"ok": False, "error": msg[:300] or "读取文件失败", "path": p}
    data = raw["stdout"]
    if len(data) > max_bytes:
        return {"ok": False, "error": "文件过大，无法在线编辑", "path": p}
    if b"\x00" in data:
        return {"ok": False, "error": "这是二进制文件，不支持在线编辑；可以下载后修改", "path": p, "binary": True}
    try:
        content = data.decode("utf-8")
    except UnicodeDecodeError:
        return {"ok": False, "error": "不是 UTF-8 文本文件，不支持在线编辑；可以下载后修改", "path": p, "binary": True}
    return {"ok": True, "path": p, "content": content, "size": len(data), "name": posixpath.basename(p)}


def save_file(path: str, content: str) -> dict:
    try:
        p = _check_remote_path(path)
    except OpsError as exc:
        return {"ok": False, "error": str(exc)}
    if not isinstance(content, str):
        content = str(content)
    data = content.encode("utf-8")
    if len(data) > MAX_EDIT_BYTES:
        return {"ok": False, "error": f"内容过大（{_human_size(len(data))}，上限 {_human_size(MAX_EDIT_BYTES)}）"}
    if not _tunnel_ready():
        return {"ok": False, "error": _tunnel_error(), "path": p}
    tmp = p + ".trs_new"
    up = rsk.ssh_raw("cat > " + rsk.shq(tmp), timeout=30, input_bytes=data)
    if up["rc"] != 0:
        msg = (up["stderr"] or up["stdout"] or b"").decode("utf-8", "replace").strip()
        return {"ok": False, "error": "上传新内容失败：" + (msg[:200] or "ssh 返回非零")}
    cmd = (
        "if [ -f {p} ]; then cp -a {p} {bak} 2>/dev/null; fi; "
        "cat {tmp} > {p} && rm -f {tmp} && echo __OK__"
    ).format(p=rsk.shq(p), bak=rsk.shq(p + ".bak"), tmp=rsk.shq(tmp))
    res = rsk.run_ssh(cmd, timeout=30)
    if res["rc"] == 0 and "__OK__" in res["stdout"]:
        return {"ok": True, "path": p, "backup": p + ".bak", "size": len(data),
                "message": "已保存（原文件备份为 .bak）"}
    try:
        rsk.run_ssh("rm -f " + rsk.shq(tmp), timeout=10)
    except Exception:  # noqa: BLE001
        pass
    msg = (res["output"] or "").strip()[:200]
    return {"ok": False, "error": "保存失败：" + (msg or "未知错误"), "path": p}


def restore_bak(path: str) -> dict:
    try:
        p = _check_remote_path(path)
    except OpsError as exc:
        return {"ok": False, "error": str(exc)}
    if not _tunnel_ready():
        return {"ok": False, "error": _tunnel_error(), "path": p, "message": _tunnel_error()}
    bak = rsk.shq(p + ".bak")
    cmd = (
        "if [ -f {bak} ]; then cat {bak} > {p} && echo __OK__; else echo __NOBAK__; fi"
    ).format(p=rsk.shq(p), bak=bak)
    res = rsk.run_ssh(cmd, timeout=30)
    if "__OK__" in res["stdout"]:
        return {"ok": True, "path": p, "message": "已从 .bak 还原"}
    return {"ok": False, "error": "没有 .bak 备份", "message": "没有 .bak 备份", "path": p}


def upload_file(dir_path: str, filename: str, content_b64: str) -> dict:
    try:
        d = _check_remote_path(dir_path or "/")
    except OpsError as exc:
        return {"ok": False, "error": str(exc)}
    name = str(filename or "").strip()
    if (not name or name in (".", "..") or "/" in name or "\\" in name
            or any(ord(ch) < 0x20 for ch in name) or len(name) > 200):
        return {"ok": False, "error": "文件名无效（不能包含路径分隔符或控制字符）"}
    if not isinstance(content_b64, str) or not content_b64:
        return {"ok": False, "error": "缺少文件内容"}
    try:
        data = base64.b64decode(content_b64, validate=True)
    except Exception:  # noqa: BLE001
        return {"ok": False, "error": "文件内容不是有效的 Base64"}
    if len(data) > MAX_TRANSFER_BYTES:
        return {"ok": False, "error": f"文件过大（{_human_size(len(data))}，上传上限 {_human_size(MAX_TRANSFER_BYTES)}）"}
    if not _tunnel_ready():
        return {"ok": False, "error": _tunnel_error()}
    remote = posixpath.join(d, name)
    tmp = remote + ".trs_new"
    up = rsk.ssh_raw("cat > " + rsk.shq(tmp), timeout=60, input_bytes=data)
    if up["rc"] != 0:
        msg = (up["stderr"] or up["stdout"] or b"").decode("utf-8", "replace").strip()
        return {"ok": False, "error": "上传失败：" + (msg[:200] or "ssh 返回非零")}
    cmd = (
        "if [ -f {r} ]; then cp -a {r} {bak} 2>/dev/null; fi; "
        "mv -f {t} {r} && echo __OK__"
    ).format(r=rsk.shq(remote), bak=rsk.shq(remote + ".bak"), t=rsk.shq(tmp))
    res = rsk.run_ssh(cmd, timeout=30)
    if res["rc"] == 0 and "__OK__" in res["stdout"]:
        return {"ok": True, "path": remote, "name": name, "size": len(data),
                "message": f"已上传 {name}（{_human_size(len(data))}）"}
    try:
        rsk.run_ssh("rm -f " + rsk.shq(tmp), timeout=10)
    except Exception:  # noqa: BLE001
        pass
    return {"ok": False, "error": "上传失败：" + ((res["output"] or "").strip()[:200] or "未知错误")}


def download_file(path: str, max_bytes: int = MAX_TRANSFER_BYTES) -> dict:
    try:
        p = _check_remote_path(path)
    except OpsError as exc:
        return {"ok": False, "error": str(exc)}
    if not _tunnel_ready():
        return {"ok": False, "error": _tunnel_error()}
    size, err = _remote_size(p)
    if size is None:
        return {"ok": False, "error": f"导出失败：{err}"}
    if size > max_bytes:
        return {"ok": False, "error": f"文件过大（{_human_size(size)}，下载上限 {_human_size(max_bytes)}）"}
    raw = rsk.ssh_raw("cat " + rsk.shq(p), timeout=90)
    if raw["rc"] != 0:
        msg = (raw["stderr"] or raw["stdout"] or b"").decode("utf-8", "replace").strip()
        return {"ok": False, "error": "导出失败：" + (msg[:200] or "ssh 返回非零")}
    data = raw["stdout"]
    if len(data) > max_bytes:
        return {"ok": False, "error": "文件过大，无法下载"}
    return {
        "ok": True, "path": p, "filename": posixpath.basename(p) or "download.bin",
        "size": len(data), "content_base64": base64.b64encode(data).decode("ascii"),
    }


# --------------------------------------------------------------------------- #
# AI 帮改（OpenAI 兼容中转，仅从内置候选中挑选；写入仍走 sdv 并回读校验）
# --------------------------------------------------------------------------- #
_ai_cfg_lock = threading.Lock()


def _ai_config_path() -> Path:
    return rsk.runtime_dir() / "ai_config.json"


def load_ai_config_raw() -> dict:
    path = _ai_config_path()
    if not path.exists():
        return {"base_url": "", "api_key": "", "model": ""}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        data = {}
    return {
        "base_url": str(data.get("base_url") or "").strip(),
        "api_key": str(data.get("api_key") or "").strip(),
        "model": str(data.get("model") or "").strip(),
    }


def _key_hint(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "****"
    return key[:3] + "…" + key[-4:]


def ai_public_config() -> dict:
    cfg = load_ai_config_raw()
    return {
        "base_url": cfg["base_url"], "model": cfg["model"],
        "has_key": bool(cfg["api_key"]), "key_hint": _key_hint(cfg["api_key"]),
    }


def save_ai_config(body: dict) -> dict:
    if not isinstance(body, dict):
        return {"ok": False, "error": "请求无效"}
    with _ai_cfg_lock:
        cfg = load_ai_config_raw()
        if "base_url" in body:
            cfg["base_url"] = str(body.get("base_url") or "").strip()
        if body.get("api_key"):
            cfg["api_key"] = str(body.get("api_key")).strip()
        if "model" in body:
            cfg["model"] = str(body.get("model") or "").strip()
        if cfg["base_url"] and not re.match(r"^https?://[^\s]+$", cfg["base_url"]):
            return {"ok": False, "error": "中转地址必须以 http:// 或 https:// 开头"}
        path = _ai_config_path()
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return {"ok": True, "config": ai_public_config(), "message": "AI 配置已保存到本机"}


def resolve_ai_creds(body: dict) -> dict:
    saved = load_ai_config_raw()
    base = str((body or {}).get("base_url") or "").strip() or saved["base_url"]
    key = str((body or {}).get("api_key") or "").strip() or saved["api_key"]
    model = str((body or {}).get("model") or "").strip() or saved["model"]
    return {"base_url": base, "api_key": key, "model": model}


def _chat_endpoint(base_url: str) -> str:
    base = base_url.strip().rstrip("/")
    if not re.match(r"^https?://[^\s/]+", base):
        raise OpsError("中转地址无效（需要以 http:// 或 https:// 开头）")
    if base.endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


def _openai_chat(base_url: str, api_key: str, model: str, messages: list, max_tokens: int, timeout: float) -> str:
    url = _chat_endpoint(base_url)
    payload = json.dumps({"model": model, "messages": messages, "max_tokens": max_tokens, "temperature": 0},
                         ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST", headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {api_key}",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            status = getattr(resp, "status", 200)
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", "replace")[:300]
        except Exception:  # noqa: BLE001
            pass
        raise OpsError(f"HTTP {exc.code}：{body or exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise OpsError(f"连接失败：{exc.reason}") from exc
    except TimeoutError as exc:
        raise OpsError("请求超时（20 秒）") from exc
    try:
        data = json.loads(raw)
        content = data["choices"][0]["message"]["content"]
    except Exception as exc:  # noqa: BLE001
        raise OpsError(f"HTTP {status} 返回格式无法识别：{raw[:160]}") from exc
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict):
                parts.append(str(part.get("text") or part.get("content") or ""))
            else:
                parts.append(str(part))
        content = "".join(parts)
    return str(content or "")


def test_ai(body: dict) -> dict:
    creds = resolve_ai_creds(body)
    missing = [name for name, val in (("中转地址", creds["base_url"]), ("API Key", creds["api_key"]), ("模型", creds["model"])) if not val]
    if missing:
        return {"ok": False, "error": "先填 " + " / ".join(missing)}
    try:
        reply = _openai_chat(creds["base_url"], creds["api_key"], creds["model"],
                             [{"role": "user", "content": "ping"}], max_tokens=8, timeout=20)
    except OpsError as exc:
        return {"ok": False, "error": f"连接失败：{exc}"}
    return {"ok": True, "message": "连接成功（模型可用）", "reply": reply[:120]}


def suggest_value(key: str, desc: str) -> str:
    """按项性质推断写入值：语言项写 en_US，禁用类写 false，其余写 true。"""
    k = (key or "").lower()
    d = desc or ""
    if "lang" in k or "语言" in d:
        return "en_US"
    if k.startswith("disable") or "disabled" in k or d.startswith("禁用"):
        return "false"
    return "true"


def _is_cjk(ch: str) -> bool:
    return "\u4e00" <= ch <= "\u9fff"


def local_match(query: str, items: list[dict] | None = None) -> list[dict]:
    """本地关键词 / 中文二元组匹配（与原仓库「匹配候选」逻辑一致并略作增强）。"""
    q = str(query or "").strip()
    if not q:
        return []
    if items is None:
        items = load_catalog()
    words = [w for w in re.split(r"[\s,，;；/、]+", q.lower()) if w]
    extra: list[str] = []
    for w in words:
        if len(w) > 2:
            for i in range(len(w) - 1):
                if _is_cjk(w[i]) or _is_cjk(w[i + 1]):
                    extra.append(w[i:i + 2])
    all_words = words + extra
    hits: list[dict] = []
    for it in items:
        key_l = it["key"].lower()
        hay = (it["key"] + " " + it["desc"] + " " + it["module"]).lower()
        hit = any(len(w) >= 2 and w in hay for w in all_words)
        if not hit and "摄像头" in q and ("camera" in key_l or "摄像头" in it["desc"]):
            hit = True
        if not hit and "相机" in q and ("camera" in key_l or "摄像头" in it["desc"]):
            hit = True
        if not hit and "语音" in q and "语音" in it["desc"]:
            hit = True
        if not hit and "召唤" in q and "召唤" in it["desc"]:
            hit = True
        if not hit and any(x in q for x in ("英文", "语言", "中文")) and (
                "lang" in key_l or "语言" in it["desc"] or "英文" in it["desc"]):
            hit = True
        if hit:
            hits.append(it)
    return hits


def _candidate(it: dict, value: str, reason: str = "") -> dict:
    return {
        "key": it["key"], "kind": it.get("kind", ""), "module": it.get("module", ""),
        "desc": it.get("desc", ""), "default": it.get("default", ""),
        "suggested": value, "reason": reason or "",
    }


def _parse_ai_picks(content: str, items_by_key: dict) -> tuple[list[tuple[str, str, str]] | None, str]:
    """解析模型返回：{"picks":[{"key","value","reason"}]} / {"keys":[...]}。"""
    text = (content or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    data = None
    try:
        data = json.loads(text)
    except Exception:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            try:
                data = json.loads(text[start:end + 1])
            except Exception:
                data = None
    picks: list[tuple[str, str, str]] = []
    reason_global = ""
    if isinstance(data, dict):
        reason_global = str(data.get("reason") or "")
        raw = data.get("picks")
        if raw is None:
            raw = data.get("keys")
        if isinstance(raw, list):
            for entry in raw:
                if isinstance(entry, str):
                    picks.append((entry.strip(), "", reason_global))
                elif isinstance(entry, dict):
                    picks.append((str(entry.get("key") or "").strip(), str(entry.get("value") or "").strip(),
                                  str(entry.get("reason") or reason_global)))
    elif isinstance(data, list):
        for entry in data:
            if isinstance(entry, str):
                picks.append((entry.strip(), "", ""))
            elif isinstance(entry, dict):
                picks.append((str(entry.get("key") or "").strip(), str(entry.get("value") or "").strip(),
                              str(entry.get("reason") or "")))
    if data is None:
        return None, ""
    out: list[tuple[str, str, str]] = []
    seen = set()
    for key, value, reason in picks:
        if key in items_by_key and key not in seen:
            seen.add(key)
            out.append((key, value, reason[:160]))
    return out[:12], reason_global[:200]


def _ai_pick(query: str, items: list[dict], creds: dict) -> str:
    lines = [f"{it['key']} | {it['desc']} | {it['module']} | {it['default']}" for it in items]
    system = (
        "你是特斯拉车机配置助手。只能从用户给出的候选键名列表中挑选，严禁编造键名。"
        "根据用户需求选出最相关的配置项（最多 8 个），并给出建议写入值。"
        "推荐值规则：语言类一般用 en_US，禁用类开关用 false，普通功能开关用 true；只能填英文/数字/下划线。"
        "只输出严格 JSON，不要任何解释或 Markdown："
        '{"picks":[{"key":"键名","value":"建议值","reason":"简短中文原因"}]}。'
        '没有相关项就输出 {"picks":[]}。'
    )
    user = "候选列表（键名 | 中文说明 | 模块 | 默认值）：\n" + "\n".join(lines) + "\n\n用户需求：" + query
    return _openai_chat(creds["base_url"], creds["api_key"], creds["model"],
                        [{"role": "system", "content": system}, {"role": "user", "content": user}],
                        max_tokens=1200, timeout=45)


def ai_match(body: dict) -> dict:
    query = str((body or {}).get("query") or "").strip()
    if not query:
        return {"ok": False, "error": "请填写需求，例如：摄像头实时查看"}
    if len(query) > 500:
        return {"ok": False, "error": "需求描述过长（上限 500 字）"}
    items = load_catalog()
    by_key = {it["key"]: it for it in items}
    creds = resolve_ai_creds(body or {})
    local = local_match(query, items)
    creds_ready = bool(creds["base_url"] and creds["api_key"] and creds["model"])
    use_ai = (body or {}).get("use_ai", True) is not False

    if creds_ready and use_ai:
        try:
            content = _ai_pick(query, items, creds)
            parsed, global_reason = _parse_ai_picks(content, by_key)
            if parsed is None:
                raise OpsError("AI 返回内容无法解析为 JSON")
            cands = []
            for key, value, reason in parsed:
                it = by_key[key]
                if not re.match(r"^[A-Za-z0-9_.\-]{1,32}$", value or ""):
                    value = suggest_value(key, it["desc"])
                cands.append(_candidate(it, value, reason or global_reason))
            return {
                "ok": True, "query": query, "source": "ai", "candidates": cands,
                "count": len(cands), "local_count": len(local), "notice": "",
                "message": f"AI 匹配到 {len(cands)} 个候选",
            }
        except OpsError as exc:
            # AI 调用失败时回落到本地关键词匹配，并明确提示
            ai_error = str(exc)

    cands = [_candidate(it, suggest_value(it["key"], it["desc"]), "本地关键词匹配") for it in local[:60]]
    if creds_ready and use_ai:
        notice = f"AI 调用失败，已回落到本地关键词匹配：{ai_error}"
    elif not creds_ready:
        notice = "未配置 AI（中转地址 / Key / 模型）；当前使用本地关键词匹配，配置后可让 AI 从 320 项候选里挑选"
    else:
        notice = ""
    return {
        "ok": True, "query": query, "source": "local", "candidates": cands,
        "count": len(cands), "local_count": len(local), "truncated": len(local) > 60,
        "notice": notice, "message": f"本地匹配到 {len(cands)} 个候选",
    }


def ai_write(body) -> dict:
    if isinstance(body, list):
        raw_items = body
    else:
        raw_items = (body or {}).get("items")
        if raw_items is None:
            raw_items = (body or {}).get("keys")
    if not isinstance(raw_items, list) or not raw_items:
        return {"ok": False, "error": "请先勾选候选"}
    if len(raw_items) > 50:
        return {"ok": False, "error": "一次最多写入 50 项"}
    by_key = catalog_map()
    plan: list[tuple[str, str]] = []
    for entry in raw_items:
        if isinstance(entry, str):
            key, value = entry.strip(), ""
        elif isinstance(entry, dict):
            key, value = str(entry.get("key") or "").strip(), str(entry.get("value") or "").strip()
        else:
            return {"ok": False, "error": "候选项格式无效"}
        if key not in by_key:
            return {"ok": False, "error": f"配置项不在内置候选表中：{key}"}
        if not value:
            value = suggest_value(key, by_key[key]["desc"])
        try:
            value = _validate_config_value(value)
        except OpsError as exc:
            return {"ok": False, "error": f"{key}：{exc}"}
        plan.append((key, value))
    if not _tunnel_ready():
        return {"ok": False, "error": _tunnel_error()}
    live, err = read_live()
    if live is None:
        return {"ok": False, "error": "离线不可写：" + (err or "")}
    results = []
    ok_n = bad_n = 0
    for key, value in plan:
        res = write_item(key, value, live=live)
        good = bool(res.get("ok"))
        if good:
            ok_n += 1
        else:
            bad_n += 1
        results.append({
            "key": key, "value": value, "ok": good, "old": res.get("old", ""),
            "now": res.get("now", ""), "error": res.get("msg") or res.get("error") or "",
        })
    return {
        "ok": True, "total": len(plan), "success": ok_n, "failed": bad_n, "results": results,
        "message": f"写入完成：成功 {ok_n}，失败 {bad_n}",
    }

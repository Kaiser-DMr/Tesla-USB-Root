#!/usr/bin/env python3
"""Tesla USB Root —— 本地 Web UI 服务（仅监听 127.0.0.1，无第三方依赖）。"""
from __future__ import annotations

import argparse
import hashlib
import json
import platform
import re
import secrets
import subprocess
import sys
import threading
import time
import traceback
import uuid
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import car_kit as kit
import rootssh_kit as rsk
import rootssh_ops as rso
import usb_core as core

ROOT = Path(__file__).resolve().parent
UI_INDEX = ROOT / "ui" / "index.html"
KIT_DIR = ROOT / "car"
OPS_LOCK = threading.Lock()
VERBOSE = False
BACKUP_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
BUNDLE_LOCK = threading.Lock()
BUNDLE_JOBS: dict[str, dict] = {}
APP_TOKEN_HEADER = "X-Tesla-USB-Root-Token"
API_TOKEN = secrets.token_urlsafe(24)


# --------------------------------------------------------------------------- #
# 状态
# --------------------------------------------------------------------------- #
def build_state() -> dict:
    devices, error = core.safe_enumerate_devices(force=True)
    return {
        "ok": True,
        "app": {
            "name": "Tesla USB Root",
            "version": "1.0.2",
            "repo": "https://github.com/Kaiser-DMr/Tesla-CMD",
        },
        "platform": platform.system().lower(),
        "platform_label": core.platform_label(),
        "running_as_root": core.is_privileged(),
        "elevation": core.elevation_info(),
        "fixed_in": core.FIXED_IN,
        "tested_in": core.TESTED_IN,
        "default_command": core.DEFAULT_COMMAND,
        "marker": {"path": core.MARKER_PATH, "content": core.MARKER_CONTENT},
        "limits": {
            "max_command_bytes": core.MAX_COMMAND_BYTES,
            "sector_size": core.SECTOR_SIZE,
            "prefix_bytes": len(core.PREFIX),
            "signature_bytes": len(core.SIGNATURE),
            "signature": core.SIGNATURE.decode("ascii"),
            "variable": "E:REMOVE_CMD=",
        },
        "backup_root": str(core.BACKUP_ROOT),
        "devices": devices,
        "devices_error": error,
        "backups": core.load_backups(),
        "tailscale": kit.info(KIT_DIR),
        "rootssh": rootssh_state(),
    }


def rootssh_state() -> dict:
    try:
        state = rsk.status()
    except Exception as exc:  # noqa: BLE001
        state = {"ok": False, "error": f"读取 RootSSH 状态失败：{exc}"}
    try:
        state["ai"] = rso.ai_public_config()
    except Exception:  # noqa: BLE001
        state["ai"] = {"base_url": "", "model": "", "has_key": False, "key_hint": ""}
    return state


# --------------------------------------------------------------------------- #
# API
# --------------------------------------------------------------------------- #
def api_preview(body: dict):
    command = body.get("command")
    if not isinstance(command, str):
        return 200, {"ok": False, "error": "缺少命令"}
    raw, error = core.validate_command(command)
    if error:
        return 200, {"ok": False, "error": error}
    payload, layout = core.build_payload(command)
    return 200, {
        "ok": True,
        "sha256": layout["sha256"],
        "layout": layout,
        "prefix_hex": payload[: min(96, len(core.PREFIX) + len(raw))].hex(),
    }


def _finish_op(op_dir: Path, meta: dict) -> None:
    try:
        (op_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def api_write(body: dict):
    command = body.get("command")
    mode = body.get("mode") if body.get("mode") in ("marker", "custom") else "custom"
    device_id = body.get("device_id")
    if not isinstance(command, str) or not isinstance(device_id, str) or not device_id:
        return 400, {"ok": False, "error": "请求参数不完整"}

    _, error = core.validate_command(command)
    if error:
        return 400, {"ok": False, "error": error}

    if not OPS_LOCK.acquire(blocking=False):
        return 409, {"ok": False, "error": "已有写入或恢复操作正在进行，请稍候"}
    try:
        # 提权前重新枚举一次，不信任 UI 传来的任何磁盘信息
        try:
            devices = core.enumerate_devices()
        except Exception as exc:  # noqa: BLE001
            return 500, {"ok": False, "error": f"刷新设备失败：{exc}"}
        device = next((d for d in devices if d["id"] == device_id), None)
        if device is None:
            return 404, {"ok": False, "error": "未找到该设备，请刷新设备列表后重试"}
        if not device["eligible"]:
            return 400, {"ok": False, "error": "设备未通过预检：" + "；".join(device["reasons"])}

        active = core.find_active_backup(device)
        if active:
            return 409, {
                "ok": False,
                "error": (f"该 U 盘已有一条未恢复的写入记录（{active.get('created_at')}）。"
                          "N-2 扇区当前是负载而不是原始数据，再次写入会把负载当成原始扇区备份。"
                          "请先在「备份与恢复」中恢复原扇区；若这是另一块同型号 U 盘，请先移动旧备份目录。"),
                "active_backup": active.get("id"),
            }

        payload, layout = core.build_payload(command)
        op_id = f"{datetime.now():%Y%m%d-%H%M%S}_{device['id']}_{uuid.uuid4().hex[:4]}"
        op_dir = core.BACKUP_ROOT / op_id
        op_dir.mkdir(parents=True, exist_ok=False)
        payload_file = op_dir / "payload.bin"
        payload_file.write_bytes(payload)
        backup_file = op_dir / "original_sector.bin"
        result_file = op_dir / "result.json"

        args = [
            "write",
            "--device", device["raw_node"],
            "--sector", str(device["target_sector"]),
            "--expected-total-sectors", str(device["total_sectors"]),
            "--payload-file", str(payload_file),
            "--backup-file", str(backup_file),
            "--result-file", str(result_file),
        ]
        started = datetime.now()
        rc, message = core.run_privileged_helper(args)
        result = core.read_json_file(result_file) or {}
        ok = bool(result.get("ok")) and bool(result.get("readback_ok"))

        meta = {
            "id": op_id,
            "status": "written" if ok else "failed",
            "created_at": started.isoformat(timespec="seconds"),
            "finished_at": datetime.now().isoformat(timespec="seconds"),
            "mode": mode,
            "command": command,
            "device": {
                "id": device["id"],
                "node": device["raw_node"],
                "name": device["name"],
                "size_human": device["size_human"],
                "total_sectors": device["total_sectors"],
            },
            "sector": device["target_sector"],
            "offset": device["target_offset"],
            "payload_sha256": layout["sha256"],
            "original_sha256": result.get("original_sha256"),
            "readback_sha256": result.get("readback_sha256"),
            "readback_ok": bool(result.get("readback_ok")),
            "backup_file": str(backup_file) if backup_file.exists() else None,
            "payload_file": str(payload_file),
            "restored_at": None,
            "restore_sha256": None,
        }
        if not ok:
            meta["error"] = result.get("error") or message or "写入失败"
            meta["stage"] = result.get("stage")
            if result.get("original_sha256") or backup_file.exists():
                # helper 可能已经写了 N-2（回读失败/超时）：不能当「什么都没发生」而允许重试，
                # 否则下一次写入会把当前 N-2（负载）当成 original_sector.bin 备份。
                meta["status"] = "needs_restore"
                if not meta.get("original_sha256") and backup_file.exists():
                    meta["original_sha256"] = hashlib.sha256(backup_file.read_bytes()).hexdigest()
        _finish_op(op_dir, meta)

        if ok:
            return 200, {"ok": True, "meta": meta, "message": "写入完成，已逐字节回读校验"}
        canceled = "取消" in (message or "")
        return 500, {"ok": False, "error": meta["error"], "meta": meta, "canceled": canceled}
    finally:
        OPS_LOCK.release()


def api_restore(body: dict):
    backup_id = body.get("backup_id")
    device_id = body.get("device_id")
    if not isinstance(backup_id, str) or not isinstance(device_id, str) or not backup_id or not device_id:
        return 400, {"ok": False, "error": "请求参数不完整"}
    if not BACKUP_ID_RE.match(backup_id) or ".." in backup_id:
        return 400, {"ok": False, "error": "备份标识无效"}

    op_dir = core.BACKUP_ROOT / backup_id
    meta = core.read_json_file(op_dir / "meta.json")
    if not meta:
        return 404, {"ok": False, "error": "未找到该备份记录"}
    if meta.get("status") not in ("written", "needs_restore"):
        return 400, {"ok": False, "error": f"该备份当前状态为「{meta.get('status')}」，无需恢复"}
    original_file = op_dir / "original_sector.bin"
    if not original_file.exists():
        return 400, {"ok": False, "error": "备份文件 original_sector.bin 不存在，无法恢复"}

    meta_device = meta.get("device") or {}
    try:
        devices = core.enumerate_devices()
    except Exception as exc:  # noqa: BLE001
        return 500, {"ok": False, "error": f"刷新设备失败：{exc}"}
    device = next((d for d in devices if d["id"] == device_id), None)
    if device is None:
        return 404, {"ok": False, "error": "未找到所选设备，请刷新设备列表后重试"}
    if not device["eligible"]:
        return 400, {"ok": False, "error": "设备未通过预检：" + "；".join(device["reasons"])}
    if (device["total_sectors"] != meta_device.get("total_sectors")
            or device["target_sector"] != meta.get("sector")
            or (device.get("name") or "") != (meta_device.get("name") or "")):
        return 400, {"ok": False, "error": "所选设备与备份记录不匹配（整盘扇区数 / 目标扇区 / 设备名不一致）"}

    if not OPS_LOCK.acquire(blocking=False):
        return 409, {"ok": False, "error": "已有写入或恢复操作正在进行，请稍候"}
    try:
        result_file = op_dir / f"restore_{uuid.uuid4().hex[:8]}.json"
        args = [
            "restore",
            "--device", device["raw_node"],
            "--sector", str(meta["sector"]),
            "--expected-total-sectors", str(meta_device["total_sectors"]),
            "--restore-file", str(original_file),
            "--expected-sha256", str(meta.get("original_sha256") or ""),
            "--result-file", str(result_file),
        ]
        _, message = core.run_privileged_helper(args)
        result = core.read_json_file(result_file) or {}
        if result.get("ok"):
            meta["status"] = "restored"
            meta["restored_at"] = datetime.now().isoformat(timespec="seconds")
            meta["restore_sha256"] = result.get("restored_sha256")
            meta["restore_device"] = {"id": device["id"], "name": device["name"], "node": device["raw_node"]}
            _finish_op(op_dir, meta)
            return 200, {"ok": True, "meta": meta, "message": "原扇区已恢复，并通过 SHA-256 校验"}
        error = result.get("error") or message or "恢复失败"
        return 500, {"ok": False, "error": error, "result": result, "canceled": "取消" in (message or "")}
    finally:
        OPS_LOCK.release()


def api_unmount(body: dict):
    device_id = body.get("device_id")
    if not isinstance(device_id, str) or not device_id:
        return 400, {"ok": False, "error": "缺少设备标识"}
    # 整个操作持锁：不只是 locked() 看一眼（TOCTOU），Darwin 的 diskutil 卸载也要和写入互斥
    if not OPS_LOCK.acquire(blocking=False):
        return 409, {"ok": False, "error": "已有写入或恢复操作正在进行，请稍候"}
    try:
        try:
            devices = core.enumerate_devices()
        except Exception as exc:  # noqa: BLE001
            return 500, {"ok": False, "error": f"刷新设备失败：{exc}"}
        device = next((d for d in devices if d["id"] == device_id), None)
        if device is None:
            return 404, {"ok": False, "error": "未找到该设备，请刷新设备列表"}
        if platform.system() == "Darwin":
            proc = subprocess.run(["diskutil", "unmountDisk", device["node"]], capture_output=True, text=True, timeout=40)
            if proc.returncode == 0:
                return 200, {"ok": True, "message": "已卸载该磁盘上的所有卷"}
            message = (proc.stderr or proc.stdout or "").strip() or "卸载失败"
            if not device["mounted"]:
                return 200, {"ok": True, "message": "该磁盘当前没有已挂载的卷"}
            return 500, {"ok": False, "error": f"卸载失败：{message}"}
        if platform.system() == "Windows":
            if not device["mounted"]:
                return 200, {"ok": True, "message": "该磁盘当前没有已挂载的卷"}
            disk_number = device["id"][4:] if device["id"].startswith("disk") else ""
            if not disk_number.isdigit():
                return 400, {"ok": False, "error": "无法识别磁盘编号"}
            result_file = core.BACKUP_ROOT / f".dismount_{uuid.uuid4().hex}.json"
            try:
                core.BACKUP_ROOT.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
            _, message = core.run_privileged_helper(
                ["dismount", "--disk", disk_number, "--result-file", str(result_file)])
            res = core.read_json_file(result_file) or {}
            try:
                result_file.unlink()
            except OSError:
                pass
            if res.get("ok"):
                return 200, {"ok": True, "message": res.get("message") or "已卸载该磁盘上的卷"}
            return 500, {"ok": False, "error": res.get("error") or message or "卸载失败",
                         "canceled": "取消" in (message or "")}
        if platform.system() == "Linux":
            if not device["mounted"]:
                return 200, {"ok": True, "message": "该磁盘当前没有已挂载的卷"}
            return 400, {"ok": False, "error": "Linux 下请手动卸载该磁盘的挂载点（umount）后重试"}
        return 400, {"ok": False, "error": "当前系统不支持自动卸载"}
    finally:
        OPS_LOCK.release()


# --------------------------------------------------------------------------- #
# 车机 Tailscale 入口（GUI 后端：stage-1 命令生成 / 离线包打包）
# --------------------------------------------------------------------------- #
def _bundle_job_public(job: dict) -> dict:
    return {
        "id": job["id"], "state": job["state"], "kind": job["kind"], "arch": job["arch"], "version": job["version"],
        "stage": job["stage"], "percent": job["percent"], "logs": list(job["logs"][-40:]),
        "result": job.get("result"), "error": job.get("error"),
    }


def api_tailscale_prepare(body: dict):
    try:
        result = kit.stage1_command(body.get("url"), body.get("key"), body.get("hostname") or "tesla-mcu")
    except kit.KitError as exc:
        return 400, {"ok": False, "error": str(exc)}
    payload = {"ok": True}
    payload.update(result)
    return 200, payload


def _run_bundle_job(job: dict) -> None:
    def progress(stage, percent=None, line=None):
        job["stage"] = stage
        if percent is not None:
            job["percent"] = max(0, min(100, int(percent)))
        if line:
            job["logs"].append(line)
            if len(job["logs"]) > 80:
                job["logs"] = job["logs"][-80:]

    try:
        result = kit.build_bundle(KIT_DIR, job["kind"], arch=job["arch"], version=job["version"], progress=progress)
        job["result"] = result
        job["state"] = "done"
        job["stage"] = "完成"
        job["percent"] = 100
    except kit.KitError as exc:
        job["state"] = "error"
        job["error"] = str(exc)
        job["logs"].append("错误：" + str(exc))
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        job["state"] = "error"
        job["error"] = f"内部错误：{exc}"
        job["logs"].append("错误：" + job["error"])
    finally:
        job["finished_at"] = time.time()


def api_tailscale_bundle(body: dict):
    try:
        spec = kit.validate_bundle_request(body.get("kind"), body.get("arch"), body.get("version"))
    except kit.KitError as exc:
        return 400, {"ok": False, "error": str(exc)}
    with BUNDLE_LOCK:
        if any(j["state"] == "running" for j in BUNDLE_JOBS.values()):
            return 409, {"ok": False, "error": "已有打包任务在进行，请稍候"}
        if len(BUNDLE_JOBS) > 12:
            finished = sorted((j for j in BUNDLE_JOBS.values() if j["state"] != "running"),
                              key=lambda j: j.get("started_at", 0))
            for old in finished[: max(0, len(BUNDLE_JOBS) - 8)]:
                BUNDLE_JOBS.pop(old["id"], None)
        job = {
            "id": uuid.uuid4().hex[:10], "state": "running", "kind": spec["kind"], "arch": spec["arch"],
            "version": spec["version"], "stage": "准备中", "percent": 0, "logs": [],
            "result": None, "error": None, "started_at": time.time(), "finished_at": None,
        }
        BUNDLE_JOBS[job["id"]] = job
    threading.Thread(target=_run_bundle_job, args=(job,), daemon=True).start()
    return 200, {"ok": True, "job": _bundle_job_public(job)}


def api_tailscale_job_status(job_id: str) -> dict:
    job = BUNDLE_JOBS.get(str(job_id or ""))
    if not job:
        return {"ok": False, "error": "任务不存在或已过期"}
    return {"ok": True, "job": _bundle_job_public(job)}


def api_tailscale_reveal(body: dict):
    dist = (KIT_DIR / "dist").resolve()
    try:
        dist.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return 500, {"ok": False, "error": f"无法创建目录：{exc}"}
    target = body.get("path")
    if target:
        candidate = Path(str(target)).resolve()
        if candidate != dist and dist not in candidate.parents:
            return 400, {"ok": False, "error": "只允许打开 car/dist 目录内的文件"}
        target_path = candidate if candidate.is_dir() else candidate.parent
    else:
        target_path = dist
    try:
        sysname = platform.system()
        if sysname == "Darwin":
            subprocess.Popen(["open", str(target_path)])
        elif sysname == "Windows":
            subprocess.Popen(["explorer", str(target_path)])
        else:
            subprocess.Popen(["xdg-open", str(target_path)])
    except OSError as exc:
        return 500, {"ok": False, "error": f"无法打开文件夹：{exc}"}
    return 200, {"ok": True, "path": str(target_path), "message": "已打开文件夹"}


# --------------------------------------------------------------------------- #
# 车机 Root SSH 通道
# --------------------------------------------------------------------------- #
def _rootssh_nic(ip: str):
    ip = str(ip or "").strip()
    if not ip:
        ip = rsk.primary_ip()
    if not ip:
        return None, None, "未探测到可用的电脑 IP，请先连接 Wi-Fi 或刷新网卡"
    try:
        nic = rsk.find_nic(ip)
    except rsk.KitError as exc:
        return None, None, str(exc)
    if not nic:
        return None, None, f"所选网卡 IP 不在本机网卡列表中：{ip}"
    return nic, ip, None


def api_rootssh_nics(body: dict):
    try:
        nics = rsk.list_nics(force=True)
    except rsk.KitError as exc:
        return 500, {"ok": False, "error": str(exc)}
    return 200, {"ok": True, "nics": nics, "primary_ip": next((n["ip"] for n in nics if n.get("primary")), "")}


def api_rootssh_start(body: dict):
    nic, ip, err = _rootssh_nic(body.get("nic_ip"))
    if err:
        return 400, {"ok": False, "error": err}
    res = rsk.service_start([ip], nic.get("mac", ""), bind_host=ip)
    if not res.get("ok"):
        return 500, res
    res["trigger"] = rsk.trigger_command([ip])
    res["nic"] = nic
    res["status"] = rootssh_state()
    return 200, res


def api_rootssh_stop(body: dict):
    res = rsk.service_stop()
    res["status"] = rootssh_state()
    return 200, res


def api_rootssh_make_usb(body: dict):
    device_id = body.get("device_id")
    if not isinstance(device_id, str) or not device_id:
        return 400, {"ok": False, "error": "请先选择要写入的 U 盘"}
    nic, ip, err = _rootssh_nic(body.get("nic_ip"))
    if err:
        return 400, {"ok": False, "error": err}
    try:
        trigger = rsk.trigger_command([ip])
    except rsk.KitError as exc:
        return 400, {"ok": False, "error": str(exc)}
    _, cmd_err = core.validate_command(trigger)
    if cmd_err:
        return 400, {"ok": False, "error": "触发命令不合法：" + cmd_err}
    payload, layout = core.build_payload(trigger)

    started = rsk.service_start([ip], nic.get("mac", ""), bind_host=ip)
    if not started.get("ok"):
        return 500, started

    code, written = api_write({"device_id": device_id, "command": trigger, "mode": "custom"})
    if not written.get("ok"):
        written = dict(written)
        written.setdefault("error", "写入 U 盘失败")
        written["services_started"] = True
        try:
            rsk.service_stop()
            written["services_stopped"] = True
        except Exception:  # noqa: BLE001
            written["services_stopped"] = False
        written["trigger"] = trigger
        written["start"] = started
        return code if code >= 400 else 500, written
    return 200, {
        "ok": True,
        "message": "U 盘制作完成（只写 N-2 扇区），SSH 通道服务已启动；插到车机等 3~5 秒再拔出",
        "meta": written.get("meta"),
        "start": started,
        "trigger": trigger,
        "trigger_bytes": len(trigger.encode("utf-8")),
        "payload_sha256": layout["sha256"],
        "ssh_command": rsk.ssh_command_display(),
        "status": rootssh_state(),
    }


def api_rootssh_inspect(body: dict):
    device_id = body.get("device_id")
    if not isinstance(device_id, str) or not device_id:
        return 400, {"ok": False, "error": "请先选择 U 盘"}
    try:
        devices = core.enumerate_devices()
    except Exception as exc:  # noqa: BLE001
        return 500, {"ok": False, "error": f"刷新设备失败：{exc}"}
    device = next((d for d in devices if d["id"] == device_id), None)
    if device is None:
        return 404, {"ok": False, "error": "未找到该设备，请刷新设备列表"}
    if not device.get("eligible"):
        return 400, {"ok": False, "error": "设备未通过预检：" + "；".join(device.get("reasons") or [])}
    res = rsk.inspect_device(device)
    return 200, res


def api_rootssh_restore(body: dict):
    device_id = body.get("device_id")
    if not isinstance(device_id, str) or not device_id:
        return 400, {"ok": False, "error": "请先选择 U 盘"}
    try:
        devices = core.enumerate_devices()
    except Exception as exc:  # noqa: BLE001
        return 500, {"ok": False, "error": f"刷新设备失败：{exc}"}
    device = next((d for d in devices if d["id"] == device_id), None)
    if device is None:
        return 404, {"ok": False, "error": "未找到该设备，请刷新设备列表"}
    active = core.find_active_backup(device)
    if not active:
        return 400, {"ok": False, "error": "该 U 盘没有待恢复的写入记录（可能已经恢复过）"}
    return api_restore({"backup_id": active["id"], "device_id": device_id})


def api_rootssh_open_terminal(body: dict):
    res = rsk.open_root_terminal()
    return (200 if res.get("ok") else 500), res


def api_rootssh_install_deps(body: dict):
    res = rsk.install_asyncssh()
    status = rootssh_state()
    res["status"] = status
    return (200 if res.get("ok") else 500), res


def api_rootssh_config_dump(body: dict):
    try:
        data = rso.dump_config()
    except Exception as exc:  # noqa: BLE001
        return 500, {"ok": False, "error": f"读取配置失败：{exc}"}
    out = {"ok": True}
    out.update(data)
    return 200, out


def api_rootssh_config_write(body: dict):
    res = rso.write_item(body.get("key"), body.get("value"))
    return (200 if res.get("ok") else 400), res


def api_rootssh_config_restore(body: dict):
    res = rso.restore_item(body.get("key"))
    return (200 if res.get("ok") else 400), res


def api_rootssh_config_restore_all(body: dict):
    res = rso.restore_all()
    return (200 if res.get("ok") else 400), res


def api_rootssh_config_export(body: dict):
    res = rso.export_csv()
    return 200, res


def api_rootssh_config_probe(body: dict):
    res = rso.probe_car()
    return 200, res


def api_rootssh_exec(body: dict):
    res = rso.start_command(body.get("command"), body.get("timeout") or 120)
    return (200 if res.get("ok") else 400), res


def api_rootssh_exec_stop(body: dict):
    res = rso.stop_command(body.get("id"))
    return (200 if res.get("ok") else 404), res


def api_rootssh_files_list(body: dict):
    res = rso.list_dir(body.get("path") or "/")
    return (200 if res.get("ok") else 400), res


def api_rootssh_files_read(body: dict):
    res = rso.read_file(body.get("path"))
    return (200 if res.get("ok") else 400), res


def api_rootssh_files_save(body: dict):
    res = rso.save_file(body.get("path"), body.get("content"))
    return (200 if res.get("ok") else 400), res


def api_rootssh_files_restore(body: dict):
    res = rso.restore_bak(body.get("path"))
    return (200 if res.get("ok") else 400), res


def api_rootssh_files_upload(body: dict):
    res = rso.upload_file(body.get("dir") or "/", body.get("filename"), body.get("content_base64"))
    return (200 if res.get("ok") else 400), res


def api_rootssh_files_download(body: dict):
    res = rso.download_file(body.get("path"))
    return (200 if res.get("ok") else 400), res


def api_rootssh_ai_config(body: dict):
    res = rso.save_ai_config(body)
    return (200 if res.get("ok") else 400), res


def api_rootssh_ai_test(body: dict):
    res = rso.test_ai(body)
    return (200 if res.get("ok") else 400), res


def api_rootssh_ai_match(body: dict):
    res = rso.ai_match(body)
    return (200 if res.get("ok") else 400), res


def api_rootssh_ai_write(body: dict):
    res = rso.ai_write(body)
    return (200 if res.get("ok") else 400), res


ROUTES = {
    "/api/preview": api_preview,
    "/api/write": api_write,
    "/api/restore": api_restore,
    "/api/unmount": api_unmount,
    "/api/tailscale/prepare": api_tailscale_prepare,
    "/api/tailscale/bundle": api_tailscale_bundle,
    "/api/tailscale/reveal": api_tailscale_reveal,
    "/api/rootssh/nics": api_rootssh_nics,
    "/api/rootssh/start": api_rootssh_start,
    "/api/rootssh/stop": api_rootssh_stop,
    "/api/rootssh/make-usb": api_rootssh_make_usb,
    "/api/rootssh/inspect": api_rootssh_inspect,
    "/api/rootssh/restore": api_rootssh_restore,
    "/api/rootssh/open-terminal": api_rootssh_open_terminal,
    "/api/rootssh/install-deps": api_rootssh_install_deps,
    "/api/rootssh/config/write": api_rootssh_config_write,
    "/api/rootssh/config/restore": api_rootssh_config_restore,
    "/api/rootssh/config/restore-all": api_rootssh_config_restore_all,
    "/api/rootssh/config/export": api_rootssh_config_export,
    "/api/rootssh/config/probe": api_rootssh_config_probe,
    "/api/rootssh/exec": api_rootssh_exec,
    "/api/rootssh/exec/stop": api_rootssh_exec_stop,
    "/api/rootssh/files/list": api_rootssh_files_list,
    "/api/rootssh/files/read": api_rootssh_files_read,
    "/api/rootssh/files/save": api_rootssh_files_save,
    "/api/rootssh/files/restore": api_rootssh_files_restore,
    "/api/rootssh/files/upload": api_rootssh_files_upload,
    "/api/rootssh/files/download": api_rootssh_files_download,
    "/api/rootssh/ai/config": api_rootssh_ai_config,
    "/api/rootssh/ai/test": api_rootssh_ai_test,
    "/api/rootssh/ai/match": api_rootssh_ai_match,
    "/api/rootssh/ai/write": api_rootssh_ai_write,
}


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    server_version = "TeslaUSBRoot/1.0"

    def log_message(self, fmt, *args):  # noqa: A003
        if VERBOSE:
            sys.stderr.write("[http] " + (fmt % args) + "\n")

    def _host_ok(self) -> bool:
        """只接受经 127.0.0.1 / localhost 访问且同源的请求（防 DNS rebinding / 跨站）。"""
        port = self.server.server_address[1]
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
        host = (self.headers.get("Host") or "").strip().lower()
        if host not in allowed:
            return False
        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin and origin not in {f"http://{h}" for h in allowed}:
            return False
        site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if site and site not in ("same-origin", "none"):
            return False
        return True

    def _token_ok(self) -> bool:
        given = self.headers.get(APP_TOKEN_HEADER) or ""
        return secrets.compare_digest(given.encode("utf-8", "replace"), API_TOKEN.encode("utf-8"))

    def _send(self, code: int, body: bytes, content_type: str):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, code: int, obj: dict):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > 25_000_000:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        except Exception:
            return {}

    def do_GET(self):  # noqa: N802
        path = urlparse(self.path).path
        try:
            if not self._host_ok():
                self._json(403, {"ok": False, "error": "Host 校验失败：只允许通过 127.0.0.1 / localhost 访问"})
                return
            if path in ("/", "/index.html"):
                html = UI_INDEX.read_text(encoding="utf-8")
                # 只替换 meta 的 content 属性（恰好 1 处）：全局 replace 会把 JS 里的占位符比较
                # 也换成真 token，导致 API_TOKEN 变成空字符串（issue #3）。
                html = html.replace('content="__TESLA_API_TOKEN__"', f'content="{API_TOKEN}"', 1)
                self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
            elif path.startswith("/api/") and not self._token_ok():
                self._json(403, {"ok": False, "error": "请求令牌无效，请刷新页面后重试"})
            elif path == "/api/state":
                self._json(200, build_state())
            elif path == "/api/devices":
                devices, error = core.safe_enumerate_devices(force=True)
                self._json(200, {"ok": True, "devices": devices, "devices_error": error})
            elif path == "/api/backups":
                self._json(200, {"ok": True, "backups": core.load_backups()})
            elif path == "/api/tailscale/bundle/status":
                query = parse_qs(urlparse(self.path).query)
                job_id = (query.get("id") or [""])[0]
                self._json(200, api_tailscale_job_status(job_id))
            elif path == "/api/rootssh/status":
                self._json(200, {"ok": True, **rootssh_state()})
            elif path == "/api/rootssh/config":
                code, obj = api_rootssh_config_dump({})
                self._json(code, obj)
            elif path == "/api/rootssh/exec/status":
                query = parse_qs(urlparse(self.path).query)
                job_id = (query.get("id") or [""])[0]
                self._json(200, rso.command_job_status(job_id))
            elif path == "/favicon.ico":
                self._send(204, b"", "image/x-icon")
            else:
                self._json(404, {"ok": False, "error": "not found"})
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._json(500, {"ok": False, "error": f"内部错误：{exc}"})

    def do_POST(self):  # noqa: N802
        path = urlparse(self.path).path
        if not self._host_ok():
            return self._json(403, {"ok": False, "error": "Host 校验失败：只允许通过 127.0.0.1 / localhost 访问"})
        if not self._token_ok():
            return self._json(403, {"ok": False, "error": "请求令牌无效，请刷新页面后重试"})
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            return self._json(415, {"ok": False, "error": "Content-Type 必须为 application/json"})
        handler = ROUTES.get(path)
        if handler is None:
            return self._json(404, {"ok": False, "error": "not found"})
        body = self._read_json()
        try:
            code, obj = handler(body)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            code, obj = 500, {"ok": False, "error": f"内部错误：{exc}"}
        self._json(code, obj)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def find_port(preferred: int) -> int:
    for port in range(preferred, preferred + 20):
        try:
            with __import__("socket").socket(__import__("socket").AF_INET, __import__("socket").SOCK_STREAM) as sock:
                sock.bind(("127.0.0.1", port))
            return port
        except OSError:
            continue
    return 0


VIEW_LABELS = {"usb": "U 盘 Root 写入", "car": "车机 Tailscale 入口", "rootssh": "车机 Root SSH"}


def page_url(port: int, view: str = "usb") -> str:
    """返回浏览器打开的地址；view=car/rootssh 时带上 ?view=... 直接进入对应标签。"""
    url = f"http://127.0.0.1:{port}/"
    if view in ("car", "rootssh"):
        url += f"?view={view}"
    return url


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Tesla USB Root local UI")
    parser.add_argument("--port", type=int, default=8686)
    parser.add_argument(
        "--view", choices=tuple(VIEW_LABELS), default="usb",
        help="启动后默认打开的标签页：usb=U 盘 Root 写入（默认），car=车机 Tailscale 入口，rootssh=车机 Root SSH",
    )
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    return parser


def main(argv=None) -> int:
    global VERBOSE
    args = build_parser().parse_args(argv)
    VERBOSE = args.verbose

    if not UI_INDEX.exists():
        print(f"[错误] 找不到界面文件：{UI_INDEX}", file=sys.stderr)
        return 1

    port = find_port(args.port)
    server = Server(("127.0.0.1", port), Handler)
    url = page_url(server.server_address[1], args.view)

    print("=" * 62)
    print("  Tesla USB Root · 一键 U 盘 Root 工具")
    print(f"  界面地址 : {url}")
    print(f"  默认标签 : {VIEW_LABELS[args.view]}")
    print(f"  运行平台 : {core.platform_label()}")
    print(f"  提权方式 : {core.elevation_info()['label']}")
    print(f"  备份目录 : {core.BACKUP_ROOT}")
    print("  仅监听本机 127.0.0.1，按 Ctrl+C 退出")
    print("=" * 62)

    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出。")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

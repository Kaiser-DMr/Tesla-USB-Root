#!/usr/bin/env python3
"""特权辅助程序：只做一件事 —— 在整盘 N-2 扇区上做备份 / 写入 / 恢复 / 回读校验。

支持 macOS / Linux（/dev 设备节点）与 Windows（\\\\.\\PhysicalDriveN 物理磁盘）。
由 app.py 通过系统授权弹窗（macOS: osascript / Linux: pkexec / Windows: UAC）或管理员身份直接调用。
所有安全校验都会在这里独立重做一遍（不信任上层传入的参数）：
  * 设备逻辑块大小必须为 512 字节
  * 设备总扇区数必须与预检一致，目标扇区必须恰好为 N-2
  * 扇区 0 必须带 0x55AA 的 MBR 签名，禁止 GPT 保护性 MBR（0xEE）
  * 目标扇区不能落在 MBR 任何分区表项覆盖的范围内
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import platform
import struct
import subprocess
import sys
from datetime import datetime
from pathlib import Path

SECTOR = 512

DKIOCGETBLOCKCOUNT = 0x40086411  # _IOR('d', 17, uint64_t)  macOS
DKIOCGETBLOCKSIZE = 0x40046418   # _IOR('d', 24, uint32_t)  macOS
BLKGETSIZE64 = 0x80081272        # Linux
BLKSSZGET = 0x1268               # Linux


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _read_at(fd: int, offset: int, size: int) -> bytes:
    try:
        return os.pread(fd, size, offset)
    except (AttributeError, OSError):
        os.lseek(fd, offset, os.SEEK_SET)
        chunks = []
        remaining = size
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)


def _write_at(fd: int, offset: int, data: bytes) -> int:
    try:
        return os.pwrite(fd, data, offset)
    except (AttributeError, OSError):
        os.lseek(fd, offset, os.SEEK_SET)
        total = 0
        while total < len(data):
            n = os.write(fd, data[total:])
            if n <= 0:
                break
            total += n
        return total


def _win_open(path: str, write: bool):
    """Windows：用 CreateFileW 打开物理磁盘（写模式带 FILE_FLAG_WRITE_THROUGH），再包成 Python fd。"""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    GENERIC_READ = 0x80000000
    GENERIC_WRITE = 0x40000000
    FILE_SHARE_READ = 0x00000001
    FILE_SHARE_WRITE = 0x00000002
    OPEN_EXISTING = 3
    FILE_ATTRIBUTE_NORMAL = 0x00000080
    FILE_FLAG_WRITE_THROUGH = 0x80000000
    access = GENERIC_READ | (GENERIC_WRITE if write else 0)
    flags = FILE_ATTRIBUTE_NORMAL | (FILE_FLAG_WRITE_THROUGH if write else 0)
    handle = k32.CreateFileW(path, access, FILE_SHARE_READ | FILE_SHARE_WRITE, None,
                             OPEN_EXISTING, flags, None)
    if handle in (None, 0) or handle == wintypes.HANDLE(-1).value:
        err = ctypes.get_last_error()
        raise OSError(err, f"CreateFileW 失败（WinError {err}）")
    try:
        fd_flags = (os.O_RDWR if write else os.O_RDONLY) | getattr(os, "O_BINARY", 0)
        return msvcrt.open_osfhandle(handle, fd_flags)
    except OSError:
        k32.CloseHandle(handle)
        raise


def _open_device(path: str, write: bool) -> int:
    """打开原始设备（或测试用普通文件），返回 fd。"""
    if platform.system() == "Windows" and path.startswith("\\\\.\\"):
        return _win_open(path, write)
    return os.open(path, os.O_RDWR if write else os.O_RDONLY)


def _win_disk_geometry(fd: int):
    """Windows：IOCTL_DISK_GET_DRIVE_GEOMETRY_EX 读取整盘字节数与每扇区字节数。"""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.DeviceIoControl.restype = wintypes.BOOL
    k32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                    wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    IOCTL_DISK_GET_DRIVE_GEOMETRY_EX = 0x000700A0
    buf = ctypes.create_string_buffer(256)
    returned = wintypes.DWORD(0)
    ok = k32.DeviceIoControl(msvcrt.get_osfhandle(fd), IOCTL_DISK_GET_DRIVE_GEOMETRY_EX, None, 0,
                             buf, len(buf), ctypes.byref(returned), None)
    if not ok:
        err = ctypes.get_last_error()
        raise OSError(err, f"DeviceIoControl(DISK_GEOMETRY_EX) 失败（WinError {err}）")
    _cyl, _media, _tracks, _spt, bytes_per_sector, disk_size = struct.unpack_from("<QIIIIQ", buf.raw, 0)
    if not bytes_per_sector:
        raise OSError(0, "设备报告的逻辑扇区大小为 0")
    return int(disk_size // bytes_per_sector), int(bytes_per_sector)


def device_geometry(fd: int, path: str):
    """返回 (总扇区数, 逻辑块大小)。/dev 与 \\\\.\\PhysicalDriveN 走 ioctl，普通文件按 512B 扇区计算（测试用）。"""
    sysname = platform.system()
    if path.startswith("/dev/") and sysname == "Darwin":
        import fcntl
        buf = bytearray(8)
        fcntl.ioctl(fd, DKIOCGETBLOCKCOUNT, buf, True)
        blocks = struct.unpack("Q", buf)[0]
        buf2 = bytearray(4)
        fcntl.ioctl(fd, DKIOCGETBLOCKSIZE, buf2, True)
        bs = struct.unpack("I", buf2)[0]
        return int(blocks), int(bs)
    if path.startswith("/dev/") and sysname == "Linux":
        import fcntl
        buf = bytearray(8)
        fcntl.ioctl(fd, BLKGETSIZE64, buf)
        total_bytes = struct.unpack("Q", buf)[0]
        buf2 = bytearray(4)
        fcntl.ioctl(fd, BLKSSZGET, buf2)
        bs = struct.unpack("I", buf2)[0]
        return int(total_bytes // bs), int(bs)
    if sysname == "Windows" and path.startswith("\\\\.\\"):
        return _win_disk_geometry(fd)
    st = os.fstat(fd)
    return st.st_size // SECTOR, SECTOR


def parse_mbr(sector0: bytes):
    """解析 MBR 的 4 个主分区表项；无 0x55AA 签名时返回 None。"""
    if len(sector0) < SECTOR or sector0[510:512] != b"\x55\xaa":
        return None
    parts = []
    for i in range(4):
        entry = sector0[446 + 16 * i: 446 + 16 * (i + 1)]
        parts.append({
            "index": i + 1,
            "status": entry[0],
            "type": entry[4],
            "start": int.from_bytes(entry[8:12], "little"),
            "count": int.from_bytes(entry[12:16], "little"),
        })
    return parts


def prepare_target(fd: int, device: str, sector: int, expected_n, result: dict):
    """独立复核设备几何 + MBR + 目标扇区安全性。返回总扇区数；失败时写入 result['error'] 并返回 None。"""
    try:
        n, bs = device_geometry(fd, device)
    except OSError as exc:
        result["stage"] = "geometry"
        result["error"] = f"读取设备几何信息失败：{exc}"
        return None
    result["total_sectors"] = n
    result["block_size"] = bs
    if bs != SECTOR:
        result["stage"] = "geometry"
        result["error"] = f"设备逻辑块大小为 {bs} 字节，需要 512 字节"
        return None
    if n <= 2:
        result["stage"] = "geometry"
        result["error"] = "设备扇区数异常，拒绝操作"
        return None
    if expected_n is not None and n != expected_n:
        result["stage"] = "geometry"
        result["error"] = f"设备容量与预检不一致（期望 {expected_n} 扇区，实际 {n} 扇区），请刷新设备列表后重试"
        return None
    if sector != n - 2:
        result["stage"] = "verify"
        result["error"] = f"目标扇区必须为整盘 N-2（N={n}，收到 {sector}），拒绝操作"
        return None
    result["stage"] = "verify"
    try:
        sector0 = _read_at(fd, 0, SECTOR)
    except OSError as exc:
        result["error"] = f"读取扇区 0 失败：{exc}"
        return None
    if len(sector0) != SECTOR:
        result["error"] = "读取扇区 0 失败：返回字节数不足"
        return None
    parts = parse_mbr(sector0)
    if parts is None:
        result["error"] = "扇区 0 不是有效的 MBR（缺少 0x55AA 签名），拒绝操作"
        return None
    for part in parts:
        if part["count"] <= 0:
            continue
        if part["type"] == 0xEE:
            result["error"] = "检测到 GPT 保护性分区（类型 0xEE），拒绝操作"
            return None
        if part["start"] <= sector < part["start"] + part["count"]:
            result["error"] = f"目标扇区 {sector} 位于 MBR 分区 {part['index']} 内（LBA {part['start']}+{part['count']}），拒绝操作"
            return None
    result["mbr_partitions"] = parts
    return n


def _sync(fd: int):
    try:
        os.fsync(fd)
    except OSError:
        pass


def cmd_write(args) -> dict:
    result = {"ok": False, "op": "write", "device": args.device, "sector": args.sector,
              "stage": "init", "started_at": now_iso()}

    def fail(stage: str, message: str) -> dict:
        result["stage"] = stage
        result["error"] = message
        result["finished_at"] = now_iso()
        return result

    try:
        payload = Path(args.payload_file).read_bytes()
    except OSError as exc:
        return fail("payload", f"读取负载文件失败：{exc}")
    if len(payload) != SECTOR:
        return fail("payload", f"负载长度必须为 512 字节，实际 {len(payload)} 字节")
    result["payload_sha256"] = sha256_hex(payload)

    result["stage"] = "open"
    try:
        fd = _open_device(args.device, True)
    except OSError as exc:
        return fail("open", f"无法以读写方式打开设备：{exc.strerror or exc}")
    try:
        if prepare_target(fd, args.device, args.sector, args.expected_total_sectors, result) is None:
            return fail(result.get("stage", "verify"), result.get("error", "预检失败"))

        # 1) 备份原始 N-2 扇区（先写临时文件再原子替换，并回读校验 SHA-256）
        result["stage"] = "backup"
        try:
            original = _read_at(fd, args.sector * SECTOR, SECTOR)
        except OSError as exc:
            return fail("backup", f"读取原始 N-2 扇区失败：{exc}")
        if len(original) != SECTOR:
            return fail("backup", "读取原始 N-2 扇区失败：返回字节数不足")
        result["original_sha256"] = sha256_hex(original)

        backup_path = Path(args.backup_file)
        try:
            backup_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = backup_path.with_name(backup_path.name + ".tmp")
            with open(tmp, "wb") as handle:
                handle.write(original)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, backup_path)
            try:
                os.chmod(backup_path, 0o600)
            except OSError:
                pass
            if sha256_hex(backup_path.read_bytes()) != result["original_sha256"]:
                return fail("backup", "备份文件回读校验失败")
        except OSError as exc:
            return fail("backup", f"写入备份文件失败：{exc}")
        result["backup_file"] = str(backup_path)
        result["backup_sha256"] = result["original_sha256"]

        # 2) 只写整盘 N-2 扇区
        result["stage"] = "write"
        try:
            wrote = _write_at(fd, args.sector * SECTOR, payload)
        except OSError as exc:
            return fail("write", f"写入 N-2 扇区失败：{exc}")
        if wrote != SECTOR:
            return fail("write", f"写入不完整：{wrote}/512 字节")
        _sync(fd)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass

    # 3) 重新打开设备逐字节回读校验
    result["stage"] = "readback"
    try:
        fd2 = _open_device(args.device, False)
        try:
            readback = _read_at(fd2, args.sector * SECTOR, SECTOR)
        finally:
            os.close(fd2)
    except OSError as exc:
        return fail("readback", f"回读校验失败：{exc}")
    if len(readback) != SECTOR:
        return fail("readback", "回读校验失败：返回字节数不足")
    result["readback_sha256"] = sha256_hex(readback)
    result["readback_ok"] = readback == payload
    if not result["readback_ok"]:
        return fail("readback", "回读内容与负载不一致，校验失败")
    result["stage"] = "done"
    result["ok"] = True
    result["finished_at"] = now_iso()
    return result


def cmd_restore(args) -> dict:
    result = {"ok": False, "op": "restore", "device": args.device, "sector": args.sector,
              "stage": "init", "started_at": now_iso()}

    def fail(stage: str, message: str) -> dict:
        result["stage"] = stage
        result["error"] = message
        result["finished_at"] = now_iso()
        return result

    try:
        original = Path(args.restore_file).read_bytes()
    except OSError as exc:
        return fail("payload", f"读取备份文件失败：{exc}")
    if len(original) != SECTOR:
        return fail("payload", f"备份文件长度必须为 512 字节，实际 {len(original)} 字节")
    digest = sha256_hex(original)
    result["expected_sha256"] = args.expected_sha256 or digest
    result["backup_sha256"] = digest
    if args.expected_sha256 and digest != args.expected_sha256.lower():
        return fail("payload", "备份文件 SHA-256 与记录不一致，拒绝恢复")

    result["stage"] = "open"
    try:
        fd = _open_device(args.device, True)
    except OSError as exc:
        return fail("open", f"无法以读写方式打开设备：{exc.strerror or exc}")
    try:
        if prepare_target(fd, args.device, args.sector, args.expected_total_sectors, result) is None:
            return fail(result.get("stage", "verify"), result.get("error", "预检失败"))
        result["stage"] = "write"
        try:
            wrote = _write_at(fd, args.sector * SECTOR, original)
        except OSError as exc:
            return fail("write", f"写回原扇区失败：{exc}")
        if wrote != SECTOR:
            return fail("write", f"写回不完整：{wrote}/512 字节")
        _sync(fd)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass

    result["stage"] = "readback"
    try:
        fd2 = _open_device(args.device, False)
        try:
            readback = _read_at(fd2, args.sector * SECTOR, SECTOR)
        finally:
            os.close(fd2)
    except OSError as exc:
        return fail("readback", f"回读校验失败：{exc}")
    if len(readback) != SECTOR:
        return fail("readback", "回读校验失败：返回字节数不足")
    result["readback_sha256"] = sha256_hex(readback)
    result["readback_ok"] = readback == original and result["readback_sha256"] == result["expected_sha256"]
    if not result["readback_ok"]:
        return fail("readback", "回读内容与备份不一致，校验失败")
    result["restored_sha256"] = result["readback_sha256"]
    result["stage"] = "done"
    result["ok"] = True
    result["finished_at"] = now_iso()
    return result


def cmd_inspect(args) -> dict:
    """只读检查：读取整盘 N-2 扇区并返回十六进制内容（不做任何写入）。"""
    result = {"ok": False, "op": "inspect", "device": args.device, "sector": args.sector,
              "stage": "init", "started_at": now_iso()}

    def fail(stage: str, message: str) -> dict:
        result["stage"] = stage
        result["error"] = message
        result["finished_at"] = now_iso()
        return result

    result["stage"] = "open"
    try:
        fd = _open_device(args.device, False)
    except OSError as exc:
        return fail("open", f"无法打开设备：{exc.strerror or exc}")
    try:
        try:
            n, bs = device_geometry(fd, args.device)
        except OSError as exc:
            return fail("geometry", f"读取设备几何信息失败：{exc}")
        result["total_sectors"] = n
        result["block_size"] = bs
        if bs != SECTOR:
            return fail("geometry", f"设备逻辑块大小为 {bs} 字节，需要 512 字节")
        if n <= 2:
            return fail("geometry", "设备扇区数异常，拒绝操作")
        if args.expected_total_sectors is not None and n != args.expected_total_sectors:
            return fail("geometry", f"设备容量与预检不一致（期望 {args.expected_total_sectors} 扇区，实际 {n} 扇区），请刷新设备列表后重试")
        if args.sector != n - 2:
            return fail("verify", f"目标扇区必须为整盘 N-2（N={n}，收到 {args.sector}）")
        try:
            data = _read_at(fd, args.sector * SECTOR, SECTOR)
        except OSError as exc:
            return fail("read", f"读取 N-2 扇区失败：{exc}")
        if len(data) != SECTOR:
            return fail("read", "读取 N-2 扇区失败：返回字节数不足")
        result["sector_hex"] = data.hex()
        result["sha256"] = sha256_hex(data)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    result["stage"] = "done"
    result["ok"] = True
    result["finished_at"] = now_iso()
    return result


def _powershell_exe() -> str:
    import shutil
    exe = shutil.which("powershell.exe") or shutil.which("powershell")
    if exe:
        return exe
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    candidate = Path(root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    if candidate.exists():
        return str(candidate)
    raise RuntimeError("未找到 powershell.exe（Windows 10/11 系统自带）")


def cmd_dismount(args) -> dict:
    """Windows：在管理员权限下移除该磁盘所有卷的盘符（临时卸载，重新插拔后恢复），不会写磁盘数据。"""
    result = {"ok": False, "op": "dismount", "disk": args.disk, "stage": "init", "started_at": now_iso()}

    def fail(stage: str, message: str) -> dict:
        result["stage"] = stage
        result["error"] = message
        result["finished_at"] = now_iso()
        return result

    if platform.system() != "Windows":
        return fail("platform", "dismount 仅在 Windows 下使用")
    disk = int(args.disk)
    if disk < 0:
        return fail("args", "磁盘编号无效")
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        "$ProgressPreference = 'SilentlyContinue'\n"
        "$disk = %d\n"
        "try {\n"
        "  $parts = @(Get-Partition -DiskNumber $disk -ErrorAction Stop | Where-Object { $_.DriveLetter })\n"
        "  if ($parts.Count -eq 0) { Write-Output 'NO_VOLUMES'; exit 0 }\n"
        "  $letters = @()\n"
        "  foreach ($p in $parts) {\n"
        "    $letter = [string]$p.DriveLetter\n"
        "    Remove-PartitionAccessPath -DiskNumber $disk -PartitionNumber $p.PartitionNumber -AccessPath ($letter + ':\\') -ErrorAction Stop\n"
        "    $letters += $letter\n"
        "  }\n"
        "  Write-Output ('DISMISSED:' + ($letters -join ','))\n"
        "} catch { Write-Output ('ERROR:' + $_.Exception.Message); exit 1 }\n"
    ) % disk
    try:
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        proc = subprocess.run([_powershell_exe(), "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                              capture_output=True, text=True, timeout=90)
    except Exception as exc:  # noqa: BLE001
        return fail("exec", f"卸载失败：{exc}")
    out = (proc.stdout or "").strip()
    if "NO_VOLUMES" in out:
        result.update(ok=True, letters=[], message="该磁盘当前没有已挂载的卷", finished_at=now_iso())
        return result
    if "DISMISSED:" in out:
        tail = out.split("DISMISSED:", 1)[1].strip().splitlines()[0]
        letters = [x.strip() for x in tail.split(",") if x.strip()]
        result.update(ok=True, letters=letters,
                      message="已卸载该磁盘上的卷（盘符已临时移除，重新插拔 U 盘后恢复）", finished_at=now_iso())
        return result
    message = out or (proc.stderr or "").strip() or "卸载失败"
    if "ERROR:" in message:
        message = message.split("ERROR:", 1)[1].strip()
    return fail("dismount", message)


def _write_result(result_file: str, result: dict) -> None:
    if not result_file:
        return
    try:
        path = Path(result_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Tesla USB Root privileged helper")
    sub = parser.add_subparsers(dest="command", required=True)

    p_write = sub.add_parser("write", help="备份原始 N-2 扇区并写入负载")
    p_write.add_argument("--device", required=True)
    p_write.add_argument("--sector", required=True, type=int)
    p_write.add_argument("--expected-total-sectors", required=True, type=int)
    p_write.add_argument("--payload-file", required=True)
    p_write.add_argument("--backup-file", required=True)
    p_write.add_argument("--result-file", default="")

    p_restore = sub.add_parser("restore", help="把备份的原始扇区写回 N-2 并校验")
    p_restore.add_argument("--device", required=True)
    p_restore.add_argument("--sector", required=True, type=int)
    p_restore.add_argument("--expected-total-sectors", required=True, type=int)
    p_restore.add_argument("--restore-file", required=True)
    p_restore.add_argument("--expected-sha256", default="")
    p_restore.add_argument("--result-file", default="")

    p_inspect = sub.add_parser("inspect", help="只读检查整盘 N-2 扇区（返回十六进制内容与 SHA-256）")
    p_inspect.add_argument("--device", required=True)
    p_inspect.add_argument("--sector", required=True, type=int)
    p_inspect.add_argument("--expected-total-sectors", required=True, type=int)
    p_inspect.add_argument("--result-file", default="")

    p_dismount = sub.add_parser("dismount", help="Windows：临时移除该磁盘所有卷的盘符（卸载卷）")
    p_dismount.add_argument("--disk", required=True, type=int)
    p_dismount.add_argument("--result-file", default="")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "write":
            result = cmd_write(args)
        elif args.command == "restore":
            result = cmd_restore(args)
        elif args.command == "inspect":
            result = cmd_inspect(args)
        else:
            result = cmd_dismount(args)
    except Exception as exc:  # noqa: BLE001 - 任何异常都要落到 result 文件里
        result = {"ok": False, "op": args.command, "stage": "exception", "error": f"内部错误：{exc}"}
    _write_result(args.result_file, result)
    try:
        print(json.dumps({"ok": bool(result.get("ok"))}, ensure_ascii=False))
    except Exception:  # noqa: BLE001 - 以隐藏窗口启动时 stdout 可能不可用
        pass
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())

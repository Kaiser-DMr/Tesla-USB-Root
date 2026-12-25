#!/usr/bin/env python3
"""车机 Tailscale 入口部署包的纯 Python 实现（供 GUI / API 与测试使用）。

与 car/ 下的 shell 脚本功能一一对应：
  * stage1_command()        ↔ car/prepare-command.sh   （生成 ≤474 字节的 USB「自定义命令」）
  * build_scripts_bundle()  ↔ car/offline-bundle.sh --scripts-only
  * build_full_bundle()     ↔ car/offline-bundle.sh
只依赖标准库，Windows / macOS / Linux 通用。
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import tarfile
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_VERSION = "1.106.6"
DEFAULT_INSTALL_URL = "https://raw.githubusercontent.com/Kaiser-DMr/Tesla-USB-Root/main/car/install.sh"
KEY_URL = "https://login.tailscale.com/admin/settings/keys"
MAX_COMMAND_BYTES = 474
PKG_BASE = "https://pkgs.tailscale.com/stable"
ARCHES = ("amd64", "arm64", "arm", "386")
KINDS = ("scripts", "full")
SCRIPT_FILES = ("install.sh", "prepare-command.sh")

VERSION_RE = re.compile(r"^[0-9.]+$")
HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
KEY_RE = re.compile(r"^tskey-[A-Za-z0-9_-]+$")
URL_RE = re.compile(r"^https?://")
URL_BAD_RE = re.compile(r"[\s'\"`$\\]")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")

USER_AGENT = "tesla-usb-root-car-kit/1.0"


class KitError(Exception):
    """面向用户的可读错误。"""


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def human_size(n: int) -> str:
    n = float(n or 0)
    units = ["B", "KB", "MB", "GB", "TB"]
    idx = 0
    while n >= 1024 and idx < len(units) - 1:
        n /= 1024.0
        idx += 1
    if idx == 0:
        return f"{int(n)} B"
    return f"{n:.1f} {units[idx]}"


def _read_sha_file(path: Path) -> str:
    text = path.read_text(encoding="utf-8", errors="replace").strip()
    if not text:
        raise KitError(f"校验和文件为空：{path.name}")
    token = text.split()[0].lower()
    if not SHA_RE.match(token):
        raise KitError(f"校验和文件格式不对：{path.name}")
    return token


# --------------------------------------------------------------------------- #
# stage-1 自定义命令（对应 car/prepare-command.sh）
# --------------------------------------------------------------------------- #
def stage1_command(url, key, hostname="tesla-mcu") -> dict:
    url = str(url or "").strip()
    key = str(key or "").strip()
    hostname = str(hostname or "").strip() or "tesla-mcu"

    if not url:
        raise KitError("请填写 install.sh 地址")
    if not URL_RE.match(url):
        raise KitError("URL 必须以 https:// 或 http:// 开头")
    if URL_BAD_RE.search(url):
        raise KitError("URL 不能包含空格、引号、反斜杠、` 或 $（会被 udev / shell 解析弄坏）")
    if not url.isascii():
        raise KitError("URL 只能包含 ASCII 字符（中文域名请先用 punycode / URL 编码）")
    warnings = []
    if url.startswith("http://"):
        warnings.append("http:// 明文传输，建议使用 https://")

    if not KEY_RE.match(key):
        raise KitError("auth key 格式应类似 tskey-auth-xxxxxxxx 或 tskey-client-xxxxxxxx")
    if not key.startswith("tskey-auth-"):
        warnings.append("非 tskey-auth- 前缀的 key 请确认是当前 Tailscale 版本支持的 auth key")

    if not HOST_RE.match(hostname):
        raise KitError("hostname 只能包含字母、数字、点、下划线、连字符，且不超过 63 字符")

    command = (
        '/bin/sh -c "(curl -fsSL \'%s\' || wget -qO- \'%s\') > /tmp/.tskit.sh && '
        "TS_AUTHKEY='%s' TS_HOSTNAME='%s' nohup sh /tmp/.tskit.sh > /tmp/.tskit.log 2>&1 &\""
    ) % (url, url, key, hostname)
    size = len(command.encode("ascii"))
    if size > MAX_COMMAND_BYTES:
        raise KitError(
            "命令长度 %d 字节，超过上限 %d 字节（超出 %d 字节）。"
            "可尝试：换更短的 URL（短链 / 自己的域名）、缩短 hostname，"
            "或改用离线 / 已有 shell 方式安装" % (size, MAX_COMMAND_BYTES, size - MAX_COMMAND_BYTES)
        )
    return {
        "command": command,
        "bytes": size,
        "max_bytes": MAX_COMMAND_BYTES,
        "remaining": MAX_COMMAND_BYTES - size,
        "warnings": warnings,
    }


# --------------------------------------------------------------------------- #
# INSTALL.txt 文案（与 shell 版保持一致）
# --------------------------------------------------------------------------- #
def _scripts_install_txt(version: str) -> str:
    return f"""Tesla MCU · Tailscale 脚本包（仅脚本，不含 Tailscale 二进制）
版本标记：{version}

内容：
  install.sh           车机端安装器（默认联网下载官方静态包并校验 SHA-256）
  prepare-command.sh   在电脑上生成 ≤474 字节的 USB 自定义命令（stage-1）
  README.md            完整说明（三种安装方式 / auth key 与 ACL / 排障）

常用：
  sh install.sh --auth-key tskey-auth-xxxx --hostname tesla-mcu
  sh prepare-command.sh '<install.sh 的 HTTPS 地址>' 'tskey-auth-xxxx' tesla-mcu | pbcopy

需要带 Tailscale 二进制的完整离线包时（在联网的电脑上）：
  ./offline-bundle.sh
"""


def _full_install_txt(version: str, arch: str) -> str:
    return f"""Tesla MCU · Tailscale 离线安装包
版本：{version}    架构：{arch}（Tailscale 二进制为静态编译）

=== 方式 1：在车机上直接安装（root）===
  tar -xzf tailscale-kit-offline-{version}-{arch}.tar.gz && cd tailscale-kit
  sh install.sh --from-dir ./binaries --auth-key tskey-auth-xxxx --hostname tesla-mcu

=== 方式 2：在电脑上生成 USB「自定义命令」（stage-1）===
  sh prepare-command.sh '<install.sh 的 HTTPS 地址>' '<auth key>' tesla-mcu | pbcopy
  然后把输出粘贴到工具的「自定义命令」并写入 U 盘。
  离线电脑没有现成 URL 时，可先把 install.sh 推到 GitHub，再使用 raw 链接，例如：
  https://raw.githubusercontent.com/Kaiser-DMr/Tesla-USB-Root/main/car/install.sh

说明：
  * binaries/ 已含 tailscale 与 tailscaled，安装时不需要车机联网下载二进制；
    但加入 tailnet 时车机仍需能访问 controlplane.tailscale.com。
  * 也可以只把 install.sh 放到 HTTPS 地址作为在线安装脚本。
  * 只想要两个脚本 + 说明：./offline-bundle.sh --scripts-only
    → dist/tailscale-kit-scripts-{version}.tar.gz
  * 其它参数见 sh install.sh --help 或 README.md。
"""


# --------------------------------------------------------------------------- #
# 打包辅助
# --------------------------------------------------------------------------- #
def validate_bundle_request(kind, arch=None, version=None) -> dict:
    kind = str(kind or "scripts").strip()
    if kind not in KINDS:
        raise KitError("未知的包类型：" + kind)
    version = str(version or DEFAULT_VERSION).strip() or DEFAULT_VERSION
    if not VERSION_RE.match(version):
        raise KitError("版本号格式不对：%s（只能包含数字与点）" % version)
    arch = str(arch or "amd64").strip() or "amd64"
    if kind == "full" and arch not in ARCHES:
        raise KitError("不支持的架构：%s（可选 %s）" % (arch, " / ".join(ARCHES)))
    return {"kind": kind, "arch": arch, "version": version}


def _prepare_staging(kit_dir: Path):
    kit_dir = Path(kit_dir)
    dist = kit_dir / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=str(dist)))
    root = staging / "tailscale-kit"
    root.mkdir()
    try:
        for name in ("install.sh", "prepare-command.sh", "README.md"):
            src = kit_dir / name
            if src.is_file():
                shutil.copyfile(src, root / name)
            elif name in SCRIPT_FILES:
                raise KitError("找不到 %s（应位于 %s）" % (name, kit_dir))
        for name in SCRIPT_FILES:
            if (root / name).is_file():
                try:
                    os.chmod(root / name, 0o755)
                except OSError:
                    pass
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return staging, root


def _list_contents(staging: Path) -> list[str]:
    root = staging / "tailscale-kit"
    return sorted("tailscale-kit/" + p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


def _tar_bundle(out_path: Path, staging: Path) -> None:
    root = staging / "tailscale-kit"
    tmp = out_path.with_name(out_path.name + ".tmp")
    try:
        with tarfile.open(tmp, "w:gz", format=tarfile.USTAR_FORMAT) as tf:
            tf.add(str(root), arcname="tailscale-kit", recursive=False)
            for entry in sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix()):
                arc = entry.relative_to(staging).as_posix()
                tf.add(str(entry), arcname=arc, recursive=False)
        os.replace(tmp, out_path)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _safe_extract(tf: tarfile.TarFile, dest: Path) -> None:
    dest = dest.resolve()
    for member in tf.getmembers():
        target = (dest / member.name).resolve()
        if target != dest and dest not in target.parents:
            raise KitError("安装包内包含非法路径：" + member.name)
    try:
        tf.extractall(dest, filter="data")
    except TypeError:  # Python < 3.12
        tf.extractall(dest)


def _download(url: str, dest: Path, emit, stage: str, pct0: int, pct1: int) -> None:
    """带进度回调下载；emit(stage, percent, line|None)。"""
    part = dest.with_name(dest.name + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    last_pct = -1
    try:
        with urllib.request.urlopen(req, timeout=40) as resp, open(part, "wb") as fh:
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
                done += len(chunk)
                if total > 0:
                    pct = pct0 + int((pct1 - pct0) * done / total)
                    if pct != last_pct:
                        last_pct = pct
                        emit(stage, pct)
        os.replace(part, dest)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        try:
            part.unlink()
        except OSError:
            pass
        raise KitError("%s失败：%s" % (stage, exc))


# --------------------------------------------------------------------------- #
# 仅脚本包
# --------------------------------------------------------------------------- #
def build_scripts_bundle(kit_dir, version=DEFAULT_VERSION, progress=None) -> dict:
    def emit(stage, percent=None, line=None):
        if progress:
            progress(stage, percent, line)

    spec = validate_bundle_request("scripts", "amd64", version)
    version = spec["version"]
    emit("准备脚本", 10, "复制 install.sh / prepare-command.sh / README.md")
    staging, root = _prepare_staging(kit_dir)
    try:
        (root / "INSTALL.txt").write_text(_scripts_install_txt(version), encoding="utf-8", newline="\n")
        contents = _list_contents(staging)
        out = Path(kit_dir) / "dist" / ("tailscale-kit-scripts-%s.tar.gz" % version)
        emit("打包 tar.gz", 70, "写入 " + out.name)
        _tar_bundle(out, staging)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    size = out.stat().st_size
    emit("完成", 100, "脚本包已生成：%s（%d 字节）" % (out.name, size))
    return {
        "ok": True, "kind": "scripts", "name": out.name, "path": str(out), "dir": str(out.parent),
        "size": size, "size_human": human_size(size), "sha256": _sha256_file(out),
        "contents": contents, "version": version, "arch": None,
    }


# --------------------------------------------------------------------------- #
# 完整离线包
# --------------------------------------------------------------------------- #
def build_full_bundle(kit_dir, arch="amd64", version=DEFAULT_VERSION, progress=None) -> dict:
    def emit(stage, percent=None, line=None):
        if progress:
            progress(stage, percent, line)

    spec = validate_bundle_request("full", arch, version)
    arch, version = spec["arch"], spec["version"]
    kit_dir = Path(kit_dir)
    dist = kit_dir / "dist"
    cache = dist / ".cache"
    cache.mkdir(parents=True, exist_ok=True)
    tgz = cache / ("tailscale_%s_%s.tgz" % (version, arch))
    sha_file = cache / ("tailscale_%s_%s.sha256" % (version, arch))
    url = "%s/tailscale_%s_%s.tgz" % (PKG_BASE, version, arch)

    verified = False
    if tgz.is_file() and sha_file.is_file():
        emit("检查缓存", 5, "复用缓存：" + tgz.name)
        try:
            if _read_sha_file(sha_file) == _sha256_file(tgz):
                verified = True
                emit("校验 SHA-256", 62, "缓存校验通过：" + _sha256_file(tgz))
        except (KitError, OSError):
            verified = False

    if not verified:
        emit("下载 Tailscale " + version + " (" + arch + ")", 2, "下载：" + url)
        _download(url, tgz, emit, "下载 Tailscale %s (%s)" % (version, arch), 2, 56)
        _download(url + ".sha256", sha_file, emit, "下载校验和", 56, 62)
        emit("校验 SHA-256", 63)
        try:
            expected = _read_sha_file(sha_file)
            actual = _sha256_file(tgz)
        except (KitError, OSError) as exc:
            raise KitError("读取校验信息失败：%s" % exc)
        if expected != actual:
            for p in (tgz, sha_file):
                try:
                    p.unlink()
                except OSError:
                    pass
            raise KitError("SHA-256 校验失败（期望 %s，实际 %s），已删除缓存，请重试" % (expected, actual))
        emit("校验 SHA-256", 66, "SHA-256 校验通过：" + actual)

    emit("解压并组装", 72, "解压 Tailscale 官方静态二进制")
    staging, root = _prepare_staging(kit_dir)
    try:
        bin_dir = root / "binaries"
        bin_dir.mkdir()
        extract_dir = staging / "x"
        extract_dir.mkdir()
        try:
            with tarfile.open(tgz, "r:gz") as tf:
                _safe_extract(tf, extract_dir)
        except (tarfile.TarError, OSError, EOFError) as exc:
            raise KitError("解压 Tailscale 安装包失败：%s" % exc)
        candidates = [extract_dir] + sorted(p for p in extract_dir.iterdir() if p.is_dir())
        src = None
        for cand in candidates:
            if (cand / "tailscale").is_file() and (cand / "tailscaled").is_file():
                src = cand
                break
        if src is None:
            raise KitError("安装包里没有找到 tailscale / tailscaled")
        for name in ("tailscale", "tailscaled"):
            shutil.copyfile(src / name, bin_dir / name)
            try:
                os.chmod(bin_dir / name, 0o755)
            except OSError:
                pass
        (root / "INSTALL.txt").write_text(_full_install_txt(version, arch), encoding="utf-8", newline="\n")
        contents = _list_contents(staging)
        out = dist / ("tailscale-kit-offline-%s-%s.tar.gz" % (version, arch))
        emit("打包 tar.gz", 88, "写入 " + out.name)
        _tar_bundle(out, staging)
        emit("打包 tar.gz", 96)
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    size = out.stat().st_size
    emit("完成", 100, "离线包已生成：%s（%d 字节）" % (out.name, size))
    return {
        "ok": True, "kind": "full", "name": out.name, "path": str(out), "dir": str(out.parent),
        "size": size, "size_human": human_size(size), "sha256": _sha256_file(out),
        "contents": contents, "version": version, "arch": arch,
    }


def build_bundle(kit_dir, kind="scripts", arch=None, version=None, progress=None) -> dict:
    spec = validate_bundle_request(kind, arch, version)
    if spec["kind"] == "scripts":
        return build_scripts_bundle(kit_dir, version=spec["version"], progress=progress)
    return build_full_bundle(kit_dir, arch=spec["arch"], version=spec["version"], progress=progress)


# --------------------------------------------------------------------------- #
# 已有产物列表与状态
# --------------------------------------------------------------------------- #
def list_artifacts(kit_dir) -> list[dict]:
    dist = Path(kit_dir) / "dist"
    if not dist.is_dir():
        return []
    items = []
    for path in dist.glob("tailscale-kit-*.tar.gz"):
        try:
            st = path.stat()
        except OSError:
            continue
        items.append({
            "name": path.name, "path": str(path), "size": st.st_size,
            "size_human": human_size(st.st_size), "mtime": int(st.st_mtime),
        })
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return items


def info(kit_dir) -> dict:
    return {
        "default_install_url": DEFAULT_INSTALL_URL,
        "key_url": KEY_URL,
        "max_command_bytes": MAX_COMMAND_BYTES,
        "kit_version": DEFAULT_VERSION,
        "arches": list(ARCHES),
        "dist_dir": str(Path(kit_dir) / "dist"),
        "artifacts": list_artifacts(kit_dir),
    }

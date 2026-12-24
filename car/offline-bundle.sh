#!/bin/sh
# =============================================================================
# 在 Mac / Linux 上打包「车机 Tailscale 离线包」
#
# 用法：
#   ./offline-bundle.sh [--version 1.106.6] [--arch amd64|arm64|arm|386]
#   ./offline-bundle.sh --scripts-only [--version 1.106.6]
#
# 默认（完整离线包）：下载 Tailscale 官方静态二进制、校验 SHA-256，
#   打包为 dist/tailscale-kit-offline-<version>-<arch>.tar.gz，内容：
#     tailscale-kit/
#       ├── install.sh
#       ├── prepare-command.sh
#       ├── README.md
#       ├── INSTALL.txt
#       └── binaries/{tailscale,tailscaled}
#
# --scripts-only（仅脚本包，约 20 KB，不需要联网 / 不下载二进制）：
#   打包为 dist/tailscale-kit-scripts-<version>.tar.gz，内容：
#     tailscale-kit/
#       ├── install.sh
#       ├── prepare-command.sh
#       ├── README.md
#       └── INSTALL.txt
# =============================================================================

VERSION="1.106.6"
ARCH=""
SCRIPTS_ONLY=0
PKG_BASE="https://pkgs.tailscale.com/stable"
SCRIPT_DIR=$(CDPATH= cd -P "$(dirname "$0")" && pwd)
DIST="$SCRIPT_DIR/dist"
CACHE="$DIST/.cache"

say() { printf '[offline-bundle] %s\n' "$*"; }
die() { printf '[offline-bundle] 错误：%s\n' "$*" >&2; exit 1; }

show_help() {
	awk 'NR <= 2 { next } /^# =====/ { exit } { sub(/^# ?/, ""); print }' "$0"
}

while [ $# -gt 0 ]; do
	case "$1" in
		--version) [ $# -ge 2 ] || die "--version 缺少参数值"; VERSION="$2"; shift 2 ;;
		--version=*) VERSION="${1#*=}"; shift ;;
		--arch) [ $# -ge 2 ] || die "--arch 缺少参数值"; ARCH="$2"; shift 2 ;;
		--arch=*) ARCH="${1#*=}"; shift ;;
		--scripts-only) SCRIPTS_ONLY=1; shift ;;
		-h|--help) show_help; exit 0 ;;
		*) die "未知参数：$1（用 --help 查看用法）" ;;
	esac
done

if [ -z "$ARCH" ]; then ARCH="amd64"; fi
case "$ARCH" in
	amd64|arm64|arm|386) ;;
	*) die "不支持的架构：${ARCH}（可选 amd64 / arm64 / arm / 386）" ;;
esac
case "$VERSION" in
	""|*[!0-9.]*) die "版本号格式不对：$VERSION" ;;
esac

for _need in install.sh prepare-command.sh; do
	[ -f "$SCRIPT_DIR/$_need" ] || die "找不到 ${_need}（应与 offline-bundle.sh 同目录）"
done

mkdir -p "$DIST" || die "无法创建输出目录：$DIST"

sha256_of() {
	if command -v sha256sum >/dev/null 2>&1; then
		sha256sum "$1" | awk '{print $1}'
	elif command -v shasum >/dev/null 2>&1; then
		shasum -a 256 "$1" | awk '{print $1}'
	elif command -v openssl >/dev/null 2>&1; then
		openssl dgst -sha256 "$1" | awk '{print $NF}'
	elif command -v sha256 >/dev/null 2>&1; then
		sha256 -q "$1" | awk '{print $1}'
	else
		return 127
	fi
}

make_tar() {
	# $1 = 输出 tar.gz；$2 = 包含 tailscale-kit/ 的暂存目录
	_out="$1"; _stage="$2"
	rm -f "$_out" 2>/dev/null
	if ! COPYFILE_DISABLE=1 tar --format ustar -czf "$_out" -C "$_stage" tailscale-kit 2>/dev/null; then
		COPYFILE_DISABLE=1 tar -czf "$_out" -C "$_stage" tailscale-kit || die "打包失败：$_out"
	fi
}

copy_scripts() {
	# 把三个脚本 / 文档拷进 $1/tailscale-kit（安装包的一等公民）
	_dst="$1/tailscale-kit"
	mkdir -p "$_dst" || die "无法创建暂存目录"
	cp "$SCRIPT_DIR/install.sh" "$_dst/install.sh" || die "复制 install.sh 失败"
	cp "$SCRIPT_DIR/prepare-command.sh" "$_dst/prepare-command.sh" || die "复制 prepare-command.sh 失败"
	chmod 0755 "$_dst/install.sh" "$_dst/prepare-command.sh" 2>/dev/null
	if [ -f "$SCRIPT_DIR/README.md" ]; then
		cp "$SCRIPT_DIR/README.md" "$_dst/README.md" || die "复制 README.md 失败"
	fi
}

print_result() {
	# $1 = 产物路径；$2 = 传给 say 的标题
	_out="$1"
	_sz=$(wc -c < "$_out" | tr -d ' ')
	_sha=$(sha256_of "$_out") || die "无法计算 SHA-256"
	say "${2}：$_out"
	say "大小  ：${_sz} 字节"
	say "SHA256：$_sha"
}

# ---------------------------------------------------------------------------
# 仅脚本包（不联网、不下载二进制）
# ---------------------------------------------------------------------------
if [ "$SCRIPTS_ONLY" = "1" ]; then
	TMP="$DIST/.staging.$$"
	rm -rf "$TMP" 2>/dev/null
	mkdir -p "$TMP" || die "无法创建临时目录"
	copy_scripts "$TMP"
	cat > "$TMP/tailscale-kit/INSTALL.txt" <<EOF
Tesla MCU · Tailscale 脚本包（仅脚本，不含 Tailscale 二进制）
版本标记：$VERSION

内容：
  install.sh           车机端安装器（默认联网下载官方静态包并校验 SHA-256）
  prepare-command.sh   在电脑上生成 ≤474 字节的 USB 自定义命令（stage-1）
  README.md            完整说明（三种安装方式 / auth key 与 ACL / 排障）

常用：
  sh install.sh --auth-key tskey-auth-xxxx --hostname tesla-mcu
  sh prepare-command.sh '<install.sh 的 HTTPS 地址>' 'tskey-auth-xxxx' tesla-mcu | pbcopy

需要带 Tailscale 二进制的完整离线包时（在联网的电脑上）：
  ./offline-bundle.sh
EOF

	OUT="$DIST/tailscale-kit-scripts-${VERSION}.tar.gz"
	make_tar "$OUT" "$TMP"
	rm -rf "$TMP" 2>/dev/null
	print_result "$OUT" "已生成脚本包"
	echo
	echo "解压后目录：tailscale-kit/{install.sh, prepare-command.sh, README.md, INSTALL.txt}"
	exit 0
fi

# ---------------------------------------------------------------------------
# 完整离线包：脚本 + 官方静态二进制
# ---------------------------------------------------------------------------
command -v curl >/dev/null 2>&1 || command -v wget >/dev/null 2>&1 || die "需要 curl 或 wget 才能下载 Tailscale 二进制（只打脚本请用 --scripts-only）"

download() {
	_url="$1"; _out="$2"
	if command -v curl >/dev/null 2>&1; then
		curl -fsSL --connect-timeout 20 --retry 2 -o "$_out.part" "$_url" || { rm -f "$_out.part" 2>/dev/null; return 1; }
		mv -f "$_out.part" "$_out"
	elif command -v wget >/dev/null 2>&1; then
		wget -q -O "$_out.part" "$_url" || { rm -f "$_out.part" 2>/dev/null; return 1; }
		mv -f "$_out.part" "$_out"
	else
		return 127
	fi
}

mkdir -p "$CACHE" "$DIST" || die "无法创建输出目录：$DIST"

TGZ="$CACHE/tailscale_${VERSION}_${ARCH}.tgz"
SHA="$CACHE/tailscale_${VERSION}_${ARCH}.sha256"
URL="$PKG_BASE/tailscale_${VERSION}_${ARCH}.tgz"

if [ -f "$TGZ" ] && [ -f "$SHA" ]; then
	say "复用缓存：$TGZ"
else
	say "下载：$URL"
	download "$URL" "$TGZ" || die "下载失败：$URL"
	download "$URL.sha256" "$SHA" || die "下载校验和失败：$URL.sha256"
fi

EXPECTED=$(tr -d '\r\n' < "$SHA" | awk '{print $1}' | tr 'A-F' 'a-f')
ACTUAL=$(sha256_of "$TGZ" 2>/dev/null) || die "找不到 sha256 校验工具（sha256sum / shasum / openssl）"
if [ "$EXPECTED" != "$ACTUAL" ]; then
	rm -f "$TGZ" "$SHA" 2>/dev/null
	die "SHA-256 校验失败（期望 ${EXPECTED}，实际 ${ACTUAL}），已删除缓存，请重试"
fi
say "SHA-256 校验通过：$ACTUAL"

TMP="$DIST/.staging.$$"
rm -rf "$TMP" 2>/dev/null
mkdir -p "$TMP/tailscale-kit/binaries" "$TMP/x" || die "无法创建临时目录"
copy_scripts "$TMP"
tar -xzf "$TGZ" -C "$TMP/x" 2>/dev/null || { gzip -dc "$TGZ" | tar -xf - -C "$TMP/x"; } || die "解压失败"
SRC=""
for d in "$TMP/x"/*/ "$TMP/x"; do
	if [ -f "$d/tailscaled" ] && [ -f "$d/tailscale" ]; then SRC="$d"; break; fi
done
[ -n "$SRC" ] || die "安装包里没有找到 tailscale / tailscaled"
cp "$SRC/tailscale" "$SRC/tailscaled" "$TMP/tailscale-kit/binaries/" || die "复制二进制失败"
chmod 0755 "$TMP/tailscale-kit/binaries/tailscale" "$TMP/tailscale-kit/binaries/tailscaled" 2>/dev/null

cat > "$TMP/tailscale-kit/INSTALL.txt" <<EOF
Tesla MCU · Tailscale 离线安装包
版本：$VERSION    架构：${ARCH}（Tailscale 二进制为静态编译）

=== 方式 1：在车机上直接安装（root）===
  tar -xzf tailscale-kit-offline-${VERSION}-${ARCH}.tar.gz && cd tailscale-kit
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
    → dist/tailscale-kit-scripts-${VERSION}.tar.gz
  * 其它参数见 sh install.sh --help 或 README.md。
EOF

OUT="$DIST/tailscale-kit-offline-${VERSION}-${ARCH}.tar.gz"
make_tar "$OUT" "$TMP"
rm -rf "$TMP" 2>/dev/null

print_result "$OUT" "已生成离线包"
echo
echo "包内文件：tailscale-kit/{install.sh, prepare-command.sh, README.md, INSTALL.txt, binaries/}"
echo
echo "拷到 U 盘 / 车机后："
echo "  tar -xzf $(basename "$OUT") && cd tailscale-kit"
echo "  sh install.sh --from-dir ./binaries --auth-key tskey-auth-xxxx --hostname tesla-mcu"

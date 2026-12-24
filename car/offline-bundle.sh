#!/bin/sh
# =============================================================================
# 在 Mac / Linux 上准备「车机离线安装包」：下载 Tailscale 官方静态二进制、
# 校验 SHA-256，并打包为 dist/tailscale-kit-offline-<version>-<arch>.tar.gz
#
# 用法：
#   ./offline-bundle.sh [--version 1.106.6] [--arch amd64|arm64|arm|386]
#   （不带参数时：版本用脚本默认值，架构默认 amd64 —— Tesla 车机为 x86_64）
#
# 打包内容：
#   tailscale-kit/
#     ├── install.sh
#     ├── INSTALL.txt
#     └── binaries/{tailscale,tailscaled}
# =============================================================================

VERSION="1.106.6"
ARCH=""
PKG_BASE="https://pkgs.tailscale.com/stable"
SCRIPT_DIR=$(CDPATH= cd -P "$(dirname "$0")" && pwd)
DIST="$SCRIPT_DIR/dist"
CACHE="$DIST/.cache"

say() { printf '[offline-bundle] %s\n' "$*"; }
die() { printf '[offline-bundle] 错误：%s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
	case "$1" in
		--version) [ $# -ge 2 ] || die "--version 缺少参数值"; VERSION="$2"; shift 2 ;;
		--version=*) VERSION="${1#*=}"; shift ;;
		--arch) [ $# -ge 2 ] || die "--arch 缺少参数值"; ARCH="$2"; shift 2 ;;
		--arch=*) ARCH="${1#*=}"; shift ;;
		-h|--help)
			sed -n '2,18p' "$0" | sed 's/^# \{0,1\}//'
			exit 0 ;;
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

command -v curl >/dev/null 2>&1 || command -v wget >/dev/null 2>&1 || die "需要 curl 或 wget"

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
tar -xzf "$TGZ" -C "$TMP/x" 2>/dev/null || { gzip -dc "$TGZ" | tar -xf - -C "$TMP/x"; } || die "解压失败"
SRC=""
for d in "$TMP/x"/*/ "$TMP/x"; do
	if [ -f "$d/tailscaled" ] && [ -f "$d/tailscale" ]; then SRC="$d"; break; fi
done
[ -n "$SRC" ] || die "安装包里没有找到 tailscale / tailscaled"
cp "$SRC/tailscale" "$SRC/tailscaled" "$TMP/tailscale-kit/binaries/" || die "复制二进制失败"
chmod 0755 "$TMP/tailscale-kit/binaries/tailscale" "$TMP/tailscale-kit/binaries/tailscaled" 2>/dev/null
cp "$SCRIPT_DIR/install.sh" "$TMP/tailscale-kit/install.sh" || die "找不到 install.sh（应与 offline-bundle.sh 同目录）"
chmod 0755 "$TMP/tailscale-kit/install.sh" 2>/dev/null
cat > "$TMP/tailscale-kit/INSTALL.txt" <<EOF
Tesla MCU · Tailscale 离线安装包
版本：$VERSION    架构：${ARCH}（Tailscale 二进制为静态编译）

在车机上（root）执行：
  cd <本目录解压后的路径>/tailscale-kit
  sh install.sh --from-dir ./binaries --auth-key tskey-auth-xxxx --hostname tesla-mcu

说明：
  * 目录里的 binaries/ 已含 tailscale 与 tailscaled，安装过程不需要车机联网下载二进制；
    但加入 tailnet 时车机仍需能访问 controlplane.tailscale.com。
  * 只拷贝其中 install.sh 到 HTTPS 地址也可作为 stage-1 的在线安装脚本。
  * 其它参数见 sh install.sh --help 或 car/README.md。
EOF

OUT="$DIST/tailscale-kit-offline-${VERSION}-${ARCH}.tar.gz"
rm -f "$OUT" 2>/dev/null
if ! COPYFILE_DISABLE=1 tar --format ustar -czf "$OUT" -C "$TMP" tailscale-kit 2>/dev/null; then
	COPYFILE_DISABLE=1 tar -czf "$OUT" -C "$TMP" tailscale-kit || die "打包失败"
fi
rm -rf "$TMP" 2>/dev/null

OUT_SHA=$(sha256_of "$OUT")
say "已生成：$OUT"
say "大小  ：$(wc -c < "$OUT" | tr -d ' ') 字节"
say "SHA256：$OUT_SHA"
echo
echo "拷到 U 盘 / 车机后："
echo "  tar -xzf $(basename "$OUT") && cd tailscale-kit"
echo "  sh install.sh --from-dir ./binaries --auth-key tskey-auth-xxxx --hostname tesla-mcu"

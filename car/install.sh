#!/bin/sh
# =============================================================================
# Tesla MCU · Tailscale 入口安装器（在车机上以 root 运行）
#
# 特点：
#   * 自包含：运行所需的 ts / start / stop / status / enable-autostart 脚本会在安装时
#     生成到 $INSTALL_DIR/bin/，所以本文件可以单独放到任意 URL 供 stage-1 拉取执行。
#   * 默认 userspace-networking 模式：不依赖 /dev/net/tun 与内核模块，适合车机。
#   * 远程入口：默认 --ssh（Tailscale SSH，无需在车机上另装 sshd）。
#
# 用法：
#   sh install.sh --auth-key tskey-auth-xxxx --hostname tesla-mcu
#   sh install.sh --from-dir ./binaries --auth-key tskey-auth-xxxx
#   sh install.sh --uninstall
#   sh install.sh --help
# =============================================================================

TS_VERSION_DEFAULT="1.106.6"
PKG_BASE="https://pkgs.tailscale.com/stable"
MARK="# tailscale-kit"
CANDIDATE_DIRS="/var/lib/tailscale-kit /var/opt/tailscale-kit /data/tailscale-kit /opt/tailscale-kit /home/tailscale-kit /var/tailscale-kit /root/.tailscale-kit"

VERSION="$TS_VERSION_DEFAULT"
AUTH_KEY="${TS_AUTHKEY:-}"
HOST_NAME="${TS_HOSTNAME:-tesla-mcu}"
MODE="${TS_MODE:-userspace}"
SSH_ENABLE="${TS_SSH:-1}"
ACCEPT_DNS="${TS_ACCEPT_DNS:-0}"
TAGS="${TS_TAGS:-}"
PROXY_PORT="${TS_PROXY_PORT:-1055}"
LISTEN_PORT="${TS_PORT:-41641}"
INSTALL_DIR="${TS_DIR:-}"
FROM_DIR="${TS_FROM_DIR:-}"
FORCE=0
SKIP_UP=0
ACTION="install"

say()  { printf '[ts-kit] %s\n' "$*"; }
warn() { printf '[ts-kit] 警告：%s\n' "$*" >&2; }
die()  { printf '[ts-kit] 错误：%s\n' "$*" >&2; exit 1; }

usage() {
	cat <<'EOF'
Tesla MCU · Tailscale 入口安装器（车机上以 root 运行）

用法:
  sh install.sh [参数]

常用参数:
  --auth-key KEY        Tailscale auth key（也可用环境变量 TS_AUTHKEY）
  --hostname NAME       tailnet 里的主机名，默认 tesla-mcu
  --from-dir DIR        离线安装：从 DIR 读取 tailscale / tailscaled（不联网下载）
  --version VER         指定 Tailscale 版本（默认 1.106.6）
  --mode MODE           userspace（默认，免 TUN）或 kernel（有 /dev/net/tun 时可选）
  --ssh / --no-ssh      启用 / 关闭 Tailscale SSH（默认启用）
  --accept-dns          允许 Tailscale 接管 DNS（默认关闭）
  --tags tag:car        带 tag 的 auth key 对应的节点标签（可选）
  --dir DIR             指定安装目录（也可用 TS_DIR）；默认自动挑选可写持久目录
  --force               强制重新安装二进制
  --skip-up             只安装并启动 tailscaled，不执行 tailscale up（离线准备/排障）
  --uninstall           卸载（停止进程、清理自启项、删除安装目录）
  --help                显示本帮助

环境变量: TS_AUTHKEY TS_HOSTNAME TS_MODE TS_SSH TS_ACCEPT_DNS TS_TAGS
          TS_DIR TS_FROM_DIR TS_VERSION TS_PROXY_PORT TS_PORT
          TS_ALLOW_ANY_FS=1  允许安装到 overlay 等非典型文件系统（容器里测试用）
EOF
}

# ---------------------------------------------------------------------------
# 参数解析
# ---------------------------------------------------------------------------
while [ $# -gt 0 ]; do
	case "$1" in
		--auth-key)
			[ $# -ge 2 ] || die "--auth-key 缺少参数值"
			AUTH_KEY="$2"; shift 2 ;;
		--auth-key=*) AUTH_KEY="${1#*=}"; shift ;;
		--hostname)
			[ $# -ge 2 ] || die "--hostname 缺少参数值"
			HOST_NAME="$2"; shift 2 ;;
		--hostname=*) HOST_NAME="${1#*=}"; shift ;;
		--from-dir)
			[ $# -ge 2 ] || die "--from-dir 缺少参数值"
			FROM_DIR="$2"; shift 2 ;;
		--from-dir=*) FROM_DIR="${1#*=}"; shift ;;
		--version)
			[ $# -ge 2 ] || die "--version 缺少参数值"
			VERSION="$2"; shift 2 ;;
		--version=*) VERSION="${1#*=}"; shift ;;
		--mode)
			[ $# -ge 2 ] || die "--mode 缺少参数值"
			MODE="$2"; shift 2 ;;
		--mode=*) MODE="${1#*=}"; shift ;;
		--ssh) SSH_ENABLE=1; shift ;;
		--no-ssh) SSH_ENABLE=0; shift ;;
		--accept-dns) ACCEPT_DNS=1; shift ;;
		--tags)
			[ $# -ge 2 ] || die "--tags 缺少参数值"
			TAGS="$2"; shift 2 ;;
		--tags=*) TAGS="${1#*=}"; shift ;;
		--dir)
			[ $# -ge 2 ] || die "--dir 缺少参数值"
			INSTALL_DIR="$2"; shift 2 ;;
		--dir=*) INSTALL_DIR="${1#*=}"; shift ;;
		--force) FORCE=1; shift ;;
		--skip-up) SKIP_UP=1; shift ;;
		--uninstall) ACTION="uninstall"; shift ;;
		-h|--help) usage; exit 0 ;;
		*) die "未知参数：$1（用 --help 查看用法）" ;;
	esac
done

[ "$(id -u)" = "0" ] || die "请以 root 身份运行（车机 root 后 UID 应为 0）"

case "$HOST_NAME" in
	""|*[!A-Za-z0-9._-]*) die "hostname 只能包含字母、数字、点、下划线、连字符：$HOST_NAME" ;;
esac
[ "${#HOST_NAME}" -le 63 ] || die "hostname 过长（最多 63 字符）"
case "$MODE" in userspace|kernel) ;; *) die "--mode 只能是 userspace 或 kernel" ;; esac
case "$SSH_ENABLE" in 0|1) ;; *) die "TS_SSH 只能是 0 或 1" ;; esac
case "$ACCEPT_DNS" in 0|1) ;; *) die "TS_ACCEPT_DNS 只能是 0 或 1" ;; esac
case "$PROXY_PORT" in ""|*[!0-9]*) die "TS_PROXY_PORT 必须是数字" ;; esac
case "$LISTEN_PORT" in ""|*[!0-9]*) die "TS_PORT 必须是数字" ;; esac
case "$TAGS" in *[!A-Za-z0-9_,:.-]*) die "TS_TAGS 只能包含 tag:xxx 形式的字符" ;; esac
case "$VERSION" in *[!0-9.]*) die "--version 格式不对：$VERSION" ;; esac

# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------
sha256_of() {
	if command -v sha256sum >/dev/null 2>&1; then
		sha256sum "$1" | awk '{print $1}'
	elif command -v sha256 >/dev/null 2>&1; then
		sha256 -q "$1" 2>/dev/null | awk '{print $1}'
	elif command -v shasum >/dev/null 2>&1; then
		shasum -a 256 "$1" | awk '{print $1}'
	elif command -v openssl >/dev/null 2>&1; then
		openssl dgst -sha256 "$1" | awk '{print $NF}'
	else
		return 127
	fi
}

# 下载到指定文件；成功返回 0
http_get() {
	_url="$1"; _out="$2"
	if command -v curl >/dev/null 2>&1; then
		curl -fsSL --connect-timeout 20 --max-time 300 -o "$_out" "$_url"
	elif command -v wget >/dev/null 2>&1; then
		wget -q -T 30 -O "$_out" "$_url"
	else
		return 127
	fi
}

# 读取目录所在的挂载文件系统类型（最长前缀匹配 /proc/mounts）
fs_type_of() {
	awk -v p="$1" '
		{
			mp = $2
			if (mp == "/" || p == mp || index(p, mp "/") == 1) {
				if (length(mp) >= length(best)) { best = mp; bt = $3 }
			}
		}
		END { print bt }
	' /proc/mounts 2>/dev/null
}

# 可写且不是内存文件系统（默认也拒绝 overlay；容器测试可用 TS_ALLOW_ANY_FS=1 放行）
is_usable_dir() {
	_d="$1"
	mkdir -p "$_d" 2>/dev/null || return 1
	( : > "$_d/.tskit_write_test" ) 2>/dev/null || return 1
	rm -f "$_d/.tskit_write_test" 2>/dev/null
	if [ "${TS_ALLOW_ANY_FS:-0}" = "1" ]; then
		return 0
	fi
	_fs=$(fs_type_of "$_d")
	case "$_fs" in
		""|tmpfs|ramfs|devtmpfs|proc|sysfs|overlay|autofs|squashfs)
			return 1 ;;
	esac
	return 0
}

pick_install_dir() {
	if [ -n "$INSTALL_DIR" ]; then
		if is_usable_dir "$INSTALL_DIR"; then
			return 0
		fi
		die "指定的目录不可用（不可写，或位于 tmpfs / overlay 等非持久文件系统）：$INSTALL_DIR
      如确认要强制使用，请加：TS_ALLOW_ANY_FS=1"
	fi
	for _c in $CANDIDATE_DIRS; do
		if is_usable_dir "$_c"; then
			INSTALL_DIR="$_c"
			return 0
		fi
	done
	die "找不到可写的持久目录（尝试过：${CANDIDATE_DIRS}）。
      车机根文件系统可能是只读的，请查看 mount 输出后手动指定一个可写持久目录：
        TS_DIR=/你的/可写目录 sh install.sh ..."
}

find_existing_dir() {
	if [ -n "$INSTALL_DIR" ] && [ -d "$INSTALL_DIR/bin" ]; then
		return 0
	fi
	INSTALL_DIR=""
	for _c in $CANDIDATE_DIRS; do
		if [ -d "$_c/bin" ] && [ -f "$_c/config.env" ]; then
			INSTALL_DIR="$_c"
			return 0
		fi
	done
	return 1
}

# ---------------------------------------------------------------------------
# 安装二进制
# ---------------------------------------------------------------------------
detect_arch() {
	_m=$(uname -m)
	case "$_m" in
		x86_64|amd64) ARCH="amd64" ;;
		aarch64|arm64) ARCH="arm64" ;;
		armv7l|armv7) ARCH="arm" ;;
		i386|i686) ARCH="386" ;;
		*) die "暂不支持的 CPU 架构：$_m" ;;
	esac
}

install_binaries() {
	mkdir -p "$INSTALL_DIR/bin" "$INSTALL_DIR/tmp" "$INSTALL_DIR/state" "$INSTALL_DIR/run" "$INSTALL_DIR/log" 2>/dev/null \
		|| die "无法创建安装目录结构：$INSTALL_DIR"

	if [ "$FORCE" != "1" ] && [ -x "$INSTALL_DIR/bin/tailscale" ] && [ -x "$INSTALL_DIR/bin/tailscaled" ]; then
		_existing=$("$INSTALL_DIR/bin/tailscale" version 2>/dev/null | head -n 1 | tr -d '\r')
		if [ "$_existing" = "$VERSION" ]; then
			say "已存在同版本二进制（${_existing}），跳过安装"
			return 0
		fi
	fi

	if [ -n "$FROM_DIR" ]; then
		[ -d "$FROM_DIR" ] || die "--from-dir 目录不存在：$FROM_DIR"
		for _b in tailscale tailscaled; do
			[ -f "$FROM_DIR/$_b" ] || die "--from-dir 中缺少文件：$_b"
			cp "$FROM_DIR/$_b" "$INSTALL_DIR/bin/$_b.new" || die "复制 $_b 失败"
			chmod 0755 "$INSTALL_DIR/bin/$_b.new" || die "chmod $_b 失败"
			mv -f "$INSTALL_DIR/bin/$_b.new" "$INSTALL_DIR/bin/$_b" || die "安装 $_b 失败"
		done
		say "已从离线目录安装二进制：$FROM_DIR"
		return 0
	fi

	# 联网下载官方静态包并校验 SHA-256
	_url="$PKG_BASE/tailscale_${VERSION}_${ARCH}.tgz"
	_tgz="$INSTALL_DIR/tmp/tailscale_${VERSION}_${ARCH}.tgz"
	_sha="$INSTALL_DIR/tmp/tailscale_${VERSION}_${ARCH}.sha256"
	rm -f "$_tgz" "$_sha" 2>/dev/null
	say "下载 Tailscale $VERSION ($ARCH)：$_url"
	http_get "$_url" "$_tgz"
	_rc=$?
	if [ "$_rc" != "0" ]; then
		[ "$_rc" = "127" ] && die "车机上没有 curl 或 wget，无法联网安装。请改用离线方式（--from-dir），见 README"
		die "下载失败（车机可能无外网或无法访问 pkgs.tailscale.com）。可改用离线方式：在电脑上运行 offline-bundle.sh 后使用 --from-dir"
	fi
	http_get "$_url.sha256" "$_sha" || die "下载校验和失败：$_url.sha256"
	_expected=$(tr -d '\r\n' < "$_sha" | awk '{print $1}' | tr 'A-F' 'a-f')
	_actual=$(sha256_of "$_tgz" 2>/dev/null) || die "找不到 sha256sum / shasum / openssl，无法校验下载文件"
	case "$_actual" in
		"$_expected") ;;
		*) die "SHA-256 校验失败！期望 ${_expected}，实际 ${_actual}（已中止，未安装任何文件）" ;;
	esac
	say "SHA-256 校验通过：$_actual"

	_xdir="$INSTALL_DIR/tmp/extract"
	rm -rf "$_xdir" 2>/dev/null
	mkdir -p "$_xdir"
	if ! tar -xzf "$_tgz" -C "$_xdir" 2>/dev/null; then
		rm -rf "$_xdir" 2>/dev/null; mkdir -p "$_xdir"
		gzip -dc "$_tgz" | tar -xf - -C "$_xdir" || die "解压安装包失败"
	fi
	_src=""
	for _cand in "$_xdir"/*/ "$_xdir"; do
		if [ -f "$_cand/tailscaled" ] && [ -f "$_cand/tailscale" ]; then
			_src="$_cand"; break
		fi
	done
	[ -n "$_src" ] || die "安装包里没有找到 tailscale / tailscaled"
	for _b in tailscale tailscaled; do
		cp "$_src/$_b" "$INSTALL_DIR/bin/$_b.new" || die "复制 $_b 失败"
		chmod 0755 "$INSTALL_DIR/bin/$_b.new" || die "chmod $_b 失败"
		mv -f "$INSTALL_DIR/bin/$_b.new" "$INSTALL_DIR/bin/$_b" || die "安装 $_b 失败"
	done
	rm -rf "$_xdir" "$_tgz" "$_sha" "$INSTALL_DIR/tmp/"*.new 2>/dev/null
	say "二进制已安装到 $INSTALL_DIR/bin"
}

# ---------------------------------------------------------------------------
# 配置文件与运行时脚本
# ---------------------------------------------------------------------------
write_config() {
	cat > "$INSTALL_DIR/config.env" <<EOF
# tailscale-kit 运行配置（重新运行 install.sh 时会被覆盖）
TS_MODE=$MODE
TS_HOSTNAME=$HOST_NAME
TS_SSH=$SSH_ENABLE
TS_ACCEPT_DNS=$ACCEPT_DNS
TS_TAGS=$TAGS
TS_PROXY_PORT=$PROXY_PORT
TS_PORT=$LISTEN_PORT
TS_VERSION=$VERSION
EOF
	chmod 0600 "$INSTALL_DIR/config.env" 2>/dev/null
}

write_runtime_scripts() {
	_bin="$INSTALL_DIR/bin"

	# ts：带 --socket 的 tailscale 包装器
	cat > "$_bin/ts" <<'TSEOF'
#!/bin/sh
DIR=$(CDPATH= cd -P "$(dirname "$0")/.." && pwd)
exec "$DIR/bin/tailscale" --socket="$DIR/run/tailscaled.sock" "$@"
TSEOF

	# start-tailscaled.sh：启动守护进程（后台或 --foreground 给 systemd 用）
	cat > "$_bin/start-tailscaled.sh" <<'TSEOF'
#!/bin/sh
DIR=$(CDPATH= cd -P "$(dirname "$0")/.." && pwd)
[ -f "$DIR/config.env" ] && . "$DIR/config.env"
BIN="$DIR/bin/tailscaled"
SOCK="$DIR/run/tailscaled.sock"
PIDF="$DIR/run/tailscaled.pid"
STATE="$DIR/state/tailscaled.state"
LOG="$DIR/log/tailscaled.log"
mkdir -p "$DIR/run" "$DIR/state" "$DIR/log" 2>/dev/null

FOREGROUND=0
[ "${1:-}" = "--foreground" ] && FOREGROUND=1

if [ "$FOREGROUND" != "1" ]; then
	if [ -f "$PIDF" ] && kill -0 "$(cat "$PIDF" 2>/dev/null)" 2>/dev/null && [ -S "$SOCK" ]; then
		echo "tailscaled 已在运行（pid $(cat "$PIDF")）"
		exit 0
	fi
	rm -f "$SOCK" "$PIDF" 2>/dev/null
fi

set -- --state="$STATE" --socket="$SOCK" --port="${TS_PORT:-41641}"
if [ "${TS_MODE:-userspace}" = "userspace" ]; then
	set -- "$@" --tun=userspace-networking
	if [ -n "${TS_PROXY_PORT:-}" ] && [ "${TS_PROXY_PORT:-0}" != "0" ]; then
		set -- "$@" --socks5-server="127.0.0.1:${TS_PROXY_PORT}" --outbound-http-proxy-listen="127.0.0.1:${TS_PROXY_PORT}"
	fi
fi

if [ "$FOREGROUND" = "1" ]; then
	exec "$BIN" "$@"
fi

if command -v nohup >/dev/null 2>&1; then
	nohup "$BIN" "$@" >>"$LOG" 2>&1 </dev/null &
else
	"$BIN" "$@" >>"$LOG" 2>&1 </dev/null &
fi
PID=$!
echo "$PID" > "$PIDF"

i=0
while [ "$i" -lt 60 ]; do
	if [ -S "$SOCK" ] && kill -0 "$PID" 2>/dev/null; then
		echo "tailscaled 已启动（pid ${PID}）"
		exit 0
	fi
	kill -0 "$PID" 2>/dev/null || break
	i=$((i + 1))
	sleep 0.25 2>/dev/null || sleep 1
done
echo "tailscaled 启动失败，日志末尾：" >&2
tail -n 15 "$LOG" >&2 2>/dev/null
exit 1
TSEOF

	# stop-tailscaled.sh
	cat > "$_bin/stop-tailscaled.sh" <<'TSEOF'
#!/bin/sh
DIR=$(CDPATH= cd -P "$(dirname "$0")/.." && pwd)
PIDF="$DIR/run/tailscaled.pid"
SOCK="$DIR/run/tailscaled.sock"
if [ -f "$PIDF" ]; then
	kill "$(cat "$PIDF" 2>/dev/null)" 2>/dev/null || true
	sleep 1 2>/dev/null || true
	kill -9 "$(cat "$PIDF" 2>/dev/null)" 2>/dev/null || true
	rm -f "$PIDF" 2>/dev/null
fi
if command -v pkill >/dev/null 2>&1; then
	pkill -f "$DIR/bin/tailscaled" 2>/dev/null || true
fi
rm -f "$SOCK" 2>/dev/null
echo "tailscaled 已停止"
TSEOF

	# status.sh：诊断输出
	cat > "$_bin/status.sh" <<'TSEOF'
#!/bin/sh
DIR=$(CDPATH= cd -P "$(dirname "$0")/.." && pwd)
[ -f "$DIR/config.env" ] && . "$DIR/config.env"
TS="$DIR/bin/ts"
echo "== tailscale-kit 状态 =="
echo "安装目录 : $DIR"
echo "文件系统 : $(awk -v p="$DIR" '{ mp=$2; if (mp=="/" || p==mp || index(p, mp "/")==1) { if (length(mp)>=length(best)) { best=mp; bt=$3 } } } END { print bt }' /proc/mounts 2>/dev/null)"
echo "模式     : ${TS_MODE:-userspace}  主机名: ${TS_HOSTNAME:-tesla-mcu}"
echo "版本     : $("$DIR/bin/tailscale" version 2>/dev/null | head -n 1)"
echo "自启     : $(cat "$DIR/autostart.method" 2>/dev/null || echo 未启用)"
if [ -f "$DIR/run/tailscaled.pid" ] && kill -0 "$(cat "$DIR/run/tailscaled.pid" 2>/dev/null)" 2>/dev/null; then
	echo "进程     : 运行中（pid $(cat "$DIR/run/tailscaled.pid")）"
else
	echo "进程     : 未运行"
fi
[ -S "$DIR/run/tailscaled.sock" ] && echo "socket   : OK" || echo "socket   : 缺失"
echo
echo "-- status --"
"$TS" status 2>&1 | head -n 12
echo
echo "-- IP --"
"$TS" ip -4 2>&1 | head -n 4
echo
echo "-- serve --"
"$TS" serve status 2>&1 | head -n 12
echo
echo "-- 最近日志 --"
tail -n 8 "$DIR/log/tailscaled.log" 2>/dev/null || echo "(暂无)"
TSEOF

	# enable-autostart.sh：尝试 systemd → /etc/rc.local → cron @reboot；都不可用则说明原因
	cat > "$_bin/enable-autostart.sh" <<'TSEOF'
#!/bin/sh
# 让 tailscaled 开机自启；成功返回 0，找不到机制返回 2（不影响当前会话使用）
DIR=$(CDPATH= cd -P "$(dirname "$0")/.." && pwd)
START="$DIR/bin/start-tailscaled.sh"
MARK="# tailscale-kit"
METHOD=""

# 1) systemd
if [ -z "$METHOD" ] && [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; then
	if ( : > /etc/.tskit_write_test ) 2>/dev/null; then
		rm -f /etc/.tskit_write_test 2>/dev/null
		mkdir -p /etc/systemd/system 2>/dev/null
		cat > /etc/systemd/system/tailscale-kit.service <<UNITEOF
[Unit]
Description=Tailscale for Tesla MCU (tailscale-kit)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=$START --foreground
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNITEOF
		if systemctl daemon-reload 2>/dev/null && systemctl enable tailscale-kit.service >/dev/null 2>&1; then
			METHOD="systemd (tailscale-kit.service)"
		else
			rm -f /etc/systemd/system/tailscale-kit.service 2>/dev/null
		fi
	fi
fi

# 2) /etc/rc.local
if [ -z "$METHOD" ] && [ -f /etc/rc.local ]; then
	if grep -q "$MARK" /etc/rc.local 2>/dev/null; then
		METHOD="rc.local"
	elif ( : >> /etc/rc.local ) 2>/dev/null; then
		LINE="sh $START >/dev/null 2>&1 & $MARK"
		TMP="/etc/rc.local.tskit.$$"
		if awk -v line="$LINE" '
			BEGIN { done = 0 }
			{ if (!done && $0 ~ /^[ \t]*exit 0[ \t]*$/) { print line; done = 1 } print }
			END { if (!done) print line }
		' /etc/rc.local > "$TMP" 2>/dev/null && cat "$TMP" > /etc/rc.local 2>/dev/null; then
			rm -f "$TMP" 2>/dev/null
			chmod 0755 /etc/rc.local 2>/dev/null
			METHOD="rc.local"
		else
			rm -f "$TMP" 2>/dev/null
		fi
	fi
fi

# 3) cron @reboot
if [ -z "$METHOD" ] && command -v crontab >/dev/null 2>&1; then
	CUR=$(crontab -l 2>/dev/null || true)
	if printf '%s\n' "$CUR" | grep -q "$MARK" 2>/dev/null; then
		METHOD="cron @reboot"
	else
		LINE="@reboot sh $START >/dev/null 2>&1 & $MARK"
		if printf '%s\n%s\n' "$CUR" "$LINE" | crontab - 2>/dev/null; then
			METHOD="cron @reboot"
		fi
	fi
fi

# 4) Alpine 风格 /etc/local.d
if [ -z "$METHOD" ] && [ -d /etc/local.d ] && ( : > /etc/local.d/.tskit_write_test ) 2>/dev/null; then
	rm -f /etc/local.d/.tskit_write_test 2>/dev/null
	printf '#!/bin/sh\nsh %s >/dev/null 2>&1 &\n' "$START" > /etc/local.d/tailscale-kit.start 2>/dev/null \
		&& chmod 0755 /etc/local.d/tailscale-kit.start 2>/dev/null \
		&& METHOD="openrc local.d"
fi

if [ -z "$METHOD" ]; then
	echo "none" > "$DIR/autostart.method" 2>/dev/null
	echo "[ts-kit] 未找到可用的开机自启机制（无 systemd / 可写 rc.local / cron / local.d）。" >&2
	echo "[ts-kit] 当前这次启动仍然可用；需要开机自启时，请用你现有的持久化手段在启动后执行：" >&2
	echo "[ts-kit]   sh $START" >&2
	exit 2
fi
echo "$METHOD" > "$DIR/autostart.method" 2>/dev/null
echo "[ts-kit] 已启用开机自启：$METHOD"
TSEOF

	chmod 0755 "$_bin/ts" "$_bin/start-tailscaled.sh" "$_bin/stop-tailscaled.sh" "$_bin/status.sh" "$_bin/enable-autostart.sh" 2>/dev/null
}

# ---------------------------------------------------------------------------
# 卸载
# ---------------------------------------------------------------------------
do_uninstall() {
	find_existing_dir || die "没有找到已安装的 tailscale-kit（可用 TS_DIR=... 指定安装目录）"
	say "正在卸载：$INSTALL_DIR"
	sh "$INSTALL_DIR/bin/stop-tailscaled.sh" >/dev/null 2>&1 || true

	# systemd
	if [ -f /etc/systemd/system/tailscale-kit.service ]; then
		command -v systemctl >/dev/null 2>&1 && systemctl disable tailscale-kit.service >/dev/null 2>&1
		rm -f /etc/systemd/system/tailscale-kit.service 2>/dev/null
		command -v systemctl >/dev/null 2>&1 && systemctl daemon-reload >/dev/null 2>&1
	fi
	# rc.local
	if [ -f /etc/rc.local ] && grep -q "$MARK" /etc/rc.local 2>/dev/null; then
		if grep -v "$MARK" /etc/rc.local > "/etc/rc.local.tskit.$$" 2>/dev/null; then
			cat "/etc/rc.local.tskit.$$" > /etc/rc.local 2>/dev/null || true
		fi
		rm -f "/etc/rc.local.tskit.$$" 2>/dev/null
	fi
	# cron
	if command -v crontab >/dev/null 2>&1; then
		_REST=$(crontab -l 2>/dev/null | grep -v "$MARK" || true)
		if [ -n "$_REST" ]; then
			printf '%s\n' "$_REST" | crontab - 2>/dev/null || true
		else
			crontab -r 2>/dev/null || true
		fi
	fi
	# local.d
	rm -f /etc/local.d/tailscale-kit.start 2>/dev/null

	rm -rf "$INSTALL_DIR" 2>/dev/null || die "删除 $INSTALL_DIR 失败"
	say "已卸载 tailscale-kit。别忘了在 Tailscale 管理后台删除这台设备（如果仍然存在）。"
}

# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
if [ "$ACTION" = "uninstall" ]; then
	do_uninstall
	exit 0
fi

detect_arch
pick_install_dir
say "安装目录：${INSTALL_DIR}（文件系统：$(fs_type_of "$INSTALL_DIR")，架构：${ARCH}）"

install_binaries
TS_BIN="$INSTALL_DIR/bin/tailscale"
TS="$INSTALL_DIR/bin/ts"
_ver=$("$TS_BIN" version 2>/dev/null | head -n 1 | tr -d '\r')
[ -n "$_ver" ] || die "二进制无法运行（架构不匹配或文件损坏）：$TS_BIN"
say "Tailscale 版本：$_ver"

write_config
write_runtime_scripts

# 重启守护进程（让新配置生效）
sh "$INSTALL_DIR/bin/stop-tailscaled.sh" >/dev/null 2>&1 || true
sh "$INSTALL_DIR/bin/start-tailscaled.sh" || die "tailscaled 启动失败，请查看 $INSTALL_DIR/log/tailscaled.log"
say "tailscaled 已启动（模式：${MODE}）"

# 开机自启（失败不阻塞）
sh "$INSTALL_DIR/bin/enable-autostart.sh" || true

# tailscale up
if [ "$SKIP_UP" = "1" ]; then
	say "已跳过 tailscale up（--skip-up）。稍后手动加入：$TS up --hostname=$HOST_NAME --ssh"
else
	set -- --hostname="$HOST_NAME" --accept-routes=false
	if [ "$SSH_ENABLE" = "1" ]; then
		set -- "$@" --ssh
	else
		set -- "$@" --ssh=false
	fi
	if [ "$ACCEPT_DNS" = "1" ]; then
		set -- "$@" --accept-dns=true
	else
		set -- "$@" --accept-dns=false
	fi
	if [ -n "$TAGS" ]; then
		set -- "$@" --advertise-tags="$TAGS"
	fi

	if [ -n "$AUTH_KEY" ]; then
		say "正在加入 tailnet（hostname=${HOST_NAME}）…"
		_OUT=$("$TS" up --auth-key="$AUTH_KEY" "$@" --timeout=90s 2>&1)
		_RC=$?
		if [ "$_RC" != "0" ]; then
			printf '%s\n' "$_OUT" | tail -n 5 >&2
			die "tailscale up 失败（常见原因：auth key 无效/已过期/已被使用、车机无法访问 controlplane.tailscale.com、ACL 限制）"
		fi
		_STATE=$("$TS" status --json 2>/dev/null | grep -m1 '"BackendState"' | sed 's/.*: *"\(.*\)".*/\1/')
		say "已加入 tailnet（BackendState=${_STATE:-unknown}）"
	else
		say "未提供 --auth-key：执行交互式登录（25 秒内复制下面的登录链接到浏览器打开）…"
		_OUT=$("$TS" up "$@" --timeout=25s 2>&1) || true
		printf '%s\n' "$_OUT" | grep -E 'https://login\.tailscale\.com' || true
		say "若超时未完成：在浏览器打开上面的链接授权即可；随后用 $TS status 检查是否已登录。"
	fi
fi

# 汇总
IP=$("$TS" ip -4 2>/dev/null | head -n 1)
_SSHFLAG="已启用 Tailscale SSH"
[ "$SSH_ENABLE" = "1" ] || _SSHFLAG="未启用 Tailscale SSH"

echo
say "================ 安装完成 ================"
say "安装目录 : $INSTALL_DIR"
say "运行模式 : ${MODE}（userspace 模式不创建 tailscale0 网卡）"
say "主机名   : ${HOST_NAME}（${_SSHFLAG}）"
[ -n "$IP" ] && say "Tailscale IP : $IP"
say "开机自启 : $(cat "$INSTALL_DIR/autostart.method" 2>/dev/null || echo unknown)"
say "管理命令 : $TS status | $TS serve status | sh $INSTALL_DIR/bin/status.sh"
if [ "$SSH_ENABLE" = "1" ] && [ -n "$IP" ]; then
	say "远程入口 : ssh root@${HOST_NAME}    （先确认 tailnet ACL 的 ssh 规则允许 root）"
fi
if [ -n "$PROXY_PORT" ] && [ "$PROXY_PORT" != "0" ] && [ "$MODE" = "userspace" ]; then
	say "本地代理 : SOCKS5/HTTP 127.0.0.1:${PROXY_PORT}（给车机上其它程序访问 tailnet 用，可选）"
fi
say "=========================================="

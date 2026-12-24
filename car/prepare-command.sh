#!/bin/sh
# =============================================================================
# 生成「Tesla USB 工具 → 自定义命令」用的 stage-1 命令（必须 ≤ 474 字节，纯 ASCII）
#
# 原理：/bin/sh -c " 先用 curl 或 wget 把 install.sh 拉到 /tmp/.tskit.sh，
#       再带上 TS_AUTHKEY / TS_HOSTNAME 在后台启动它（nohup … &），立刻返回，
#       避免 udev 事件处理等待漫长的下载过程。
#
# 用法：
#   ./prepare-command.sh <install.sh 的 URL> <auth key> [hostname]
#
# 输出：
#   stdout = 一行可直接粘贴到工具「自定义命令」的命令（成功时）
#   stderr = 长度、剩余字节数等提示
#   例：./prepare-command.sh 'https://raw.githubusercontent.com/Kaiser-DMr/Tesla-USB-Root/main/car/install.sh' 'tskey-auth-xxxx' | pbcopy
# =============================================================================

MAX_BYTES=474
URL="${1:-}"
KEY="${2:-}"
HOST="${3:-tesla-mcu}"

usage() {
	cat >&2 <<'EOF'
用法: prepare-command.sh <install.sh 的 URL> <auth key> [hostname]

  URL      车机可访问的 install.sh 地址（http/https），例如：
             https://raw.githubusercontent.com/<you>/<repo>/main/car/install.sh
  auth key Tailscale auth key（tskey-auth-…）；建议用一次性 key，装完即失效
  hostname tailnet 主机名，默认 tesla-mcu

成功时 stdout 只输出命令本身（可 | pbcopy 后粘贴到工具「自定义命令」）；
长度等信息输出到 stderr。命令上限 474 字节（对应扇区里 E:REMOVE_CMD= 之后的空间）。
EOF
}

if [ "$URL" = "-h" ] || [ "$URL" = "--help" ]; then
	usage; exit 0
fi
if [ -z "$URL" ] || [ -z "$KEY" ]; then
	usage; exit 2
fi

case "$URL" in
	https://*|http://*) ;;
	*) echo "错误：URL 必须以 https:// 或 http:// 开头" >&2; exit 2 ;;
esac
case "$URL" in
	*' '*|*"'"*|*'"'*|*'`'*|*'$'*|*'\'*)
		echo "错误：URL 不能包含空格、引号、反斜杠、\` 或 \$（会被 udev / shell 解析弄坏）" >&2; exit 2 ;;
esac
case "$URL" in
	http://*) echo "提示：http:// 明文传输，建议使用 https://" >&2 ;;
esac

printf '%s' "$KEY" | grep -Eq '^tskey-[A-Za-z0-9_-]+$' || {
	echo "错误：auth key 格式应类似 tskey-auth-xxxxxxxx 或 tskey-client-xxxxxxxx" >&2; exit 2; }
case "$KEY" in
	tskey-auth-*) ;;
	*) echo "提示：非 tskey-auth- 前缀的 key 请确认是当前 Tailscale 版本支持的 auth key" >&2 ;;
esac

printf '%s' "$HOST" | grep -Eq '^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$' || {
	echo "错误：hostname 只能包含字母、数字、点、下划线、连字符，且不超过 63 字符" >&2; exit 2; }

# 组装 stage-1：拉取脚本 → 写到 /tmp/.tskit.sh → 带环境变量后台执行（日志 /tmp/.tskit.log）
CMD="/bin/sh -c \"(curl -fsSL '$URL' || wget -qO- '$URL') > /tmp/.tskit.sh && TS_AUTHKEY='$KEY' TS_HOSTNAME='$HOST' nohup sh /tmp/.tskit.sh > /tmp/.tskit.log 2>&1 &\""

# 字节数与 ASCII 校验（命令里只允许可打印 ASCII + 空格）
BYTES=$(printf '%s' "$CMD" | LC_ALL=C wc -c | tr -d ' ')
if LC_ALL=C printf '%s' "$CMD" | grep -q '[^ -~]'; then
	echo "错误：生成的命令包含非 ASCII 字符，请检查 URL / key / hostname" >&2; exit 2
fi

if [ "$BYTES" -gt "$MAX_BYTES" ]; then
	echo "错误：命令长度 $BYTES 字节，超过上限 $MAX_BYTES 字节（超出 $((BYTES - MAX_BYTES)) 字节）。" >&2
	echo "      可尝试：换更短的 URL（如短链 / 自己的短域名）、缩短 hostname；" >&2
	echo "      或改用离线/已有 shell 方式安装（见 car/README.md）。" >&2
	exit 1
fi

printf '%s\n' "$CMD"
echo "长度：$BYTES / $MAX_BYTES 字节（剩余 $((MAX_BYTES - BYTES)) 字节）" >&2
echo "提示：auth key 会短暂写入 U 盘 N-2 扇区；建议使用一次性（非 reusable）key，装完在后台撤销。" >&2

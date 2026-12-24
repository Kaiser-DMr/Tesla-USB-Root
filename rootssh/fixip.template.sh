#!/bin/sh
# 车机开机自动拉起：独立 sshd 2222 + 反向 SSH 隧道守护
# 放在 /home/tesla/fixip.sh（/home 重启后保留），由 U 盘命令 "sh /home/tesla/fixip.sh" 触发
# 参考 SZK01010101010101/tesla-rootssh 的 fixip.template.sh；密钥与 IP/MAC 在电脑端运行时注入。
RES=/tmp/rev_res.txt
: > "$RES"
log(){ echo "$@" >> "$RES"; }
log "=== fixip setup $(date) ==="
log "uid=$(id)"

mkdir -p /home/tesla/.ssh /root/.ssh /var/run/sshd /tmp
chmod 755 /var/run/sshd 2>/dev/null

cat > /home/tesla/.ssh/authorized_keys <<'EOF'
__TESLA_AUTH_PUBKEY__
EOF
cp /home/tesla/.ssh/authorized_keys /root/.ssh/authorized_keys
chmod 700 /home/tesla/.ssh /root/.ssh
chmod 600 /home/tesla/.ssh/authorized_keys /root/.ssh/authorized_keys

cat > /home/tesla/.ssh/id_rev <<'EOF'
__REV_PRIVATE_KEY__
EOF
chmod 600 /home/tesla/.ssh/id_rev

cat > /home/tesla/.ssh/sshd_tesla.conf <<'EOF'
Port 2222
ListenAddress 127.0.0.1
HostKey /var/etc/ssh/ssh_host_ed25519_key
HostKey /var/etc/ssh/ssh_host_ecdsa_key
PermitRootLogin yes
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
AuthorizedKeysFile /home/tesla/.ssh/authorized_keys
StrictModes no
PidFile /tmp/sshd_tesla.pid
Subsystem sftp internal-sftp
EOF
chmod 600 /home/tesla/.ssh/sshd_tesla.conf
chown -R tesla:tesla /home/tesla/.ssh

cat > /home/tesla/revwatch.sh.new <<'EOF'
#!/bin/sh
PIDFILE=/tmp/revwatch.pid
if [ -f "$PIDFILE" ]; then
  P=$(cat "$PIDFILE" 2>/dev/null)
  if [ -n "$P" ] && kill -0 "$P" 2>/dev/null; then exit 0; fi
fi
echo $$ > "$PIDFILE"
trap 'rm -f "$PIDFILE"' EXIT
LOG=/home/tesla/revwatch.log
SSH=/usr/bin/ssh
KEY=/home/tesla/.ssh/id_rev
CONF=/home/tesla/.ssh/sshd_tesla.conf
echo "=== revwatch start $(date) ===" >> "$LOG"
while true; do
  mkdir -p /var/run/sshd
  chmod 755 /var/run/sshd 2>/dev/null
  if ! /sbin/ss -lnt 2>/dev/null | grep -q ':2222 '; then
    /usr/sbin/sshd -f "$CONF" -E /tmp/sshd_tesla.log >> "$LOG" 2>&1
  fi
  # 优先用 ARP 表里电脑 MAC 对应的当前 IP，再试常见地址
  CAND=""
  IPMAC=$(ip neigh 2>/dev/null | awk '$5=="__PC_MAC__" {print $1}' | head -1)
  [ -n "$IPMAC" ] && CAND="$IPMAC "
  CAND="$CAND __PC_IPS__ 192.168.137.1"
  for H in $CAND; do
    [ -n "$H" ] || continue
    echo "$(date) try $H" >> "$LOG"
    "$SSH" -N -T -i "$KEY" -p __REV_PORT__ \
      -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
      -o PreferredAuthentications=publickey -o PubkeyAuthentication=yes \
      -o ConnectTimeout=4 -o ServerAliveInterval=10 -o ServerAliveCountMax=3 \
      -o ExitOnForwardFailure=yes \
      -R 127.0.0.1:2200:127.0.0.1:2222 "rev@$H" >> "$LOG" 2>&1
    sleep 1
  done
  # 日志太大就截短
  if [ -f "$LOG" ] && [ "$(wc -c < "$LOG")" -gt 120000 ]; then
    tail -200 "$LOG" > /tmp/revwatch.trim && cat /tmp/revwatch.trim > "$LOG"
  fi
  sleep 3
done
EOF
chmod 755 /home/tesla/revwatch.sh.new
chown tesla:tesla /home/tesla/revwatch.sh.new
mv -f /home/tesla/revwatch.sh.new /home/tesla/revwatch.sh

if [ -f /tmp/revwatch.pid ] && kill -0 "$(cat /tmp/revwatch.pid 2>/dev/null)" 2>/dev/null; then
  log "watchdog already running pid=$(cat /tmp/revwatch.pid)"
else
  setsid /bin/sh /home/tesla/revwatch.sh >/home/tesla/revwatch.out 2>&1 </dev/null &
  log "watchdog launched pid=$!"
fi
sleep 1
log "sshd2222=$(ss -lnt 2>/dev/null | grep ':2222 ' | head -1)"
log "done $(date)"
exit 0

# 车机 Tailscale 入口（tailscale-kit）

车机拿到 root 之后，把 Tailscale 装进车机的可写持久目录，以 **userspace 模式** 跑 `tailscaled`，再用 **Tailscale SSH** 给你一个 `ssh root@tesla-mcu` 的远程入口：

- 不依赖 `/dev/net/tun`、不改车机路由 / DNS（不会影响车机原有的联网与云端连接）；
- 不需要在车机上另装 `sshd`（Tailscale SSH 由 `tailscaled` 内置提供）；
- 二进制是 Tailscale 官方静态构建（amd64 / arm64），下载后校验官方 SHA-256，或使用离线包。

```
install.sh  ──►  可写持久目录（默认 /var/lib/tailscale-kit）
                  ├─ bin/{tailscale, tailscaled, ts, start/stop/status, enable-autostart}
                  ├─ state/  run/  log/    config.env（不含 auth key）
                  └─ 自启: systemd → /etc/rc.local → cron @reboot → /etc/local.d
       │
       └─►  tailscaled --tun=userspace-networking（可选本地 SOCKS5/HTTP 代理 127.0.0.1:1055）
              └─►  tailscale up --ssh --hostname=tesla-mcu --auth-key=… --accept-dns=false
                     └─►  电脑/手机: ssh root@tesla-mcu
```

## 图形界面（推荐，零命令行）

**直接双击一键启动**：macOS 双击项目根目录的 **`启动 车机 Tailscale 入口.command`**，Windows 双击 **`启动 车机 Tailscale 入口.bat`**——会启动本地服务并自动打开浏览器，**直接进入「车机 Tailscale 入口」标签页**（地址形如 `http://127.0.0.1:8686/?view=car`）。

也可以先双击 `启动 Tesla USB Root.command` / `.bat` 或运行 `python3 app.py`，再点击顶部标签 **「车机 Tailscale 入口」**；命令行指定标签用 `python3 app.py --view car`。

![车机 Tailscale 入口界面（演示模式）](../docs/screenshots/car-tailscale.png)

| 界面区域 | 能做什么 |
| --- | --- |
| ① 生成 U 盘一键命令 | 填 install.sh 地址、auth key、hostname → 实时校验 + 字节进度条（≤474）+ 命令预览；可「复制命令」或「**填入写入命令并去写入**」（自动切回 U 盘标签并设为自定义命令） |
| ② 打包离线包 | 「打包脚本包」无需联网；「下载并打包完整离线包」可选架构 / Tailscale 版本，实时进度与日志，完成后显示保存路径、大小、SHA-256、包内文件，可复制路径 / 打开所在文件夹；下方列出 `car/dist/` 已有产物（点击在文件夹中显示） |
| ③ 在车机上安装 | 三种方式的命令自动带上表单里的 key 与 hostname，一键复制 |
| 右侧栏 | Tailscale 后台准备（生成 auth key 链接、`tag:car` ACL 示例可复制）、装好之后的 `ssh` / 诊断命令、运行日志 |

界面里的功能由仓库根目录的 `car_kit.py`（纯 Python，跨平台）实现，与 `prepare-command.sh` / `offline-bundle.sh` 的 shell 版结果一致；没有图形环境或想写脚本时仍可直接用下面的 shell 命令。

## 文件说明

| 文件 | 运行位置 | 作用 |
| --- | --- | --- |
| `install.sh` | 车机（root） | 自包含安装器：选目录、装二进制、启动 tailscaled、配自启、`tailscale up`；支持 `--from-dir` 离线安装、`--uninstall` |
| `prepare-command.sh` | 电脑（Mac/Linux） | 生成 ≤474 字节的 stage-1 命令，粘贴到本仓库工具的「自定义命令」里，实现「插拔 U 盘装 Tailscale」 |
| `offline-bundle.sh` | 电脑（Mac/Linux） | 打离线包：默认下载官方静态二进制并校验 SHA-256，连同 `install.sh`、`prepare-command.sh`、`README.md` 打成 `dist/tailscale-kit-offline-<版本>-<架构>.tar.gz`；`--scripts-only` 只打脚本包（约 20 KB，无需联网） |
| `../car_kit.py` | 电脑（GUI 后端） | 图形界面调用的纯 Python 实现：stage-1 命令生成、离线包构建（与 shell 版结果一致，Windows 也可用） |
| `../启动 车机 Tailscale 入口.command` / `.bat` | 电脑（macOS / Windows） | 双击一键启动并直接打开「车机 Tailscale 入口」标签页，等价于运行 `python3 app.py --view car` |

---

## 一、前置准备（Tailscale 管理后台）

1. 打开 Tailscale Admin Console → **Settings → Keys → Generate auth key**：
   - 推荐 **Reusable 关闭（一次性）**、Expiration 设短（如 1 天）、按需设 Tags（如 `tag:car`）或 Ephemeral。
   - 原因：方式 B 的 auth key 会短暂写进 U 盘 `N-2` 扇区；一次性 key 用过即失效，暴露面最小。
2. **ACL / SSH 规则**：
   - 使用**未打 tag** 的一次性 key（设备归你所有）：默认策略已包含 `autogroup:member → autogroup:self` 的 SSH check 规则，且 `users` 含 `root`，配合安装时的 `--ssh` 即可直接 `ssh root@tesla-mcu`（首次会要求浏览器确认）。通常无需改 ACL。
   - 如果给 key 打了 `tag:car`，默认的 `autogroup:self` 不再匹配，需要在 Access Controls 里加（示例）：

     ```json
     {
       "tagOwners": { "tag:car": ["autogroup:admin"] },
       "grants": [
         { "src": ["autogroup:member"], "dst": ["tag:car"], "ip": ["*"] }
       ],
       "ssh": [
         { "action": "check", "src": ["autogroup:member"], "dst": ["tag:car"], "users": ["root"], "checkPeriod": "12h" }
       ]
     }
     ```
3. 车机需能出站访问 `controlplane.tailscale.com`（TCP 443）与 DERP / WireGuard（`41641/UDP` 直连可选，走 DERP 中继也能用）。

## 二、三种安装方式

### 方式 A：车机已有 shell（最稳，推荐先试）

```sh
# 电脑上：把本目录拷到车机
scp -r car root@<车机地址>:/tmp/tailscale-kit

# 车机上（root）：
sh /tmp/tailscale-kit/install.sh --auth-key tskey-auth-xxxx --hostname tesla-mcu
```

车机根文件系统若是只读的，先找可写持久分区，用 `TS_DIR` 指定：

```sh
TS_DIR=/你的/可写持久目录 sh install.sh --auth-key tskey-auth-xxxx
# 确认要装在 overlay 等非典型文件系统：TS_ALLOW_ANY_FS=1 TS_DIR=... sh install.sh ...
```

### 方式 B：一条命令（配合 USB 工具的「自定义命令」）

1. 先把 `car/install.sh` 放到一个车机能访问的 **HTTPS** 地址。最省事：把 `car/` 提交进你的 GitHub 仓库，raw 链接即 URL：
   `https://raw.githubusercontent.com/Kaiser-DMr/Tesla-USB-Root/main/car/install.sh`
2. 电脑上生成 stage-1 命令（自动校验 ≤474 字节）：

   ```sh
   chmod +x car/*.sh
   ./car/prepare-command.sh 'https://raw.githubusercontent.com/Kaiser-DMr/Tesla-USB-Root/main/car/install.sh' 'tskey-auth-xxxx' tesla-mcu | pbcopy
   # stderr 会打印：长度：361 / 474 字节（剩余 113 字节）
   ```
3. 粘贴到工具的「② 配置写入命令 → 自定义命令」→ 写入 U 盘 → 车机上插拔触发（remove 事件）。
4. stage-1 会把安装器下载到 `/tmp/.tskit.sh`，并**后台**执行（日志 `/tmp/.tskit.log`），几秒内返回，不占用 udev 事件处理。
   等 1–3 分钟（取决于车机网速），在电脑上 `tailscale status` 看到 `tesla-mcu` 即成功；然后 `ssh root@tesla-mcu`。
5. 如需排查：在车机上（若还能拿到 shell）看 `/tmp/.tskit.log` 与 `/var/lib/tailscale-kit/log/tailscaled.log`。

> 生成的命令形如：
> `/bin/sh -c "(curl -fsSL 'URL' || wget -qO- 'URL') > /tmp/.tskit.sh && TS_AUTHKEY='tskey-auth-…' TS_HOSTNAME='tesla-mcu' nohup sh /tmp/.tskit.sh > /tmp/.tskit.log 2>&1 &"`
> auth key 只在执行时以环境变量传入，不落盘（`config.env` 不含 key）。

### 方式 C：离线包（车机下载慢 / 没有 `curl`、`wget` 时用）

```sh
./car/offline-bundle.sh                     # 完整离线包：默认 amd64、版本 1.106.6；可加 --arch arm64 --version x.y.z
# 产物：car/dist/tailscale-kit-offline-1.106.6-amd64.tar.gz（约 39 MB）
#       包内：install.sh、prepare-command.sh、README.md、INSTALL.txt、binaries/{tailscale,tailscaled}

./car/offline-bundle.sh --scripts-only      # 仅脚本包（约 20 KB，不联网、不含二进制）
# 产物：car/dist/tailscale-kit-scripts-1.106.6.tar.gz
#       包内：install.sh、prepare-command.sh、README.md、INSTALL.txt
```

把 tar.gz 拷到 U 盘 / 车机后：

```sh
tar -xzf tailscale-kit-offline-1.106.6-amd64.tar.gz && cd tailscale-kit
sh install.sh --from-dir ./binaries --auth-key tskey-auth-xxxx --hostname tesla-mcu
```

包里的 `prepare-command.sh` 可离线生成 stage-1 命令（不需要车机或 Tailscale 账号在线，只要知道 `install.sh` 的 HTTPS 地址即可）：

```sh
sh prepare-command.sh 'https://raw.githubusercontent.com/Kaiser-DMr/Tesla-USB-Root/main/car/install.sh' 'tskey-auth-xxxx' tesla-mcu | pbcopy
```

> 离线包只省去「下载 Tailscale 二进制」；`tailscale up` 仍要求车机能连 `controlplane.tailscale.com`。
> 不想用 auth key 时也可不带 `--auth-key`：安装器会打印 `https://login.tailscale.com/a/…` 登录链接，在浏览器里打开授权即可。

## 三、装好之后

车机上（安装目录默认 `/var/lib/tailscale-kit`，可用 `TS_DIR` 覆盖）：

```sh
sh /var/lib/tailscale-kit/bin/status.sh        # 一键诊断：进程 / socket / status / IP / serve / 最近日志
TS=/var/lib/tailscale-kit/bin/ts
$TS status
$TS ip -4
$TS serve status
```

- **远程登录**：`ssh root@tesla-mcu`（Tailscale SSH，首次按提示在浏览器完成 check；也可以 `tailscale ssh root@tesla-mcu`）。
- **本地代理**：userspace 模式下 tailscaled 还提供 SOCKS5/HTTP 代理（默认 `127.0.0.1:1055`），车机上其它程序可用
  `ALL_PROXY=socks5://127.0.0.1:1055 curl http://100.x.x.x:端口/` 访问 tailnet 内服务，也能反代到车机本地服务；
  不需要代理时加 `--skip-up` 前设 `TS_PROXY_PORT=0` 或安装时 `TS_PROXY_PORT=0`。
- **只暴露某个本地端口**（车机本来就有 sshd 等）：`$TS serve --bg --tcp=2222 tcp://127.0.0.1:22` 然后 `ssh -p 2222 root@tesla-mcu`；`$TS serve reset` 清除。
- **升级**：重跑 `install.sh --version <新版本> --auth-key …`（`--force` 强制重装当前版本）。
- **手动加入 / 重登**：`$TS up --hostname=tesla-mcu --ssh --accept-dns=false --auth-key=…`
- **卸载**：`sh install.sh --uninstall`（停进程、清自启项、删除安装目录）；再到 Tailscale 后台删掉设备。
- **常用安装参数**（`sh install.sh --help`）：

  | 参数 / 环境变量 | 默认 | 说明 |
  | --- | --- | --- |
  | `--auth-key` / `TS_AUTHKEY` | 无 | auth key；不传则打印交互登录链接 |
  | `--hostname` / `TS_HOSTNAME` | `tesla-mcu` | tailnet 主机名 |
  | `--from-dir` / `TS_FROM_DIR` | 无 | 离线二进制目录（含 `tailscale`、`tailscaled`） |
  | `--version` / `TS_VERSION` | `1.106.6` | 下载的 Tailscale 版本 |
  | `--mode` / `TS_MODE` | `userspace` | `kernel` 需要 `/dev/net/tun` |
  | `--ssh` / `--no-ssh` | 开 | Tailscale SSH |
  | `--accept-dns` | 关 | 是否让 Tailscale 接管 DNS（建议保持关闭） |
  | `--dir` / `TS_DIR` | 自动挑选 | 安装目录 |
  | `--tags` / `TS_TAGS` | 无 | 带 tag 的 key 对应标签，如 `tag:car` |
  | `--skip-up` | 关 | 只装并启动 tailscaled，不执行 `up` |
  | `--uninstall` | — | 卸载 |
  | `TS_PROXY_PORT` | `1055` | 本地 SOCKS5/HTTP 代理端口，`0` 关闭 |
  | `TS_ALLOW_ANY_FS=1` | 关 | 允许安装在 overlay 等非典型文件系统（容器测试用） |

## 四、自启、休眠与 OTA

- 安装器按 **systemd → `/etc/rc.local` → cron `@reboot` → `/etc/local.d`** 依次尝试写入自启项，结果记录在 `安装目录/autostart.method`。
- 都没有（或 `/etc` 只读）时，**当前这次启动仍然可用**，安装仍算成功；需要开机自启时用你现有的持久化手段在启动后执行
  `sh /安装目录/bin/start-tailscaled.sh`（之后可重新运行 `sh /安装目录/bin/enable-autostart.sh` 重试）。
- 车机**休眠后进程停止**，Tailscale 不可达；唤醒 / 上电后依赖自启恢复。想长期在线需要让车机保持唤醒（驻车耗电，不建议长期）。
- OTA 可能清除安装目录或修复 root 漏洞；升级后运行 `status.sh` 检查，必要时重装。

## 五、安全提示

- `tailscaled` 以 root 运行且 Tailscale SSH 可登录 root：请给 Tailscale 账号开启 2FA，ACL 收窄到只允许自己，不用时 `$TS down` 或卸载。
- auth key 不要写进脚本、仓库或长期文件；本工具只在执行时通过环境变量传递，不落盘。用完可立即在后台撤销。
- 不要把 Tailscale Funnel 开到公网；`tailscale serve` 仅限 tailnet 内访问。
- 仅在驻车、安全的环境下安装调试，不要在行驶中操作车机或重启车机服务。

## 六、排障 FAQ

| 现象 | 处理 |
| --- | --- |
| `tailscale up` 报 `invalid key` / `API key does not exist` | key 输错、过期或已被使用 → 新建一个一次性 key 重试：`$TS up --hostname=… --ssh --auth-key=…` |
| `up` 卡住 / 超时 | 车机到 `controlplane.tailscale.com` 不通；换网络（Wi-Fi / 热点）重试；不带 key 时看日志里的 `https://login.tailscale.com/a/…` 链接在浏览器授权 |
| 找不到可写持久目录 | `cat /proc/mounts` 看哪个分区可写且不是 tmpfs；`TS_DIR=/你的/目录 sh install.sh …` |
| `--mode kernel` 启动失败 | 没有 `/dev/net/tun` 或内核不支持 → 用默认 `userspace` |
| 启动失败原因 | 安装器会打印日志末尾；完整日志在 `安装目录/log/tailscaled.log` |
| 1055 端口被占用 | `TS_PROXY_PORT=0` 关闭本地代理，或 `TS_PROXY_PORT=1056` 换端口 |
| `ssh root@tesla-mcu` 被拒 | 确认安装时有 `--ssh`；ACL 的 `ssh` 规则允许 `root` 访问该设备（tag 设备必须显式写，见上）；确认 `ts` 里设备名正确 |
| 车机重启后失联 | 看 `autostart.method` 是否是 `none`（见第四节）；手动或经你的持久化方式执行 `start-tailscaled.sh` |
| 想换版本 | `sh install.sh --version 1.106.6 --force --auth-key …` |

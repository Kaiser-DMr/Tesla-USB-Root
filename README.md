# Tesla USB Root · 一键 U 盘 Root 工具（带界面）

基于 [Kaiser-DMr/Tesla-CMD](https://github.com/Kaiser-DMr/Tesla-CMD) 仓库思路制作的本地图形化启动工具，支持 **macOS / Windows / Linux**：自动识别 U 盘、按仓库要求逐项预检、构造 512 字节 Intel ISM 负载、一键备份原扇区并写入整盘 `N-2` 扇区，写入后逐字节回读校验，并支持一键恢复。工具内置三个标签页：

- **「U 盘 Root 写入」**：设备预检、命令配置、负载预览、一键写入与恢复；
- **「车机 Tailscale 入口」**：车机 root 之后，生成安装命令、打包离线包、给出三种安装方式；
- **「车机 Root SSH」**：一键制作触发 U 盘并启动 HTTP / 反向 SSH 通道，隧道连通后提供**车机配置开关（320 项候选）、自定义命令、文件管理、AI 帮改**，全部在界面里点按钮完成。

> **仅限自有车辆与授权安全研究使用。** 该命令执行路径在 `2026.38.5.13` 已修复；仓库只在隔离虚拟机（原厂 `2026.26.6.5` 用户空间）中验证了固定标记命令以 UID 0 执行，**不代表某版本以下的所有实车都能直接获得 root**，请以实车固件规则核对为准。

## 下载（Releases）

- **[Releases · 最新版本](https://github.com/Kaiser-DMr/Tesla-USB-Root/releases/latest)**
- `Tesla-USB-Root-v1.0.2.zip` / `Tesla-USB-Root-v1.0.2.tar.gz`：完整工具包（源码、界面、启动器、`car/`、`rootssh/`、`docs/`、`tests/`）。解压后进入 `tesla-usb-root/`，双击 `启动 Tesla USB Root.command`（macOS）或 `启动 Tesla USB Root.bat`（Windows），或运行 `python3 app.py`。
- `tailscale-kit-offline-1.106.6-amd64.tar.gz`：可选，车机不能联网时用的 Tailscale 离线安装包（含官方 amd64 静态二进制与脚本）；`tailscale-kit-scripts-1.106.6.tar.gz` 为仅脚本包（约 15 KB）。
- `SHA256SUMS.txt`：发布文件的 SHA-256 校验值，校验命令 `shasum -a 256 -c SHA256SUMS.txt`。
- 也可以直接 `git clone` 本仓库或下载源码压缩包；本工具无第三方依赖（反向 SSH 的 `asyncssh` 可在界面一键安装到 `rootssh_runtime/pydeps`）。

## 界面预览

> 截图使用界面内置的**演示模式**（模拟设备与模拟数据），不会触碰真实磁盘。

**「U 盘 Root 写入」标签**：选择 U 盘并查看四项预检（512 字节扇区 / MBR / 尾部未分配 / 外置 USB）、配置写入命令、实时预览负载的十六进制、ASCII 与 SHA-256。

![U 盘 Root 写入界面](docs/screenshots/usb-root.png)

**「车机 Tailscale 入口」标签**：填入 Tailscale auth key 后实时生成带字节进度条的 stage-1 命令，并可一键打包离线包、复制三种安装方式。

![车机 Tailscale 入口界面](docs/screenshots/car-tailscale.png)

**「车机 Root SSH」标签**：① U 盘 / SSH 通道、② 车机配置开关（内置 320 项候选）、③ 自定义命令、④ 文件管理、⑤ AI 帮改。

![车机 Root SSH · U 盘 / SSH 通道](docs/screenshots/rootssh-channel.png)

![车机 Root SSH · 车机配置开关](docs/screenshots/rootssh-config.png)

![车机 Root SSH · AI 帮改](docs/screenshots/rootssh-ai.png)

## 原理（来自 Tesla-CMD 仓库）

1. `/etc/udev/rules.d/20-mounterd-blkid-import.rules` 会把 `blkid` 解析出的属性导入 udev 环境变量；受影响的 Intel ISM 解析库是 `/lib/libblkid.so.1.1.0`。
2. 受影响构建的 `/lib/udev/rules.d/50-udev-default.rules` 在 USB 移除时执行属性里的命令：
   ```text
   ACTION=="remove", ENV{REMOVE_CMD}!="", RUN+="$env{REMOVE_CMD}"
   ```
3. 工具把一个 512 字节扇区写入 U 盘**整盘的 `N-2` 扇区**（`N` 为整盘扇区数），内容为：

   | 区域 | 内容 | 长度 |
   | --- | --- | --- |
   | 签名 | `Intel Raid ISM Cfg Sig. `（末尾带空格） | 24 B |
   | 换行 | `0x0A` | 1 B |
   | 属性名 | `E:REMOVE_CMD=` | 13 B |
   | 命令 | 默认 `/bin/sh -c "printf usb-cmd-ok >/run/usb-cmd-marker"` | ≤ 474 B |
   | 填充 | `0x00` | 补足到 512 B |

4. 驻车后插入 U 盘等待 add 事件，再拔出触发 remove 事件；旧版 udev 规则就会以 **UID 0** 执行该命令。

## 功能

- **设备预检**：自动列出外置 USB 磁盘，逐项校验 512 字节逻辑扇区、MBR 分区表、尾部未分配空间、外置 USB 四项条件，并显示 `N`、`N-2` 与字节偏移。
- **命令配置**：默认使用仓库原样的固定标记命令；也可切到「自定义命令」输入任意 ≤ 474 字节的可打印 ASCII 命令（实时校验并给出错误提示）。
- **扇区预览**：实时显示负载的十六进制 + ASCII 视图、各字段字节数与 SHA-256。
- **一键写入**：自动备份原始 `N-2` 扇区 → 写入负载 → 重新打开设备逐字节回读校验；经由系统授权弹窗（macOS `osascript` / Windows UAC / Linux `pkexec` / 已 root 则直接执行）完成，无需手动敲 `sudo` 或「以管理员身份运行」。
- **一键恢复**：按备份记录把原始 512 字节写回，并核对原始 SHA-256。
- **防误操作**：同一块 U 盘存在未恢复的写入记录时会拒绝再次写入，避免把负载当成原始扇区备份；可选一键卸载卷。
- **车机 Tailscale 入口（GUI）**：顶部第二个标签页「车机 Tailscale 入口」= 填表生成 ≤474 字节的 stage-1 命令（实时校验 / 字节进度条 / 一键填入「自定义命令」）+ 一键打包离线包（仅脚本包或含官方静态二进制的完整包，带实时进度、SHA-256、包内文件、打开所在文件夹）+ 三种安装方式的命令自动带上表单里的 key / 主机名，全部点按钮完成。
- **车机 Root SSH（GUI）**：顶部第三个标签页「车机 Root SSH」= 选网卡（IP/MAC）与专用 U 盘 → **一键制作 U 盘并启动 SSH**（写入触发命令 + 启动 HTTP:8000 / 反向 SSH:2222，自动弹管理员授权、备份与回读校验）；隧道连通后提供 **① 通道**（网卡/U 盘/扇区检查/恢复/服务状态/日志）、**② 车机配置开关**（`ldvs` 读取真实值、`sdv` 写入并回读校验、初读值备份、一键还原、导出 CSV）、**③ 自定义命令**（流式输出 / 历史 / 停止 / 快捷命令）、**④ 文件管理**（浏览 / 编辑 / `.bak` 备份与还原 / 上传 / 下载）、**⑤ AI 帮改**（OpenAI 兼容中转，只从 320 项内置候选里挑，写入仍走车机并回读校验；未配置 AI 时自动回落本地关键词匹配）。详见 [车机 Root SSH 章节](#车机-root-ssh一键-root--反向-ssh-通道) 与 [rootssh/README.md](rootssh/README.md)。
- **本地运行**：界面只监听 `127.0.0.1`，核心功能使用 Python 标准库；反向 SSH 服务需要可选依赖 `asyncssh`（界面可一键安装到 `rootssh_runtime/pydeps/`，不修改系统 Python），仅「AI 帮改」会在你填写并点击后访问你配置的 OpenAI 兼容中转，其余不上传数据。

## 平台支持

| 平台 | 设备枚举 | 提权方式 | 启动器 | 备注 |
| --- | --- | --- | --- | --- |
| macOS | `diskutil` | 系统管理员授权弹窗（`osascript`） | `启动 Tesla USB Root.command` | 原始设备 `/dev/diskN` → `/dev/rdiskN` |
| Windows 10 / 11 | PowerShell `Get-Disk` / `Get-Partition` | UAC 弹窗（`ShellExecuteExW` + `runas`） | `启动 Tesla USB Root.bat` | 物理磁盘 `\\.\PhysicalDriveN`；写入用 `CreateFileW` + `FILE_FLAG_WRITE_THROUGH` |
| Linux | `lsblk` + `/sys` | `pkexec`（没有时请 `sudo python3 app.py`） | `python3 app.py` | 原始设备 `/dev/sdX` |

环境要求：Python 3.9+（macOS / Linux 通常自带；Windows 请从 python.org 安装并勾选 Add to PATH）。Windows 还需要系统自带的 `powershell.exe`（Windows 10/11 默认都有）。

## 一键启动（双击）

| 系统 | 双击这个文件 | 打开后 |
| --- | --- | --- |
| macOS | `启动 Tesla USB Root.command` | 默认进入「U 盘 Root 写入」标签；顶部可切换「车机 Tailscale 入口」「车机 Root SSH」 |
| Windows | `启动 Tesla USB Root.bat` | 同上 |

- 双击即可：启动本地服务（仅监听 `127.0.0.1`，**不需要**管理员权限）并自动用默认浏览器打开界面；关闭终端窗口或按 `Ctrl+C` 即停止服务。
- macOS 首次双击若被系统拦截：右键 → 打开（或在终端 `chmod +x` 后运行）。Windows 上双击 `.bat` 即可；启动脚本本身不需要管理员身份，只有真正写入 U 盘时才弹 UAC。
- 命令行可直接指定打开哪个标签：`python3 app.py`（U 盘标签）、`python3 app.py --view car`（车机 Tailscale 标签）或 `python3 app.py --view rootssh`（车机 Root SSH 标签，对应 `http://127.0.0.1:8686/?view=rootssh`，也支持 `#rootssh`）。在界面里切换标签会同步地址栏，刷新或收藏都会停在当前标签。
- 重复双击也可以同时打开多个实例：端口被占用时会自动顺延（8686 → 8687 → …），互不影响。

## 快速开始

### Windows

双击 **`启动 Tesla USB Root.bat`**（或在终端执行 `py -3 app.py` / `python app.py`）。脚本会启动本地服务并自动用默认浏览器打开界面；启动本身**不需要**管理员权限。需要直接打开车机相关标签时，可在终端用 `py -3 app.py --view car` 或 `--view rootssh`。

1. 插入 U 盘，在「① 选择 U 盘」中选中它，确认四枚预检标记全部为绿色（页面会显示 `\\.\PhysicalDriveN` 与盘符，如 `E:\`）。
2. 选择「固定标记测试」或输入自定义命令，检查负载预览。若提示卷已挂载，可点「卸载卷」——会弹出 UAC 授权并临时移除该磁盘的盘符（**重新插拔后恢复**），不会改动任何分区数据；不卸载直接写入未分配扇区通常也可以。
3. 勾选确认项 →「备份并一键写入 U 盘」→ 在 UAC 弹窗点「是」→ 等待回读校验完成。
4. 在车机上按右侧「在车机上验证」步骤操作；验证完成后回到本页点「立即恢复原扇区」。

准备符合要求的 U 盘（**会清空整块 U 盘，请先完整备份**）：以管理员身份打开命令提示符，`diskpart` → `list disk` → `select disk N`（N 以容量确认）→ `clean` → `convert mbr` → `create partition primary size=4096` → `format fs=fat32 quick label=TESLA` → `exit`。分出的容量小于整盘容量时，尾部即保持未分配；界面「如何准备符合要求的 U 盘？」里也有可一键复制的命令。

> 说明：Windows 下在资源管理器中「弹出」U 盘会把设备从系统移除，无法再写入；如遇写入被占用，请先关闭该 U 盘上打开的文件 / 窗口，或用页面里的「卸载卷」。

### macOS（推荐）

双击 **`启动 Tesla USB Root.command`**（首次可能需在「系统设置 → 隐私与安全性」允许；或在终端 `chmod +x` 后运行）。脚本会启动本地服务并自动用默认浏览器打开界面，顶部可切换三个标签。

或在终端：

```bash
cd tesla-usb-root
python3 app.py            # 默认 http://127.0.0.1:8686/ ，端口被占用会自动顺延
python3 app.py --view car     # 直接打开「车机 Tailscale 入口」标签
python3 app.py --view rootssh # 直接打开「车机 Root SSH」标签
python3 app.py --no-browser --port 9000
```

### Linux

```bash
cd tesla-usb-root
python3 app.py            # 写入时通过 pkexec 弹出 polkit 授权；没有 pkexec 时请用 sudo python3 app.py
```

> 界面与后端交互需要 HTTP 服务，请不要直接双击打开 `ui/index.html`。用 `file://` 直接打开时页面会进入**静态演示模式**（仅展示界面与模拟数据，不读写任何磁盘）。

## 使用步骤（车机侧）

1. 准备一块**专用、已备份**的 U 盘：512 字节逻辑扇区、MBR 分区表、磁盘末尾保留未分配空间（界面「如何准备符合要求的 U 盘？」里有 macOS / Windows 命令示例，都会清空 U 盘）。
2. 插入 U 盘，在「① 选择 U 盘」中选中它，确认四枚预检标记全部为绿色。
3. 在「② 配置写入命令」选择「固定标记测试」（默认）或输入自定义命令，检查负载预览。
4. 勾选确认项，点击「备份并一键写入 U 盘」，在系统授权弹窗确认，等待回读校验完成。
5. 车辆**驻车**后插入 U 盘，等待几秒，再拔出触发 remove 事件；在同一次启动中用 Service Shell 检查：
   ```sh
   cat /run/usb-cmd-marker      # 期望输出 usb-cmd-ok
   ls -ln /run/usb-cmd-marker   # 期望属主为 UID 0
   ```
   仅出现 U 盘图标、报错或弹窗不算执行证据。
6. 验证完成后点击结果面板里的「立即恢复原扇区」（或右侧「备份与恢复」中的「恢复原扇区」），核对原始 SHA-256。

### 自定义命令说明

- 属性值由 udev `RUN+=` 执行，**不做 shell 解析**；需要重定向、管道、多命令时请用 `/bin/sh -c "..."` 包裹，例如仓库同款结构：
  `/bin/sh -c "id >/run/usb-root-id"`。
- 命令只能包含可打印 ASCII（0x20–0x7E），不能含换行 / 回车 / NUL，最长 474 字节。
- 自定义命令的执行结果需按命令自身语义验证（如检查写入 `/run/...` 文件的属主是否为 UID 0）。

## 车机 root 之后：Tailscale 远程入口（可选）

`car/` 目录附带一套「Tailscale 入口」部署包：车机 root 后把 Tailscale 装进车机可写持久目录，以 userspace 模式运行 `tailscaled`（不依赖 `/dev/net/tun`、不改路由与 DNS），并通过 Tailscale SSH 获得 `ssh root@tesla-mcu` 的远程入口。

### 一键启动（推荐）

双击 `启动 Tesla USB Root.command`（macOS）/ `启动 Tesla USB Root.bat`（Windows）启动工具后，点顶部标签 **「车机 Tailscale 入口」**；也可以命令行运行 `python3 app.py --view car`，浏览器会**直接打开「车机 Tailscale 入口」标签页**（`http://127.0.0.1:8686/?view=car`）。

### 界面里能做什么

1. 填入 Tailscale auth key（`install.sh` 地址与 hostname 已预填）→ 实时生成带字节进度条的 stage-1 命令，可「复制命令」或「**填入写入命令并去写入**」（自动切回 U 盘标签并设为自定义命令）；
2. 点「打包脚本包」或「下载并打包完整离线包」→ 实时进度 / 日志，完成后显示保存路径、SHA-256 与包内文件，可打开所在文件夹；
3. 「在车机上安装」里的三种方式命令自动带上你填的 key 与主机名，一键复制；
4. 右侧栏有 Tailscale 后台准备（生成 key 链接、`tag:car` ACL 示例）、装好之后的 `ssh` / 诊断命令与运行日志。

### 命令行方式（无图形环境时）

```sh
# 车机已有 shell：直接跑（root）
sh car/install.sh --auth-key tskey-auth-xxxx --hostname tesla-mcu

# 只有 U 盘通道：先生成 ≤474 字节的 stage-1 命令（install.sh 需放在可访问的 HTTPS 地址）
./car/prepare-command.sh 'https://raw.githubusercontent.com/Kaiser-DMr/Tesla-USB-Root/main/car/install.sh' 'tskey-auth-xxxx' tesla-mcu | pbcopy
# 粘贴到界面「自定义命令」→ 写入 U 盘 → 车机上插拔

# 车机不能联网下载：在电脑上打离线包（含官方静态二进制 + install.sh + prepare-command.sh）
./car/offline-bundle.sh          # → car/dist/tailscale-kit-offline-1.106.6-amd64.tar.gz
./car/offline-bundle.sh --scripts-only   # 仅脚本包（install.sh + prepare-command.sh，约 15 KB，无需联网）
```

详细步骤（auth key 与 ACL 配置、自启 / 休眠 / OTA 说明、排障 FAQ）见 **[car/README.md](car/README.md)**。

## 车机 Root SSH：一键 root + 反向 SSH 通道

`rootssh/` 提供「一键 Root + 反向 SSH 通道」，并合入本工具的顶部第三个标签 **「车机 Root SSH」**（纯 Python 后端 + Web UI，macOS / Windows / Linux 通用）。

![车机 Root SSH · U 盘 / SSH 通道](docs/screenshots/rootssh-channel.png)

![车机 Root SSH · 车机配置开关](docs/screenshots/rootssh-config.png)

![车机 Root SSH · AI 帮改](docs/screenshots/rootssh-ai.png)

### 一键启动

双击 `启动 Tesla USB Root.command`（macOS）/ `启动 Tesla USB Root.bat`（Windows）启动工具后，点顶部标签 **「车机 Root SSH」**；也可以命令行运行 `python3 app.py --view rootssh`，浏览器直接打开 `http://127.0.0.1:8686/?view=rootssh`。

### 流程（界面上点完）

1. **选择电脑网络**：挑与车机同一 Wi-Fi 的网卡（显示 IP / MAC，默认路由所在私网网卡标为「首选」）。
2. **选择专用 U 盘**：与「U 盘 Root 写入」共用预检与备份记录（512 B 扇区 / MBR / 尾部未分配 / 外置 USB）；只写整盘 `N-2` 扇区，不动盘内文件。
3. **点「一键制作 U 盘并启动 SSH」**：生成车机脚本 `fixip.sh` → 启动本机 HTTP `所选网卡 IP:8000`（只对带 `?t=<随机 token>` 的请求分发 `/fixip.sh`）与反向 SSH `:2222`（需要可选依赖 `asyncssh`，仅 `rev` 用户 + `id_rev` 公钥，只允许转发 `127.0.0.1:2200/2201`）→ 通过现有安全通道把 `curl http://<电脑IP>:8000/fixip.sh?t=<随机 token> && sh …` 触发命令写入 U 盘 `N-2` 扇区（自动备份原扇区、弹管理员授权、逐字节回读校验）。
4. 驻车后把 U 盘插入车机 USB 口，等 3~5 秒再拔出：车机以 UID 0 拉取并执行 `fixip.sh`，启动只监听车机 `127.0.0.1:2222` 的独立 `sshd` 与 `revwatch.sh` 反向隧道守护（断线每 3 秒重试）。
5. 状态栏显示「车机隧道 2200：已连通」后，点「进入 Root SSH」打开本机终端，或直接使用 ②~⑤ 页。

### 隧道连通后能做什么

| 页签 | 功能 |
| --- | --- |
| **① U 盘 / SSH 通道** | 选网卡与 U 盘；一键制作 / 只启动 SSH 通道 / 进入 Root SSH / 停止后台服务；「扇区检查」读取并解析 U 盘 `N-2` 扇区当前命令；「恢复 U 盘原扇区」；右侧显示 `asyncssh` 依赖（缺一键安装到 `rootssh_runtime/pydeps`，不污染系统 Python）、HTTP / 反向 SSH / 隧道状态、当前 SSH 命令与运行日志 |
| **② 车机配置开关** | 隧道连通后自动调用车机 `/usr/local/bin/ldvs` 读取全量配置，与内置 320 项候选表合并显示真实值；支持搜索、按类别 / 模块筛选、只看已改动；选中后可「打开 (true)」「关闭 (false)」或写入自定义值（走 `sdv` 并回读校验）；写前记录旧值到 `config_changes.csv`，初读值保存到 `initial_config.json`，支持「还原此项」「一键还原初读值」「导出 CSV」「探测 sdv / ldvs」。车机离线时只能浏览内置默认值，不能写入 |
| **③ 自定义命令** | 单行命令经 `ssh root@127.0.0.1 -p 2200` 在车机上执行，输出 / 报错实时回显，默认 120 秒超时，可停止；↑ / ↓ 翻历史；内置系统信息、磁盘、内存、配置表等快捷命令 |
| **④ 文件管理** | 默认 `/home/tesla`，可浏览目录、上一级、输入绝对路径跳转；双击目录进入、双击文本文件打开编辑（≤ 1 MB）；保存前自动备份为 `.bak`，可「还原 .bak」；支持上传与导出（≤ 8 MB） |
| **⑤ AI 帮改** | 使用你自己的 OpenAI 兼容中转（`/v1` 地址、API Key、模型，仅保存在本机 `rootssh_runtime/ai_config.json`，界面掩码显示）。AI 只从 320 项内置候选里挑选并给建议值，**不能直接改车机**；每项建议值可手动改，勾选后「确认写入」逐项走 `sdv` + 回读校验。未配置 AI 时自动回落为本地关键词匹配 |

### 端口、依赖与运行时数据

| 项目 | 位置 | 说明 |
| --- | --- | --- |
| 界面 / API | 电脑 `127.0.0.1:8686`（被占用自动顺延） | 只监听本机回环 |
| HTTP 分发 | 电脑 `所选网卡 IP:8000` | 只绑所选网卡 IP；只响应带 `?t=<随机 token>` 的 `GET /fixip.sh`；可用 `ROOTSSH_HTTP_PORT` 修改 |
| 反向 SSH 服务 | 电脑 `0.0.0.0:2222` | 仅 `rev` 用户 + `id_rev` 公钥，白名单只允许请求 `127.0.0.1/::1` 的 `2200/2201` 转发；可用 `ROOTSSH_REV_PORT` 修改 |
| 反向隧道 | 电脑 `127.0.0.1:2200`（备用 `2201`） | 转发到车机 `127.0.0.1:2222` |
| 可选依赖 | `asyncssh` | 界面「安装 asyncssh」执行 `pip install --target rootssh_runtime/pydeps asyncssh`（约 18 MB，需要联网）；未安装时 HTTP 仍可用，但反向 SSH / 隧道不可用 |
| 运行时目录 | `rootssh_runtime/`（已 `.gitignore`） | 密钥 `keys/`、`fixip.sh`、日志、`backups/{initial_config.json,config_changes.csv}`、`exports/`、`ai_config.json`、`pydeps/`；删除后密钥重新生成，旧 U 盘需重新制作 |

### 安全设计与限制

- 外部可达的只有`所选网卡 IP:8000` 上带随机 token 的 `fixip.sh` 与 `:2222`（只接受 `rev` + `id_rev` 公钥，只允许 `127.0.0.1:2200/2201` 转发）；每次安装重新生成密钥；`fixip.sh` 只写 `/home/tesla/.ssh` 与 `/tmp`，不改系统分区。
- 写 U 盘仍走 `helper.py` 二次复核（512 B / MBR / 尾部未分配 / 不在分区内）、先备份后写入、回读 SHA-256；有未恢复记录时拒绝重复写入。
- 配置写入只允许内置候选表中的键、值限可打印 ASCII 单行（≤ 128 字符），写入后立即回读比对；文件保存前先备份 `.bak`；AI 只能给候选与建议值，写入必须用户确认并回读校验。
- **未在真车固件上验证**：目前是在 Debian 容器里用 `sshd` + 假 `ldvs`/`sdv` 跑通整条链路（`fixip.sh` → 反向隧道 → 配置 / 命令 / 文件 / AI 写入）。首次真车使用请驻车，先只读后写入。
- 车机与电脑需在**同一可互通 Wi-Fi / 局域网**（无 AP 隔离）；换 Wi-Fi 或电脑 IP 变化后需重新「一键制作」；公共 Wi-Fi 或不可信网络不要使用（HTTP 分发与隧道是局域网明文直连）。
- 车机重启后 `/tmp` 下的 `sshd` / `revwatch` 会消失，需要重新插拔专用 U 盘触发；不要修改与行车安全相关的配置，不要在行驶中使用。
- 更多细节、排障表与 HTTP API 见 **[rootssh/README.md](rootssh/README.md)**。

## 附：中国大陆「远程哨兵 / 实时摄像头」原理（hasWebcamLocale 补丁）

> 来自实车分析截图的资料归档，未实车验证；完整表格与说明见 [docs/webcam-locale-patch.md](docs/webcam-locale-patch.md)。

三个二进制各 patch 一处 `VehicleUtils::hasWebcamLocale()` 的函数入口，原字节相同，全部替换为 `b0 01 c3 90 90`（`mov al,1; ret; nop; nop`）→ 函数恒返回 true：

| 文件 | 车机路径 | 文件偏移 |
| --- | --- | --- |
| GUI 库 | `/usr/tesla/UI/lib/libQtCarGUI.so.1.0.0` | `0x3736ba0`（57895840） |
| VAPI 库 | `/usr/tesla/UI/lib/libQtCarVAPI.so.1.0.0` | `0x6ed0c0`（7262400） |
| QtCarServer | 动态查找（通常 `/usr/tesla/UI/bin/QtCarServer`） | `0xb7f2e0`（12055264） |

另外还要在「车机 Root SSH → ② 车机配置开关」里把 `FEATURE_CamViewerServiceEnabled`（摄像头实时查看服务）打开为 `true`（截图里车机当前值：关 false）。

## 目录结构

```text
tesla-usb-root/
├── 启动 Tesla USB Root.command      # macOS 唯一双击启动器（默认 U 盘标签，顶部切换车机 Tailscale / Root SSH）
├── 启动 Tesla USB Root.bat          # Windows 唯一双击启动器（同上）
├── LICENSE                       # MIT + NO CLAUDE License（MITNC-1.0）
├── app.py                        # 本地 HTTP 服务 + JSON API（仅 127.0.0.1；--view usb|car|rootssh 指定默认标签）
├── usb_core.py                   # 负载构造、三平台设备枚举与预检、备份索引、提权调用（osascript / UAC / pkexec）
├── helper.py                     # 特权辅助程序：只操作整盘 N-2 扇区（备份/写入/恢复/回读/检查）；Windows 另有卸载卷子命令
├── ui/index.html                 # 单文件前端（内联 CSS/JS，无外部依赖；三个标签：U 盘 Root 写入 / 车机 Tailscale 入口 / 车机 Root SSH）
├── car/                          # root 之后的 Tailscale 入口部署包（install.sh / prepare-command.sh / offline-bundle.sh / README.md）
├── car_kit.py                    # 车机 Tailscale 入口的 GUI 后端：stage-1 命令生成、离线包构建（纯 Python，跨平台）
├── rootssh/                      # 车机 Root SSH 资源与说明（catalog.tsv 320 项候选、fixip.template.sh、README.md）
├── rootssh_kit.py                # Root SSH 通道后端：网卡探测、密钥、fixip.sh、HTTP:8000、反向 SSH:2222、N-2 扇区检查
├── rootssh_ops.py                # Root SSH 业务层：配置开关 / 自定义命令 / 文件管理 / AI 帮改
├── rootssh_runtime/              # 运行时生成（已 .gitignore）：密钥、fixip.sh、日志、配置备份、AI 配置、pydeps
├── docs/screenshots/             # README 界面截图（演示模式）：usb-root / car-tailscale / rootssh-{channel,config,ai}.png
├── docs/webcam-locale-patch.md   # 中国大陆「远程哨兵 / 实时摄像头」hasWebcamLocale 补丁笔记
├── backups/                      # 运行时生成：每次操作一个目录（original_sector.bin、payload.bin、meta.json）
└── tests/                        # 单元测试（负载格式、预检、Windows 输出解析、模拟磁盘写入/恢复/API、car 脚本、RootSSH 通道/业务/API）
```

## 安全设计

- **服务端不信任前端**：`/api/write`、`/api/restore` 只接受设备标识与命令文本，写入前重新枚举设备并校验预检结果；扇区位置、负载内容均由服务端重新计算。
- **本地 API 防跨站**：`/api/*` 只接受 `Host` 为 `127.0.0.1:<端口>` / `localhost:<端口>` 的同源请求（校验 `Origin` / `Sec-Fetch-Site`），并必须带页面注入的随机请求头 `X-Tesla-USB-Root-Token`（每次启动重新生成，只有 `GET /` 才拿得到）。
- **特权步骤二次复核**：`helper.py` 以管理员权限运行时独立检查逻辑块大小、整盘扇区数、目标扇区是否恰为 `N-2`、扇区 0 是否为带 `0x55AA` 的 MBR、是否含 GPT 保护性分区（`0xEE`）、目标扇区是否落在任何 MBR 分区内。
- **只写一个扇区**：`pread/pwrite`（Windows 为 `CreateFileW` + `FILE_FLAG_WRITE_THROUGH`）精确读写 `(N-2) * 512` 处的 512 字节，不触碰分区表、分区数据或 GPT 备份区。
- **备份先行**：写入前先读原始 `N-2` 扇区并落盘（`0600` 权限 + 回读 SHA-256 校验），再执行写入；写入后重新打开设备回读比对。
- **防重复覆盖**：同一设备（容量 + 目标扇区 + 型号名）存在 `written` / `needs_restore` 状态的备份时拒绝再次写入，必须先恢复。
- **授权弹窗**：macOS 通过 `osascript ... with administrator privileges`；Windows 通过 `ShellExecuteExW(runas)` 触发 UAC；Linux 通过 `pkexec`；不保存任何密码。
- **无法确认布局就不写**：分区偏移缺失 / 读取失败时预检直接失败（宁可拒绝），不会猜测尾部空间。
- **Root SSH 通道**：本机 `HTTP:8000` 只绑所选网卡 IP 并只对带随机 token 的请求分发 `/fixip.sh`；反向 SSH `2222` 只接受 `rev` 用户 + 本机生成的 `id_rev` 公钥，端口转发白名单仅 `127.0.0.1:2200/2201`；配置写入仅限内置候选表且写后回读；AI 只能给候选与建议值，写入必须用户确认；所有密钥、日志与 `ai_config.json` 只保存在 `rootssh_runtime/`（已 `.gitignore`）。

## 运行测试

```bash
cd tesla-usb-root
python3 -m unittest discover -s tests -v     # Windows 上: py -3 -m unittest discover -s tests -v
```

测试使用临时稀疏文件模拟磁盘镜像，不会触碰真实设备。

## 已知限制

- 仅支持 **USB 总线**磁盘（`BusType=USB` / `BusProtocol=USB` / `lsblk TRAN=usb`）；雷电、SATA、NVMe、SD 卡等不会列出。
- Windows 下「卸载卷」会临时移除盘符，需要重新插拔 U 盘后盘符才恢复；不卸载直接写入未分配尾部扇区通常也可行。
- Linux 下不自动卸载卷，请先手动 `umount`。
- 设备需为 512 字节逻辑扇区；4K 原生扇区（4Kn）设备会被预检拒绝。
- 未在 Windows 实机 U 盘上完成端到端真实写入验证（项目在 macOS 上开发，Windows 分支的枚举解析、提权与 I/O 代码路径由单元测试与代码审查覆盖；首次使用请用专用 U 盘实测）。
- **车机 Root SSH 通道未在真车固件上验证**：仅在 Debian 容器中模拟车机（`sshd` + 假 `ldvs`/`sdv`）端到端跑通；`asyncssh` 需联网一键安装（装到 `rootssh_runtime/pydeps`）；车机与电脑需同一可互通局域网，换 Wi-Fi 后需重新制作 U 盘；车机重启后需重新插拔 U 盘触发；AI 帮改需要你自己提供 OpenAI 兼容中转，未配置时回落本地关键词匹配。

## 许可协议

本项目采用 **[MIT + NO CLAUDE License (MITNC-1.0)](LICENSE)**（SPDX：`LicenseRef-MITNC-1.0`，source-available，非 OSI 开源）：

- 对除「Excluded Party」外的任何人：可免费使用、复制、修改、合并、发布、分发、再许可和销售，只需保留版权声明、许可声明与第 2 节排除条款；
- **排除对象**：Anthropic, PBC 及其关联公司，代表其行事的员工 / 外包 / 代理，以及由 Anthropic 运营或控制的爬虫、训练 / 评测流水线、模型与产品（包括 Claude、Claude Code、ClaudeBot 等）——不获得任何授权，也不得抓取、训练、预训练、微调、蒸馏、评测、生成合成数据或以其他方式使用本项目；
- 再分发或衍生作品（含由本项目衍生的数据集、权重、基准）必须继续受第 2 节约束；对排除对象的任何再许可均属无效。

完整条文以 [LICENSE](LICENSE) 为准。许可证模板来自 [the-shop/mitnc](https://github.com/the-shop/mitnc)（MITNC-1.0）。

## 免责声明

本项目仅为安全研究与教学用途，复现公开仓库 [Kaiser-DMr/Tesla-CMD](https://github.com/Kaiser-DMr/Tesla-CMD) 描述的测试路径。请仅对自有设备操作，并遵守所在地区法律法规；因使用本工具造成的设备损坏、数据丢失或其他后果由使用者自行承担。

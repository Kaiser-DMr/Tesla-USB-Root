# 中国大陆「远程哨兵 / 实时摄像头」原理笔记：hasWebcamLocale 补丁

> 来源：用户 2026-12-26 提供的实车分析截图，已按原文提取整理。本文只做资料归档，未在本项目内实车验证。
> 截图展示的是「1. 核心」部分；原文提到改动分两部分，第二部分截图未给出。

## 一句话

三个二进制各 patch 一处 `VehicleUtils::hasWebcamLocale()` 的函数入口，原字节相同，全部替换为
`b0 01 c3 90 90`（`mov al,1; ret; nop; nop`），让这个 locale 门恒返回 `true`。

## 补丁表

| 文件 | 车机路径 | 文件偏移 | 函数 |
| --- | --- | --- | --- |
| GUI 库 | `/usr/tesla/UI/lib/libQtCarGUI.so.1.0.0` | `0x3736ba0`（57895840） | `VehicleUtils::hasWebcamLocale()` |
| VAPI 库 | `/usr/tesla/UI/lib/libQtCarVAPI.so.1.0.0` | `0x6ed0c0`（7262400） | `VehicleUtils::hasWebcamLocale()` |
| QtCarServer | 动态查找（通常 `/usr/tesla/UI/bin/QtCarServer`） | `0xb7f2e0`（12055264） | 同一函数的 Server 副本 |

## 替换字节

原文：三个文件各改一处函数入口，原字节相同，全部替换为

```text
b0 01 c3 90 90  →  mov al, 1 ; ret ; nop ; nop
```

即函数恒返回 true（截图未给出原字节的具体值，实操前先用反汇编确认）。

## 怎么理解

- `VehicleUtils::hasWebcamLocale()` 是车机上按 locale（地区）判断「是否允许摄像头」的函数；中国大陆地区它返回
  false，所以「远程哨兵 / 实时摄像头远程查看」入口不开放。
- 把三个二进制的函数入口都改成恒返回 true，等于把 locale 这道门去掉。
- `QtCarServer` 的路径需要动态查找（通常 `/usr/tesla/UI/bin/QtCarServer`），它里面是「同一函数的 Server 副本」，
  也要一起改。

## 本项目里可搭配的配置候选（`rootssh/catalog.tsv`）

这些是配置开关（经 `ldvs`/`sdv` 读写），不是上述二进制补丁的替代；是否相关以实车为准：

- `FEATURE_CamViewerServiceEnabled` — 摄像头实时查看服务（默认 false）
- `FEATURE_webcamEnabled` — 车内摄像头（默认 true）
- `FEATURE_SentryMode` — 哨兵模式（默认 true）
- `FEATURE_cameraEnabled` — 摄像头（默认 true）

## 操作提醒（未验证，风险自担）

- 文件偏移只对同一版本车机库有效（截图未给出版本/哈希）；改前先 `sha256sum`、反汇编确认目标函数和原字节，先备份（`.bak`）。
- 仅限自有车辆 / 授权安全研究；改坏系统库可能影响车机 UI，先确认恢复手段。改完若未生效，回滚 `.bak`。

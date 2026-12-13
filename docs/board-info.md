# 已连接开发板信息（ESP32-C3 / XiaoZhi）

> 记录时间：2026-12-12
> 用途：记录当前通过 USB 连接的开发板硬件、USB 接口与固件信息，便于后续开发、烧录和排查问题。

## 1. 结论

当前 USB 连接的是 **虾哥 Xmini-C3（固件板型 `XminiC3Board`）**，一块基于 ESP32-C3、16MB Flash 的小智 AI 语音助手开发板。

- 芯片为 **ESP32-C3 (QFN32) rev v0.4**，单核 160MHz，支持 Wi-Fi / Bluetooth 5 (LE)
- 屏幕为 **0.96 英寸单色 OLED**，分辨率 **128×64**，驱动 **SSD1306**，I2C 接口（地址 `0x3C`），无触摸
- 音频为 **ES8311 编解码器 + NS4150B 功放**，支持麦克风输入和喇叭输出
- 板载固件工程名为 `xiaozhi`，版本 **2.2.4**（ESP-IDF v5.5.4）
- 使用 **原生 USB-Serial/JTAG**，没有 CH340 / CP210x 等 USB 转串口芯片
- 在 Windows 上枚举为 `USB 串行设备 (COM13)`
- 固件中确认了 `XminiC3Board`、`DISPLAY_WIDTH=128`、`DISPLAY_HEIGHT=64`，与官方 Xmini-C3 默认配置一致

> 更完整的硬件规格、引脚、屏幕/音频驱动链路和版本兼容说明见 [Xmini-C3 硬件与驱动开发资料](Xmini-C3_硬件与驱动开发资料.md)。

> 若实物屏幕的可视区域明显更大，可能是 1.3 英寸 128×64 兼容屏或不同批次；0.96 英寸屏有效显示区约 21.7×10.9mm，1.3 英寸屏约 29.4×14.7mm，可据此实测区分。

## 2. 硬件信息

| 项目 | 值 |
| --- | --- |
| 板型 | 虾哥 Xmini-C3（原版，非 V3 / 4G） |
| 芯片型号 | ESP32-C3 (QFN32) |
| 芯片版本 | revision v0.4 |
| 核心 | 单核，160 MHz |
| 晶振 | 40 MHz |
| 无线 | Wi-Fi + Bluetooth 5 (LE) |
| Flash 容量 | 16 MB |
| Flash Manufacturer / Device | `0x68` / `0x4018` |
| MAC 地址 | `D4:05:92:8D:3C:D0` |
| 屏幕 | 0.96 英寸单色 OLED，128×64，SSD1306，I2C `0x3C`，无触摸 |
| 屏幕有效显示区 | 约 21.7 × 10.9 mm（模块典型尺寸约 27 × 27 mm） |
| 音频编解码 | ES8311（I2C 地址 `0x18`） |
| 功放 | NS4150B |
| 音频通道 | 麦克风输入 + 喇叭输出 |
| 电源管理 | LGS4056 单节锂电池充电 |
| 天线 | 陶瓷天线 |
| USB 模式 | USB-Serial/JTAG（芯片原生 USB） |

## 3. USB 接口信息

| 项目 | 值 |
| --- | --- |
| USB VID | `0x303A`（Espressif Systems） |
| USB PID | `0x1001`（USB JTAG/serial debug unit） |
| USB 版本 | REV 0101 |
| 设备类型 | USB Composite Device |
| 串口 | `COM13`（USB 串行设备） |
| 调试接口 | USB JTAG/serial debug unit |
| 驱动 | Windows 自带 `usbser.sys`，无需额外安装 |

设备管理器中的相关条目：

```text
USB 串行设备 (COM13)                  USB\VID_303A&PID_1001&MI_00
USB JTAG/serial debug unit            USB\VID_303A&PID_1001&MI_02
USB Composite Device                  USB\VID_303A&PID_1001
```

## 4. 固件信息

### 4.1 应用描述（App Descriptor）

| 项目 | 值 |
| --- | --- |
| 工程名 | `xiaozhi` |
| 版本 | `2.2.4` |
| 构建时间 | 2026-04-08 19:35:23 |
| ESP-IDF 版本 | v5.5.4 |
| 当前启动分区 | `ota_0`（otadata 序号 = 1） |
| `ota_1` 分区 | 空（未写入有效固件） |

### 4.2 分区表

| 分区名 | 类型 | 子类型 | 起始地址 | 大小 |
| --- | --- | --- | --- | --- |
| `nvs` | data | nvs | `0x009000` | 16 KB |
| `otadata` | data | ota | `0x00D000` | 8 KB |
| `phy_init` | data | phy | `0x00F000` | 4 KB |
| `ota_0` | app | ota_0 | `0x020000` | 3008 KB |
| `ota_1` | app | ota_1 | `0x310000` | 3008 KB |
| `assets` | data | 0x82 | `0x600000` | 2 MB |

说明：

- 采用双 OTA 分区布局，当前从 `ota_0` 启动
- `assets` 分区用于存放语音/界面等资源文件
- 分区总占用约 8MB，16MB Flash 后段仍有约 8MB 未分配空间

### 4.3 固件备份

已于 2026-12-12 完成整片 16MB Flash 备份（含 bootloader、分区表、NVS、应用固件与 assets），详见 [`../firmware-backup/README.md`](../firmware-backup/README.md)。

## 5. 检测过程

### 5.1 枚举 USB 设备

```powershell
Get-PnpDevice -PresentOnly |
  Where-Object { $_.InstanceId -like 'USB\VID_303A*' } |
  Select-Object Status, Class, FriendlyName, InstanceId |
  Format-Table -AutoSize
```

结果中找到：

```text
USB 串行设备 (COM13)          USB\VID_303A&PID_1001&MI_00
USB JTAG/serial debug unit    USB\VID_303A&PID_1001&MI_02
USB Composite Device          USB\VID_303A&PID_1001\D4:05:92:8D:3C:D0
```

VID `0x303A` 为乐鑫（Espressif）的 USB 厂商号，PID `0x1001` 对应芯片原生 USB-Serial/JTAG。

### 5.2 读取芯片与 Flash 信息

```powershell
esptool --port COM13 flash-id
```

关键输出：

```text
Detecting chip type... ESP32-C3
Chip type:          ESP32-C3 (QFN32) (revision v0.4)
Features:           Wi-Fi, BT 5 (LE), Single Core, 160MHz
Crystal frequency:  40MHz
USB mode:           USB-Serial/JTAG
MAC:                d4:05:92:8d:3c:d0
Detected flash size: 16MB
```

### 5.3 读取分区表与固件描述

```powershell
esptool --port COM13 read-flash 0x8000 0xC00 part.bin
esptool --port COM13 read-flash 0x20000 0x100 app0.bin
esptool --port COM13 read-flash 0x310000 0x100 app1.bin
esptool --port COM13 read-flash 0xD000 0x2000 otadata.bin
```

解析 `part.bin` 得到分区表；解析 `app0.bin` 偏移 `0x20` 处的应用描述，得到工程名、版本号和 IDF 版本；解析 `otadata.bin` 确定当前启动分区为 `ota_0`。

读取完成后执行一次硬复位，让板子恢复正常运行：

```powershell
esptool --port COM13 --after hard-reset chip-id
```

## 6. 复现与排查提示

1. **确认线缆**：使用支持数据传输的 USB-C 线；仅充电线不会出现 COM 口。
2. **确认端口**：运行 `esptool --port COM13 flash-id` 前，先在设备管理器中确认实际 COM 号。
3. **进入下载模式**：若无法自动复位进入下载模式，可按住 `BOOT` 键再点按 `RST` 键后松开。
4. **原生 USB 特性**：ESP32-C3 的 USB-Serial/JTAG 在固件未启动或进入下载模式时仍会枚举；若固件关闭了 USB CDC，串口可能只出现在下载模式。
5. **读取固件是只读操作**，不会破坏板内程序；但仍建议在读取后执行硬复位。

## 7. 常见 USB VID 对照（供识别参考）

| VID | 厂商 | 常见用途 |
| --- | --- | --- |
| `0x303A` | Espressif | ESP32-S2/S3/C3/C6 等原生 USB |
| `0x1A86` | 沁恒（WCH） | CH340 / CH341 / CH343 |
| `0x10C4` | Silicon Labs | CP2102 / CP2104 |
| `0x0403` | FTDI | FT232 / FT2232 |

---

*本文档由设备枚举与 esptool 读取结果整理而成；具体商品板型请以板子丝印或实物为准。*

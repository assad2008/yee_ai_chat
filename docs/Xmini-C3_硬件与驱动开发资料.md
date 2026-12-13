# Xmini-C3 硬件与驱动开发资料

> 整理日期：2026-12-12
> 适用对象：当前 USB 连接的 **虾哥 Xmini-C3 原版（Wi-Fi / ESP32-C3）**
> 当前固件：`xiaozhi 2.2.4`（ESP-IDF v5.5.4），板型类 `XminiC3Board`
> 说明：本文根据虾哥开源硬件、小智官方文档和 `78/xiaozhi-esp32` 源码整理，重点放在屏幕、麦克风、喇叭及其驱动链路上。**Xmini-C3 原版、V3、4G 版的引脚不同，固件不能混烧。**

---

## 1. 资料入口

| 资料 | 链接 | 用途 |
| --- | --- | --- |
| 小智官方文档（Xmini-C3 使用说明） | <https://xiaozhi.me/xz-docs/docs/dev-boards/xmini-c3-dev-board-for-xiaozhi-ai> | 硬件配置、配网、烧录、激活 |
| 小智新版文档（Xmini-C3 / V3 / 4G） | <https://docs.xiaozhi.me/zh/hardware/boards/xmini-c3.html> | 版本区分、烧录注意事项 |
| 虾哥开源硬件（立创开源硬件平台） | <https://oshwhub.com/tenclass01/xmini_c3> | 原理图/PCB 工程入口、BOM、版本更新说明 |
| 小智社区开源硬件目录 | <https://docs.xiaozhi.me/zh/community/open-hardware.html> | 确认原始开源项目入口 |
| 飞书使用文档 | <https://my.feishu.cn/wiki/Jf7RwvQfQiFNT7k1eIbc00Runlc> | 配网、烧录、编译图文教程 |
| 固件源码仓库 | <https://github.com/78/xiaozhi-esp32> | 板级驱动、音频/显示框架 |
| 固件发布页 | <https://github.com/78/xiaozhi-esp32/releases> | 下载 `xmini-c3` / `xmini-c3-v3` 固件 |
| 本机固件备份说明 | [firmware-backup/README.md](../firmware-backup/README.md) | 当前板子的 16MB 整片备份与恢复 |

> 开源硬件页面的简介、BOM 和版本更新说明是判断硬件修订的重要依据；固件源码里的 `config.h` 是判断引脚的最直接依据。
>
> 立创开源工程需在立创 EDA 中打开设计图查看原理图/PCB；页面附件区不一定提供独立 PDF。

---

## 2. 板卡概览

### 2.1 基本规格

| 项目 | 规格 |
| --- | --- |
| 板型 | 虾哥 Xmini-C3（原版 Wi-Fi） |
| 主控 | ESP32-C3 QFN-32-EP，单核 RISC-V，最高 160MHz |
| 无线 | Wi-Fi 2.4GHz + Bluetooth 5 (LE) |
| Flash | 16MB NOR Flash |
| 屏幕 | 0.96 英寸单色/双色 OLED，128×64，SSD1306，I2C |
| 音频 Codec | ES8311，单声道 ADC + DAC |
| 功放 | NS4150B，3W 级单声道 D 类功放 |
| 麦克风 | ZTS6216 模拟 MEMS 麦克风（开源硬件页标注） |
| 喇叭接口 | 1.25mm 插座，官方默认 3514 8Ω 2W；开源页推荐 1435 8Ω，可换 3–5W |
| 充电 | LGS4056 单节锂电池线性充电 |
| 电池 | 602030 300mAh，1.25mm 接口；原版不支持电量检测 |
| 指示灯 | 1 颗 WS2812 RGB 灯，GPIO2 |
| 按键 | BOOT 键，GPIO9，低电平有效 |
| USB | ESP32-C3 原生 USB-Serial/JTAG（无 CH340/CP210x） |
| 天线 | 陶瓷天线 |
| 板卡尺寸 | 36 × 36 mm（开源硬件页标注） |
| 扩展接口 | 6Pin：U0TXD、U0RXD、VSYS、GND、3V3、GND |

> 板型由固件配置识别；若为社区复刻/重绘板，器件型号和引脚可能不同，以实物丝印和原理图为最终依据。

### 2.2 硬件版本

开源硬件页当前有原版、V3、4G 等衍生版本。**它们不是同一块板，固件和引脚都不同。**

| 版本 | 固件名 / 源码目录（v2.6.0） | 主要差异 |
| --- | --- | --- |
| 原版 C3 Wi-Fi | `xmini-c3` / `main/boards/xmini/c3` | ES8311 + SSD1306，I2C 在 GPIO3/4，PA 在 GPIO11，LGS4056，无电量检测 |
| C3 V3 | `xmini-c3-v3` / `main/boards/xmini/c3-v3` | I2C 改到 GPIO0/1，I2S 和 PA 引脚整体调整，增加电池检测，硬件修正 |
| C3 4G | `xmini-c3-4g` / `main/boards/xmini/c3-4g` | 增加蜂窝模组、SIM、供电与网络配置 |

原版与 V3 的引脚差异：

| 功能 | 原版 | V3 |
| --- | --- | --- |
| Codec I2C SDA | GPIO3 | GPIO0 |
| Codec I2C SCL | GPIO4 | GPIO1 |
| I2S MCLK | GPIO10 | GPIO8 |
| I2S BCLK | GPIO8 | GPIO7 |
| I2S WS / LRCK | GPIO6 | GPIO5 |
| I2S DOUT（ESP→Codec） | GPIO5 | GPIO4 |
| I2S DIN（Codec→ESP） | GPIO7 | GPIO6 |
| PA 使能 | GPIO11 | GPIO10 |
| 电池检测 | 无 | ADC1_CH3 + 充电状态 GPIO12 |
| 充电 IC | LGS4056 | 资料标注为 TP4057（以 V3 原理图为准） |

开源硬件页记录的 V3 硬件修订（摘录）：

| 修订 | 主要内容 |
| --- | --- |
| V3.0 | 增加 100nF 电容修复 MIC 噪声、MIC 移到中间附近；去掉 Codec GND 隔离；去掉电源切换电路；RGB 灯移到中间；更换低静态电流 LDO；增加电池反接保护和电量检测；调整天线净空 |
| V3.2 | 使用 VBAT 修正 CHRG 默认电位；LED 电阻改为 10K；加入简单电源切换电路；增加 C3 散热孔与电磁屏蔽过孔 |

> V3.2 是 V3 系列内部的硬件修订，不是原版；固件仍使用 `xmini-c3-v3`。

### 2.3 版本兼容性警告（重要）

原版固件在 `XminiC3Board` 构造函数最后执行：

```cpp
esp_efuse_write_field_bit(ESP_EFUSE_VDD_SPI_AS_GPIO);
```

作用是把 ESP32-C3 的 `VDD_SPI` 引脚当普通 GPIO 使用，从而让 **GPIO11 作为 NS4150B 的 PA 使能**。

注意：

1. 这是 **一次性 eFuse 操作**，烧写后不可逆。
2. 当前板子运行原版固件，说明该位已经烧写。
3. **不要把原版 `xmini-c3` 固件烧到 V3 或其他 C3 板**，否则可能改变 VDD_SPI 状态，导致 Flash 供电异常。
4. 同理，V3 板也不要烧原版固件；V3 必须使用 `xmini-c3-v3`。
5. 源码把 eFuse 操作放在初始化流程最后，是为了在 Codec I2C 探测失败时提前停住，避免错误固件误烧 eFuse。

---

## 3. 引脚与接口（原版）

### 3.1 引脚表

| GPIO | 功能 | 方向 | 说明 |
| --- | --- | --- | --- |
| GPIO2 | WS2812 数据 | 输出 | 1 颗 RGB 灯，GRB 顺序，RMT 10MHz；同时是启动 Strapping 引脚 |
| GPIO3 | I2C SDA | 双向 | ES8311（0x18）与 SSD1306（0x3C）共用；内部上拉 |
| GPIO4 | I2C SCL | 输出 | 与 GPIO3 组成 I2C0 |
| GPIO5 | I2S DOUT | 输出 | ESP32 → ES8311 音频数据 |
| GPIO6 | I2S WS / LRCK | 输出 | 24kHz 帧同步 |
| GPIO7 | I2S DIN | 输入 | ES8311 → ESP32 音频数据 |
| GPIO8 | I2S BCLK / SCLK | 输出 | 位时钟 |
| GPIO9 | BOOT 按键 | 输入 | 低电平有效；下载模式 Strapping 引脚；运行时用于配网/对话/PTT |
| GPIO10 | I2S MCLK | 输出 | 24kHz × 256 = 6.144MHz |
| GPIO11 | NS4150B 使能 | 输出 | 高电平开启 PA；原版通过 eFuse 将 VDD_SPI 复用为 GPIO |
| GPIO18 | USB D- | 双向 | ESP32-C3 原生 USB，固定引脚 |
| GPIO19 | USB D+ | 双向 | ESP32-C3 原生 USB，固定引脚 |
| GPIO20 | UART0 RX | 输入 | 扩展排针 U0RXD |
| GPIO21 | UART0 TX | 输出 | 扩展排针 U0TXD |
| 3V3 | 3.3V 电源 | 电源 | 扩展排针 |
| VSYS | 电池/系统电压 | 电源 | 扩展排针，电压以实测为准 |
| GND | 地 | 电源 | 扩展排针，两路 GND |

### 3.2 I2C 总线

```text
ESP32-C3 I2C0（SDA=GPIO3, SCL=GPIO4）
  ├─ ES8311     地址 0x18   （音频 Codec 控制）
  └─ SSD1306    地址 0x3C   （OLED 控制）
```

- I2C 总线在 `InitializeCodecI2c()` 中创建，启用了芯片内部上拉。
- 屏幕 panel IO 的 SCL 频率为 **400kHz**。
- 上电初始化时会先探测 `0x18`：
  - 探测失败会打印 `Failed to probe I2C bus, please check if you have installed the correct firmware`；
  - 然后进入死循环，不会继续初始化屏幕和按键。
- 因此“串口一直报 I2C 探测失败”通常意味着：固件板型不对、Codec 没焊好/损坏，或 SDA/SCL 有问题。

### 3.3 扩展接口

6Pin 扩展排针：

| 引脚 | 说明 |
| --- | --- |
| U0TXD | GPIO21，可作普通 GPIO 或串口 TX |
| U0RXD | GPIO20，可作普通 GPIO 或串口 RX |
| VSYS | 系统/电池电压 |
| GND | 地 |
| 3V3 | 3.3V |
| GND | 地 |

开源硬件页还提到可外接唤醒模块、4G 模块或触摸板，但需要自行开发对应能力。

---

## 4. 显示子系统（SSD1306 OLED）

### 4.1 硬件规格

| 项目 | 值 |
| --- | --- |
| 尺寸 | 0.96 英寸（对角线） |
| 分辨率 | 128 × 64 |
| 驱动 IC | SSD1306 |
| 颜色 | 单色或双色模块（固件按 1bpp 单色处理） |
| 接口 | I2C，地址 0x3C |
| 复位 | 无独立复位 GPIO，使用面板命令复位 |
| 触摸 | 无 |
| 有效显示区 | 约 21.7 × 10.9mm（模块约 27 × 27mm） |

> 1.3 英寸的 128×64 兼容屏也可能使用 SSD1306/SH1106 驱动，分辨率相同但可视区更大（约 29.4 × 14.7mm）。若换屏后出现偏移，需要按具体面板调整初始化参数或显示偏移。

### 4.2 驱动栈

```text
应用层 / OledDisplay
        │
        ▼
esp_lvgl_port（LVGL 任务）
        │
        ▼
LVGL（主题、字体、表情、字幕）
        │
        ▼
esp_lcd SSD1306 panel driver
        │
        ▼
esp_lcd_panel_io_i2c_v2
        │
        ▼
ESP-IDF I2C Master（I2C0）
```

关键点：

- 使用的是 **ESP-IDF `esp_lcd` 的 SSD1306 panel 驱动**，不是 LVGL 自带的旧 SSD1306 驱动。
- 屏幕和 ES8311 共用 I2C0。
- LVGL 通过 `esp_lvgl_port` 接入，OLED 以 1bpp 单色模式注册。
- 显示缓冲区大小是 `width × height`（128×64 = 8192 像素，1bpp 约 1KB），不开启双缓冲。
- 显示镜像由 `DISPLAY_MIRROR_X` / `DISPLAY_MIRROR_Y` 控制，原版两者都为 `true`。

### 4.3 初始化流程

源码位置：`main/boards/xmini-c3/xmini_c3_board.cc` 的 `InitializeSsd1306Display()`。

1. 创建 I2C panel IO：
   - 设备地址 `0x3C`
   - `control_phase_bytes = 1`
   - `dc_bit_offset = 6`
   - 命令/参数位宽 8
   - `scl_speed_hz = 400kHz`
2. 配置 panel：
   - `reset_gpio_num = -1`
   - `bits_per_pixel = 1`
   - `esp_lcd_panel_ssd1306_config_t.height = 64`
3. 调用 `esp_lcd_new_panel_ssd1306()` 安装驱动。
4. 执行 `esp_lcd_panel_reset()`、`esp_lcd_panel_init()`、`esp_lcd_panel_disp_on_off(true)`。
5. 创建 `OledDisplay(panel_io, panel, 128, 64, true, true)`，注册到 LVGL。
6. 初始化 LVGL port：
   - 任务优先级 1
   - 任务栈 6144
   - 单色、单缓冲、DMA 缓冲

关键代码：

```cpp
esp_lcd_panel_io_i2c_config_t io_config = {
    .dev_addr = 0x3C,
    .control_phase_bytes = 1,
    .dc_bit_offset = 6,
    .lcd_cmd_bits = 8,
    .lcd_param_bits = 8,
    .scl_speed_hz = 400 * 1000,
};

esp_lcd_panel_dev_config_t panel_config = {};
panel_config.reset_gpio_num = -1;
panel_config.bits_per_pixel = 1;

esp_lcd_panel_ssd1306_config_t ssd1306_config = {
    .height = 64,
};
panel_config.vendor_config = &ssd1306_config;

esp_lcd_new_panel_ssd1306(panel_io_, &panel_config, &panel_);
```

### 4.4 显示布局

`OledDisplay` 根据高度选择布局：

- `height == 64`：128×64 布局
  - 顶部 16px 状态栏（网络、静音、电量图标）
  - 中间内容区
  - 左侧 32px 宽表情图标（Font Awesome）
  - 右侧字幕/对话内容，超长时循环滚动
  - 底部低电量提示浮层
- `height == 32`：128×32 布局（另一套左右分栏布局）

原版使用 128×64，字体、图标和主题在 `OledDisplay` 构造时注册，默认深色主题。

### 4.5 屏幕省电

`PowerSaveTimer` 进入省电模式时调用：

```cpp
GetDisplay()->SetPowerSaveMode(true);
```

退出时恢复。OLED 的省电通常通过面板休眠/关闭显示实现，具体由 `Display`/`OledDisplay` 基类实现。

---

## 5. 音频子系统

### 5.1 音频硬件组成

| 器件 | 作用 |
| --- | --- |
| ZTS6216 | 模拟输出 MEMS 麦克风，拾音 |
| ES8311 | 单声道音频 Codec：麦克风 PGA/ADC + DAC/耳机/喇叭输出 |
| NS4150B | 单声道 D 类功放，把 ES8311 的模拟输出放大驱动喇叭 |
| 1.25mm 插座 | 外接喇叭 |

麦克风的主要参数（ZTS6216）：

- 模拟输出、全指向、顶部进音
- 灵敏度约 -38dB
- 信噪比约 65dB
- 工作电压 1.5–3.6V
- 静态电流约 120µA
- 封装约 2.75 × 1.85 × 1.00mm

> 开源硬件页标注为 ZTS6216；不同批次/重绘版可能使用其他 MEMS 麦克风，以实物丝印和原理图为准。

### 5.2 音频数据流

```text
麦克风（ZTS6216）
      │ 模拟信号
      ▼
ES8311 MIC 输入 → PGA → ADC
      │ I2S DIN（GPIO7）
      ▼
ESP32-C3 I2S0 RX
      │
      ▼
音频服务 / 网络上行

网络下行
      │
      ▼
ESP32-C3 I2S0 TX
      │ I2S DOUT（GPIO5）
      ▼
ES8311 DAC → OUTP/OUTN
      │ 模拟信号
      ▼
NS4150B（使能 GPIO11）
      │
      ▼
喇叭（1.25mm 接口）
```

### 5.3 I2S 配置

源码位置：`main/audio/codecs/es8311_audio_codec.cc` 的 `CreateDuplexChannels()`。

| 项目 | 值 |
| --- | --- |
| 控制器 | I2S0 |
| 角色 | Master |
| 模式 | TX + RX 双工 |
| 采样率 | 输入/输出均为 24000Hz |
| 数据位宽 | 16bit |
| 声道 | 单声道数据，Stereo slot 模式，两个 slot 均使能 |
| MCLK | 256 × fs = 6.144MHz |
| DMA | 6 个描述符 × 240 帧 |
| MCLK | GPIO10 |
| BCLK | GPIO8 |
| WS / LRCK | GPIO6 |
| DOUT | GPIO5 |
| DIN | GPIO7 |

代码里的关键约束：

```cpp
assert(input_sample_rate_ == output_sample_rate_);
```

也就是说，当前实现要求输入和输出采样率一致；如果要改采样率，必须同时改输入、输出，并确认 MCLK 倍数和 ES8311 时钟配置。

### 5.4 ES8311 配置

源码位置：`main/audio/codecs/es8311_audio_codec.cc`。

| 项目 | 值 |
| --- | --- |
| I2C 地址 | 0x18 |
| 工作模式 | `ESP_CODEC_DEV_WORK_MODE_BOTH`（ADC + DAC） |
| MCLK | 使用（`use_mclk = true`） |
| 输入增益 | 30dB（`input_gain_ = 30`） |
| 输出音量 | 默认 70（0–100，运行时可调） |
| PA 引脚 | GPIO11 |
| PA 极性 | 高电平有效（`pa_inverted = false`） |
| 硬件增益补偿 | PA 5.0V、Codec DAC 3.3V |
| 输入参考通道 | 无（`input_reference_ = false`） |

驱动框架：

```text
Es8311AudioCodec
  ├─ esp_codec_dev（统一 Codec 设备接口）
  │    ├─ I2S 数据接口
  │    ├─ I2C 控制接口
  │    └─ GPIO 接口
  └─ ES8311 codec driver
```

行为细节：

1. 初始化时创建 I2S TX/RX 双工通道。
2. 通过 `esp_codec_dev_new()` + `esp_codec_dev_open()` 打开 Codec。
3. 设置输入增益 30dB、输出音量。
4. 只有输入或输出被使能时，Codec 设备才保持打开。
5. 只有输出使能时，PA 引脚才拉高；关闭输出时拉低，降低底噪和功耗。
6. 读写接口都是 16bit 单声道采样。

音频对象创建示例：

```cpp
static Es8311AudioCodec audio_codec(
    codec_i2c_bus_, I2C_NUM_0,
    24000, 24000,
    GPIO_NUM_10,  // MCLK
    GPIO_NUM_8,   // BCLK
    GPIO_NUM_6,   // WS
    GPIO_NUM_5,   // DOUT
    GPIO_NUM_7,   // DIN
    GPIO_NUM_11,  // PA
    ES8311_CODEC_DEFAULT_ADDR);
```

### 5.5 麦克风

- 麦克风是 **模拟 MEMS**，不是 I2S 数字麦克风（如 INMP441）。
- 模拟信号进入 ES8311 的 MIC 输入，由 ES8311 内部 PGA 放大后送 ADC。
- 固件把输入增益设为 30dB；如果录音偏小，可在 `Es8311AudioCodec` 中调整 `input_gain_`，或通过 `esp_codec_dev_set_in_gain()` 调整。
- 当前没有独立的 AEC 参考输入通道（`input_reference_ = false`）。如果要做回声消除，需要软件参考信号或额外硬件参考通道。
- V3.0 硬件更新中提到“增加 100nF 电容修复 MIC 噪音 bug，MIC 移动到中间附近”；如果原版板子有麦克风噪声，需要结合具体硬件修订排查。

### 5.6 喇叭与功放

- NS4150B 是 **无滤波器、低 EMI 的单声道 D 类功放**，5V/4Ω 下可输出约 2.8–3W。
- 板上通过 1.25mm 插座连接喇叭，官方默认 3514 8Ω 2W，开源页推荐 1435 8Ω，可换 3–5W 腔体喇叭。
- PA 使能由 GPIO11 控制，高电平开、低电平关。
- 如果 Codec 初始化正常但没有声音，优先检查：
  1. GPIO11 是否被正确拉高；
  2. 原版 eFuse 是否已正确烧写（VDD_SPI 复用为 GPIO）；
  3. 喇叭和 1.25mm 插座是否接触良好；
  4. 输出音量是否为 0；
  5. 是否误烧了 V3 或其他板型固件。
- 更换喇叭时注意阻抗和功率：8Ω 是推荐值；4Ω 会增加电流和发热，需确认功放供电和散热。

### 5.7 音频调试建议

1. 先看串口日志是否有 `Es8311AudioCodec initialized`。
2. 确认 I2C 探测 `0x18` 成功，否则会停在错误循环。
3. 用 `idf.py monitor` 观察 I2S/Codec 初始化日志。
4. 测试顺序：先测试喇叭播放提示音，再测试麦克风录音。
5. 如果只有麦克风异常，检查 MIC 焊接、PGA 增益和 V3 的 MIC 噪声修正。
6. 如果只有喇叭异常，检查 PA 使能、喇叭阻抗和供电。

---

## 6. 电源、LED、按键与 USB

### 6.1 电源与充电

| 项目 | 说明 |
| --- | --- |
| 充电 IC | LGS4056（原版），单节锂电池线性充电 |
| 电池 | 602030 300mAh，1.25mm 接口 |
| 电量检测 | 原版不支持；V3 增加 ADC 电池检测 |
| 电源开关 | 板上电源开关，烧录/配网时会用到 |
| 3.3V | 为 ESP32-C3、Codec、OLED 等供电 |
| VSYS | 电池/系统电压，扩展排针引出 |

原版固件没有实现 `GetBatteryLevel()`，所以界面上的电量图标不能作为真实电量依据。V3 源码使用 `AdcBatteryMonitor`（ADC1_CH3，充电状态 GPIO12）实现电量检测。

### 6.2 WS2812 指示灯

- 器件：1 颗 WS2812（GRB 顺序）
- 数据脚：GPIO2
- 驱动：ESP-IDF `led_strip` + RMT，10MHz 分辨率
- 注意：GPIO2 同时是启动 Strapping 引脚，硬件设计已考虑上电状态

固件状态颜色（`SingleLed::OnStateChanged()`）：

| 设备状态 | 颜色/行为 |
| --- | --- |
| 启动中 | 蓝色，100ms 连续闪烁 |
| 配网中 | 蓝色，500ms 连续闪烁 |
| 空闲 | 熄灭 |
| 连接中 | 蓝色常亮 |
| 聆听 / 音频测试 | 红色；检测到语音时更亮 |
| 说话 / 播放 | 绿色常亮 |
| 升级中 | 绿色，100ms 连续闪烁 |
| 激活中 | 绿色，500ms 连续闪烁 |

### 6.3 BOOT 按键

- 引脚：GPIO9，低电平有效
- 启动时按住 BOOT 再上电/复位，可进入下载模式
- 运行中：
  - 启动阶段短按：进入配网
  - 普通待机短按：切换对话状态
  - 启用“按住说话”后：按下开始录音、松开结束
  - 按下时同时唤醒省电定时器

### 6.4 省电策略

源码位置：`main/boards/common/power_save_timer.cc`。

原版创建：

```cpp
power_save_timer_ = new PowerSaveTimer(160, 300);
```

参数含义：

- `160`：省电时 CPU 最大频率 160MHz
- `300`：空闲 300 秒后进入省电模式
- 关闭时间：默认 `-1`，不自动关机

进入省电后：

- 关闭音频输入
- 打开 light sleep
- 调用 `GetDisplay()->SetPowerSaveMode(true)` 让屏幕休眠
- 通过 BOOT 按键唤醒

NVS 中的 `wifi/sleep_mode` 可以禁用省电定时器。

### 6.5 USB

- ESP32-C3 原生 USB-Serial/JTAG，VID `0x303A`，PID `0x1001`
- Windows 使用自带 `usbser.sys`，无需额外驱动
- 当前设备枚举为 `COM13`
- 可用于下载、串口日志、JTAG 调试
- 下载模式：按住 BOOT，再打开电源开关或复位，电脑识别串口后松开

---

## 7. 板级初始化流程

源码位置：`main/boards/xmini-c3/xmini_c3_board.cc`。

```text
XminiC3Board()
  ├─ 1. InitializeCodecI2c()
  │      └─ I2C0：SDA=GPIO3，SCL=GPIO4，内部上拉
  │      └─ 探测 ES8311 0x18；失败则死循环
  ├─ 2. InitializeSsd1306Display()
  │      └─ I2C panel IO 0x3C，400kHz
  │      └─ esp_lcd_new_panel_ssd1306，height=64
  │      └─ reset / init / display on
  │      └─ OledDisplay(128×64, mirror X/Y)
  ├─ 3. InitializeButtons()
  │      └─ BOOT：配网 / 对话 / 按住说话
  ├─ 4. InitializePowerSaveTimer()
  │      └─ PowerSaveTimer(160, 300)
  ├─ 5. InitializeTools()
  │      └─ PressToTalkMcpTool
  └─ 6. esp_efuse_write_field_bit(ESP_EFUSE_VDD_SPI_AS_GPIO)
         └─ 原版专用：让 GPIO11 作为 PA 使能
```

V3 的初始化顺序略有不同：

```text
XminiC3Board()
  ├─ InitializePowerManager()      // ADC 电池检测 + 充电状态
  ├─ InitializePowerSaveTimer()
  ├─ InitializeCodecI2c()          // I2C0：SDA=GPIO0，SCL=GPIO1
  ├─ InitializeSsd1306Display()
  ├─ InitializeButtons()
  └─ InitializeTools()
```

V3 **没有** `VDD_SPI_AS_GPIO` 的 eFuse 操作。

---

## 8. 编译、配置与烧录

### 8.1 开发环境

- ESP-IDF：当前固件基于 **v5.5.4**；源码也支持 v5.3.x 以上
- 目标芯片：`esp32c3`
- Flash 大小：16MB
- 板型：`虾哥 Mini C3 开发板`（源码目录 `main/boards/xmini-c3`；新版为 `main/boards/xmini/c3`）

### 8.2 关键配置

源码位置：`main/boards/xmini-c3/config.h`。

```cpp
#define AUDIO_INPUT_SAMPLE_RATE  24000
#define AUDIO_OUTPUT_SAMPLE_RATE 24000

#define AUDIO_I2S_GPIO_MCLK GPIO_NUM_10
#define AUDIO_I2S_GPIO_WS   GPIO_NUM_6
#define AUDIO_I2S_GPIO_BCLK GPIO_NUM_8
#define AUDIO_I2S_GPIO_DIN  GPIO_NUM_7
#define AUDIO_I2S_GPIO_DOUT GPIO_NUM_5

#define AUDIO_CODEC_PA_PIN       GPIO_NUM_11
#define AUDIO_CODEC_I2C_SDA_PIN  GPIO_NUM_3
#define AUDIO_CODEC_I2C_SCL_PIN  GPIO_NUM_4
#define AUDIO_CODEC_ES8311_ADDR  ES8311_CODEC_DEFAULT_ADDR

#define BUILTIN_LED_GPIO        GPIO_NUM_2
#define BOOT_BUTTON_GPIO        GPIO_NUM_9

#define DISPLAY_WIDTH   128
#define DISPLAY_HEIGHT  64
#define DISPLAY_MIRROR_X true
#define DISPLAY_MIRROR_Y true
```

### 8.3 编译命令

```bash
idf.py set-target esp32c3
idf.py menuconfig
idf.py build
idf.py -p COM13 flash monitor
```

`menuconfig` 中确认：

- `Xiaozhi Assistant` → `Board Type` → 选择 Xmini-C3 / 虾哥 Mini C3
- Flash size 为 16MB
- 分区表使用项目自带的 OTA 布局

### 8.4 烧录

使用 ESP-IDF 或 esptool 均可：

```powershell
# 查看芯片与 Flash
esptool --port COM13 flash-id

# 烧录整片镜像（如果有完整 bin）
esptool --port COM13 write-flash 0x0 firmware.bin

# 读取整片备份
esptool --port COM13 read-flash 0x0 0x1000000 backup.bin
```

下载模式：

1. 关闭电源开关
2. 按住 BOOT
3. 插入 USB 或打开电源开关
4. 电脑识别到串口后松开 BOOT
5. 烧录完成后重新上电

### 8.5 分区布局

当前 16MB Flash 的分区：

| 分区 | 起始地址 | 大小 |
| --- | --- | --- |
| `nvs` | `0x009000` | 16KB |
| `otadata` | `0x00D000` | 8KB |
| `phy_init` | `0x00F000` | 4KB |
| `ota_0` | `0x020000` | 3008KB |
| `ota_1` | `0x310000` | 3008KB |
| `assets` | `0x600000` | 2MB |

支持双 OTA 升级，`assets` 用于存放语音/界面资源。

---

## 9. 常见问题排查

| 现象 | 可能原因 | 排查方法 |
| --- | --- | --- |
| 电脑没有 COM 口 | 线缆不支持数据、电源未开、未进入下载模式 | 换数据线；按住 BOOT 再上电；检查设备管理器 |
| 串口反复打印 I2C 探测失败 | 固件板型不对、ES8311 未焊/损坏、SDA/SCL 异常 | 确认烧的是 `xmini-c3` 原版固件；检查 0x18 器件和走线 |
| 屏幕不亮 | 0x3C 地址不对、排线/焊接、面板类型不符 | 查 I2C 波形；确认 3.3V；确认 SSD1306 兼容 |
| 屏幕显示镜像/偏移 | `DISPLAY_MIRROR_X/Y` 配置、1.3 英寸兼容屏 | 调整 mirror；换屏后按面板改初始化参数 |
| 没有声音 | PA 未使能、eFuse 未烧、喇叭未接、音量为 0 | 测 GPIO11；确认原版固件；检查喇叭和音量 |
| 麦克风录音很小/无声 | MIC 焊接、PGA 增益、Codec 配置 | 检查 ZTS6216；调 `input_gain_`；确认 0x18 通信 |
| 麦克风有噪声 | 硬件修订问题（V3.0 增加 100nF 修正） | 对照硬件版本和原理图；检查电源/地 |
| 电量显示不准/没有 | 原版没有电池 ADC | 原版属正常；V3 才支持电量检测 |
| LED 不亮 | 把 WS2812 当普通 LED、GPIO2 配置错误 | 确认使用 `led_strip`/RMT，而不是 `gpio_set_level` |
| 烧录后无法启动 | Flash 大小/分区表不匹配、板型固件错误 | 确认 16MB、`xmini-c3` 分区表；不要混烧 V3 |
| 误烧 V3 固件到原版 | 引脚和 eFuse 行为不同 | 立即恢复原版 `xmini-c3` 固件；必要时用备份整片恢复 |

---

## 10. 二次开发建议

### 10.1 增加 I2C 外设

- 屏幕和 ES8311 已占用 `0x3C`、`0x18`，新器件需选择其他地址。
- 使用 3.3V 供电，注意总线电容和上拉。
- 可以在 `InitializeCodecI2c()` 之后复用 `codec_i2c_bus_`，或新建 I2C 总线。

### 10.2 更换屏幕

- 128×64、SSD1306、I2C 0x3C 的模块可以直接替换。
- 1.3 英寸 128×64（SH1106 等）通常也能显示，但可能需要设置列偏移（如 2px）或修改初始化命令。
- 128×32 屏幕需要把 `DISPLAY_HEIGHT` 改为 32，`OledDisplay` 会自动选择 128×32 布局。

### 10.3 更换喇叭

- 推荐 8Ω、2W 左右；3–5W 需确认功放供电和散热。
- 1.25mm 接口注意极性。
- 不要在高温/大音量下长时间测试。

### 10.4 修改采样率

- 当前输入=输出=24kHz，代码中有断言。
- 改为 16kHz/48kHz 时，需要同时调整 I2S 配置、MCLK 倍数和 ES8311 时钟，确保 Codec 支持。
- 语音场景建议保持 24kHz，兼顾音质和资源占用。

### 10.5 增加电池检测（原版）

原版硬件没有电池 ADC。若要添加：

1. 在电池电压和 ADC 引脚之间加分压电阻（注意漏电流）。
2. 选择一个空闲 ADC 引脚，避免与 I2S/I2C/PA 冲突。
3. 实现 `GetBatteryLevel()`，参考 V3 的 `AdcBatteryMonitor`。

### 10.6 添加 AEC 参考

当前 `input_reference_ = false`，没有独立参考输入。若需要硬件 AEC：

- 需要额外的参考通道（例如从播放链路回采）。
- 或者使用软件 AEC，把播放数据作为参考信号。
- 修改 `Es8311AudioCodec` 的双工通道和 `input_reference_` 配置。

---

## 11. 关键源码位置

| 文件 | 作用 |
| --- | --- |
| `main/boards/xmini-c3/config.h` | 原版引脚、采样率、屏幕尺寸 |
| `main/boards/xmini-c3/xmini_c3_board.cc` | 板级初始化、屏幕/音频/按键/省电 |
| `main/boards/xmini-c3-v3/config.h` | V3 引脚 |
| `main/boards/xmini-c3-v3/xmini_c3_board.cc` | V3 初始化（含电池检测） |
| `main/audio/codecs/es8311_audio_codec.h` | ES8311 Codec 类接口 |
| `main/audio/codecs/es8311_audio_codec.cc` | I2S 双工、Codec 初始化、PA 控制 |
| `main/audio/audio_codec.h` | 音频抽象基类、DMA 参数、默认音量 |
| `main/display/oled_display.cc` | OLED + LVGL 显示、128×64/128×32 布局 |
| `main/led/single_led.cc` | WS2812 驱动和状态灯效 |
| `main/boards/common/button.h` | 按键封装（低电平有效） |
| `main/boards/common/power_save_timer.cc` | 省电定时器逻辑 |

源码链接（提交 `417f52d7`）：

> 以下提交用于对照；板内 2.2.4 与该提交的板级引脚和驱动结构一致，但不同固件版本的细节可能略有差异。

- 原版配置：<https://github.com/78/xiaozhi-esp32/blob/417f52d7/main/boards/xmini-c3/config.h>
- 原版板级代码：<https://github.com/78/xiaozhi-esp32/blob/417f52d7/main/boards/xmini-c3/xmini_c3_board.cc>
- V3 配置：<https://github.com/78/xiaozhi-esp32/blob/417f52d7/main/boards/xmini-c3-v3/config.h>
- V3 板级代码：<https://github.com/78/xiaozhi-esp32/blob/417f52d7/main/boards/xmini-c3-v3/xmini_c3_board.cc>
- ES8311 Codec：<https://github.com/78/xiaozhi-esp32/blob/417f52d7/main/audio/codecs/es8311_audio_codec.cc>
- OLED 显示：<https://github.com/78/xiaozhi-esp32/blob/417f52d7/main/display/oled_display.cc>
- WS2812 灯效：<https://github.com/78/xiaozhi-esp32/blob/417f52d7/main/led/single_led.cc>
- 省电定时器：<https://github.com/78/xiaozhi-esp32/blob/417f52d7/main/boards/common/power_save_timer.cc>

> 新版 v2.6.0 的源码目录已调整为 `main/boards/xmini/c3`、`main/boards/xmini/c3-v3`，原版引脚未变。

---

## 12. 器件资料

| 器件 | 资料 |
| --- | --- |
| ESP32-C3 | <https://www.espressif.com/sites/default/files/documentation/esp32-c3_datasheet_en.pdf> |
| ES8311 | <https://files.waveshare.com/wiki/common/ES8311.DS.pdf> |
| NS4150B | <https://dl.espressif.com/dl/schematics/NS4150B.pdf> |
| SSD1306 | <https://cdn-shop.adafruit.com/datasheets/SSD1306.pdf> |
| ZTS6216 | <https://assets.ebee.com/datasheet/ZTS6216/20955.pdf> |
| LGS4056H | <https://m5stack-doc.oss-cn-shenzhen.aliyuncs.com/1130/LGS4056H.pdf> |

> 器件资料以厂商最新版本为准；LGS4056 有不同后缀，具体型号以板上丝印为准。

---

## 13. 当前设备信息

| 项目 | 值 |
| --- | --- |
| 板型 | Xmini-C3 原版 |
| 芯片 | ESP32-C3 (QFN32) rev v0.4 |
| Flash | 16MB |
| MAC | `D4:05:92:8D:3C:D0` |
| 固件 | `xiaozhi 2.2.4`，ESP-IDF v5.5.4 |
| 串口 | `COM13`（USB-Serial/JTAG） |
| 屏幕 | 0.96 英寸 128×64 SSD1306 OLED |
| 音频 | ES8311 + NS4150B + ZTS6216 |
| 备份 | [firmware-backup/README.md](../firmware-backup/README.md) |

---

## 14. 参考链接汇总

1. 小智 Xmini-C3 使用文档：<https://xiaozhi.me/xz-docs/docs/dev-boards/xmini-c3-dev-board-for-xiaozhi-ai>
2. 小智新版硬件文档：<https://docs.xiaozhi.me/zh/hardware/boards/xmini-c3.html>
3. 虾哥开源硬件（立创）：<https://oshwhub.com/tenclass01/xmini_c3>
4. 小智社区开源硬件目录：<https://docs.xiaozhi.me/zh/community/open-hardware.html>
5. 飞书使用文档：<https://my.feishu.cn/wiki/Jf7RwvQfQiFNT7k1eIbc00Runlc>
6. xiaozhi-esp32 仓库：<https://github.com/78/xiaozhi-esp32>
7. 固件发布页：<https://github.com/78/xiaozhi-esp32/releases>

---

*本文档用于开发参考。烧录前请再次确认板型（原版 / V3 / 4G）和固件名，避免因引脚或 eFuse 差异导致硬件异常。*

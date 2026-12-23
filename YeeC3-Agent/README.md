# YeeC3-Agent · Xmini-C3 桌面语音助手

YeeC3-Agent 是 YeeXiaozhi 的 ESP32-C3 语音助手固件，仅支持虾哥 **Xmini-C3 原版 Wi-Fi 板**（16 MB Flash、ES8311、128×64 SSD1306 OLED）。固件负责配网、录放音、屏幕显示、按键与会话控制，以及本机硬件语音控制（音量、屏幕、场景、彩灯和状态查询）；同一项目下的 [AgentServer](../agent_server/app/main.py) 负责语音识别、模型对话、工具调用和语音合成。

固件通过 ESP-IDF 独立构建。编译固件、预览 OLED 和运行基础测试都不需要服务端源码。协议联调直接加载同级目录的 Python 应用，设备实际对话时通过网络连接已部署的 AgentServer。

**首版使用方式**　手机配网后，在设备管理页配置 AgentServer。短按 BOOT 开始对话，看到“请说”后提问，听完回答即可继续追问。设备采用半双工，播报期间暂停上传麦克风音频。新协议下正常追问和按键打断复用同一连接；旧服务端仍保留断线重连回退。

## 开发方案与当前进度

设计依据为[《ESP32-C3 智能语音助手固件开发方案》v1.0](../docs/ESP32-C3智能语音助手固件开发方案.md)。当前项目使用[固件 0.3.3](CMakeLists.txt) 与 [AgentServer 2.2.0](../agent_server/app/core/version.py)。设备直接连接自研服务，无需小智云激活、绑定或 MQTT。原版固件使用的 Opus 协议与本工程的 PCM 协议不同，单独修改服务地址无法切换协议。

| 方案阶段 | 当前实现 | 下一项验收 |
|---|---|---|
| M0–M1 板卡与驱动 | 已有原板分区、I²C 探测、OLED、BOOT、ES8311 和功放控制 | 核对实板和备份，验证录音、低音量回放、音高及声道 |
| M2 多轮语音 | 已通过两组同连接 10 轮模拟对话，覆盖欢迎语开关 | 经真实 WSS、麦克风和扬声器连续完成 10 轮，确认追问上下文、首字和尾音 |
| M3 配网与管理 | 已实现账号登录、热点和局域网换网、候选回退、自动检测、待机心跳和设备专属角色配置 | 在 Android、iOS 上验证错误密码、隐藏网络及换网断电恢复 |
| M4 交互与恢复 | 已实现时钟、实时电平、字幕分页、按键打断和有限重连 | 验证连续打断、断网恢复、长字幕和网页并发访问 |
| M5 稳定性 | 已有帧、缓冲、耗时和堆指标 | 完成 100 轮对话、24 小时压力及 72 小时待机测试 |
| 扩展能力（0.3.2） | 已实现语音控制（音量/亮度/字幕/开关屏/显示策略/切页/场景/彩灯）、8 组 Wi-Fi、电池与 WS2812 驱动、音频挂起、自动轻睡和固件版本上报 | 实机核对电池分压与彩灯硬件差异、语音控制准确率、功耗与续航测量 |

首次使用可直接看[配网与连接](#setup)。开发时先做[主机联调](#host)，再按[硬件与构建](#build)核对板卡。实机测试按[验收清单](#acceptance)记录结果。

## 目录与命令位置

| 相对本目录的路径 | 用途 |
|---|---|
| `.` | 固件工程 `YeeXiaozhi\YeeC3-Agent`，包含源码、构建脚本和主机测试 |
| `..\agent_server` | 本项目的 Python 服务端，包含[协议实现](../agent_server/app/core/protocol.py)、[接口路由](../agent_server/app/api/routes/)和[依赖清单](../agent_server/requirements.txt) |
| `..\docs` | [板卡信息](../docs/board-info.md)和 [OLED 预览图](../docs/oled-preview.png) |
| `..\docs\Xmini-C3_硬件与驱动开发资料.md` | [原版硬件接线、驱动及板卡注意事项](../docs/Xmini-C3_硬件与驱动开发资料.md) |
| `..\docs\ESP32-C3硬件语音控制与场景联动方案.md` | [语音指令、场景、参数、反馈与安全边界](../docs/ESP32-C3硬件语音控制与场景联动方案.md) |
| `..\docs\ESP32-C3电池供电与固件省电优化方案.md` | [电源状态、音频挂起、轻睡和续航测量](../docs/ESP32-C3电池供电与固件省电优化方案.md) |
| `..\docs\ESP32-C3语音聊天通信稳定性与采音清晰度分析.md` | [回合终态、采音可观测性及真机验收](../docs/ESP32-C3语音聊天通信稳定性与采音清晰度分析.md) |
| `..\docs\AgentServer对话理解与工具调用修复方案.md` | [AgentServer 2.1.0 的风险优先级、路由、工具与取消修复](../docs/AgentServer对话理解与工具调用修复方案.md) |

下文命令均在 **`YeeC3-Agent` 目录**中执行。从 YeeXiaozhi 根目录打开 PowerShell 时，先运行一次以下命令。

```powershell
Set-Location .\YeeC3-Agent
```

<a id="host"></a>

## 主机测试与服务端联调

基础测试需要 CMake、Ninja、C 编译器和支持 C++17 的 C++ 编译器。安装 Node.js 后，脚本还会用模拟页面和请求测试 Web 管理功能。

```powershell
.\tools\Test-Host.ps1
```

要同时验证固件与本项目 AgentServer 的兼容性，在当前 Python 环境中安装服务端依赖后运行以下命令。已安装依赖可跳过第一行。使用其他 Python 环境时，可向测试脚本传入 `-Python` 并指定对应的 `python.exe`。

```powershell
python -m pip install -r ..\agent_server\requirements.txt
.\tools\Test-Host.ps1 -AgentServer '..\agent_server'
```

[联调测试](tests/test_agent_server.py) 通过 FastAPI TestClient 在进程内访问服务端，使用临时数据库和模拟语音管线，无需启动独立服务、提供云端密钥或连接开发板。主机测试使用内存模拟 NVS。

- 先验证错误令牌访问 `POST /device` 返回 401，再用正确令牌访问 `GET /healthz` 和 `POST /device`，由固件的 C++ 代码解析结果。
- 分别关闭和开启欢迎语，每组在同一条 `/ws` 连接上连续对话 10 轮。C++ 编码 850 帧，Python 校验帧头和 CRC，C++ 再将分片下行还原为 PCM，逐字节比对服务端输出。两组预期分别为 224,000 和 246,400 字节。

这些测试覆盖协议和模拟对话。真实 Wi-Fi、TLS、麦克风、扬声器及长时间会话仍需实机验收。

当前仓库的 10 项 CTest 包括 `oled_test`、`oled_ascii_test`（无字库）、`oled_driver`、`core`（端点/CRC/分片）、`conversation`、`transport`（模拟 HTTPS 复用、语音优先及 TLS 会话失效）、`settings`（含 Wi-Fi 凭据列表）、`control`、`battery` 和 `bridge_sim`。`Test-Host.ps1` 在检测到 Node.js 时还会运行 `node tests/web_test.js` 管理页脚本。

修改协议、断句或设备接口时，建议再运行[方案第 10 节](../docs/ESP32-C3智能语音助手固件开发方案.md#testing)列出的五组服务端回归测试。以下命令使用同级服务端目录，结束后回到固件目录。

```powershell
Push-Location ..\agent_server
try {
    # 首次使用当前 Python 环境时安装测试依赖
    python -m pip install -r requirements-dev.txt
    python -B -m pytest -p no:cacheprovider -q tests/test_protocol.py tests/test_vad.py tests/test_pipeline_commands.py tests/test_agent_config.py tests/test_device_api.py
} finally {
    Pop-Location
}
```

<a id="build"></a>

## 硬件与构建

### 确认原版板卡

仅适用 16 MB Flash 的 Xmini-C3 原版 Wi-Fi 板。V3、4G 及其他 ESP32-C3 板不适用。接线以[引脚定义](boards/xmini_c3/include/xmini.hpp)和[初始化代码](boards/xmini_c3/board.cpp)为准。

| 部件 | 连接与检查 |
|---|---|
| I²C0 | SDA GPIO3、SCL GPIO4。先探测 ES8311 `0x18`，再探测 SSD1306 `0x3C`，均为 7 位地址 |
| OLED | 128×64 单色、400 kHz、无触摸。当前启动依赖屏幕初始化成功，屏幕故障时先查串口日志 |
| I²S0 | MCLK GPIO10、BCLK GPIO8、WS GPIO6、DOUT GPIO5、DIN GPIO7。输入为模拟 MEMS 麦克风，输出经 ES8311 和 NS4150B 到喇叭 |
| 功放 | GPIO11 高有效。仅在 ES8311 存在且 `VDD_SPI_AS_GPIO` 已允许时驱动，程序只读检查 eFuse |
| BOOT | GPIO9 低有效。已保存网络时开机直接联网，连接失败后才提示短按配网 |
| WS2812 / 电池检测 | GPIO2 复用。上电先用 ADC1_CH2 读取电池分压；检测到合理电池包时启用电量查询（`battery` 能力），否则释放 GPIO2 给 RMT 驱动的单颗 WS2812（`led` 能力）。同一块板不会同时声明两项 |

电源配置见 [sdkconfig.defaults](sdkconfig.defaults)：已启用 `CONFIG_PM_ENABLE`、`CONFIG_FREERTOS_USE_TICKLESS_IDLE`（空闲 8 tick 后允许轻睡）和 `CONFIG_GPIO_CTRL_FUNC_IN_IRAM`。按键 GPIO9 唤醒配置成功后，应用在 `main/app_main.cpp` 中启用动态调频（40–160 MHz，失败时回退 80 MHz、再关闭轻睡）和自动轻睡；`CONFIG_USJ_NO_AUTO_LS_ON_CONNECTION=y` 使 USB 调试连接时保持唤醒，因此 USB 供电下的电流不能代表电池续航。会话外约 2 秒后挂起 ES8311/I²S，短按 BOOT 先恢复音频再开始会话；音频恢复失败时状态页会显示 `audio_fault`。

### 编译固件

使用 ESP-IDF **v5.5.4**，目标为 `esp32c3`。建议另开 ESP-IDF PowerShell，避免主机编译器与交叉编译器混用。若按方案将工具链安装在 `E:\Espressif`，可在普通 PowerShell 中读取本机选中的 ID 并初始化。已激活环境可跳过初始化，先确认 `idf.py --version`。

```powershell
$env:IDF_TOOLS_PATH = 'E:\Espressif'
$idfId = (Get-Content -Raw 'E:\Espressif\esp_idf.json' | ConvertFrom-Json).idfSelectedId
& 'E:\Espressif\Initialize-Idf.ps1' -IdfId $idfId
idf.py --version
```

首次构建会按 [dependencies.lock](dependencies.lock) 解析组件依赖。以下两种方式任选其一。[构建脚本](tools/Build.ps1) 执行 `idf.py build` 和 `idf.py size`，应用镜像输出到 `build/yee_xmini_c3.bin`，不会自动烧录。

```powershell
# 使用现有本地字库。缺少字库时自动回退至英文界面
.\tools\Build.ps1

# 按需生成中文界面及字幕字库。使用已安装 Pillow 的 Python 和有权使用的字体
.\tools\Build.ps1 -Font 'C:\Windows\Fonts\msyh.ttc'
```

字库在本机生成到 `components/ui/generated/font.inc`，存在时会自动包含。未附带字库，发布前核实字体授权。测试用 cJSON v1.7.19 源文件保留上游许可，设备构建用 IDF 的 json 组件。

### 分区与上板前检查

[当前分区表](profiles/xmini_c3.csv) 沿用原版布局。NVS 位于 `0x9000`，大小 16 KiB，`otadata` 位于 `0xD000`，`phy_init` 位于 `0xF000`。两个应用槽从 `0x20000` 和 `0x310000` 开始，各 `0x2F0000` 字节。`assets` 从 `0x600000` 开始，占 2 MiB。

- 上板前核实 Flash 容量、实际分区表、当前启动槽、备份 SHA-256 和恢复方法。启动检查只能在固件运行后生效，切勿直接全擦或跨板恢复。
- [方案第 9.3 节](../docs/ESP32-C3智能语音助手固件开发方案.md#build)的 4 MiB 应用槽、独立模型和缓存分区属于可选迁移方案。当前保留双槽，尚未实现 OTA 验签和自动回滚。
- [音频驱动](boards/xmini_c3/codec.cpp) 当前采用 16 kHz 直通，I²S 双槽、应用层单声道，DMA 为 6×160 帧。先低音量录放 2 秒，再用 1 kHz、10 秒信号检查时长、音高、声道和底噪。若需回到原版 24 kHz 时钟，须先实现双向重采样，线上协议仍固定为 16 kHz。

## OLED 屏幕与电脑预览

128×64 单色屏采用原生点阵。顶部 16 像素保留给状态，待机中央显示 30 像素时分，日期按北京时间显示，未校时时显示 `--:--`。时钟页持续 60 秒后降低对比度，切换页面恢复正常亮度。没有天气数据时保留操作提示。

- 聆听页显示麦克风采样峰值和本次聆听时间。电平按 12 档显示，静音时回落。
- 思考页显示识别结果，回答页按 16 像素中文、8 像素半角字符自动折行。短回复保留表情，长回复最多每页三行，每 4 秒翻页，播放结束回到聆听页。计时取实际出队的音频帧数，不含欠载补入的静音。页码是阅读提示，不与语音逐字对齐。
- 字库来自本地 `components/ui/generated/font.inc`。无字库时仍能使用英文引导、时钟、电平和配网信息，中文问答字幕不可用。

在 Windows PowerShell 中运行以下命令即可在电脑上预览。脚本使用和屏幕相同的绘制代码，示例网络、管理账户、时间和对话均为模拟数据，不访问串口。

```powershell
.\tools\Preview-Oled.ps1
.\tools\Preview-Oled.ps1 -Ascii
```

输出分别为 `build-host/oled_test.png` 和 `build-host/oled_ascii_test.png`。用 `-Scale 4` 可以按整数倍放大。运行 `tools/Test-Host.ps1` 还会验证显示分页、差分刷新、亮度切换和模拟传输失败后的重绘。

<a id="setup"></a>

## 配网与连接 AgentServer

### 第一步，检查网络与配网

1. 无已保存网络时设备开启 `YEEAI-XXXX` 热点。固件最多记住 8 组加密 Wi-Fi，最近连接成功的排在最前；开机按顺序自动尝试已保存网络，每个网络按约 1、2、4 秒退避重试，单次最多等待 30 秒。运行中掉线也会重试当前网络。
2. 在管理页保存新网络或更新已保存网络的密码后重启试连。新网络失败时丢弃本次候选，继续尝试其他已保存网络；成功则记住该网络并移到最前。全部已保存网络都失败后，屏幕显示“网络连接失败”，短按 BOOT 才开启配网热点；不会自动进入热点。运行中长按至少 3 秒仍可主动配网。
3. 用手机连接 OLED 第一页的热点和随机密码。屏幕自动翻到第二页，短按可切换。打开 [设备配网页](http://192.168.4.1/)，首次配网无需登录，直接进入「首次配网」页面。设备已保存配置后再次进入配网热点时仍需登录。热点密码、板端密码、Agent 设备令牌各自独立。
4. 在配网页扫描或手填 2.4 GHz 加密网络。保存后自动重启，试连成功才替换有效配置。试连中断电保留原配置。配网热点 10 分钟后自动重启。正常联网后也可以从管理页换网。

网络判断以 Wi-Fi 连接并取得 IP 为准。可使用只在局域网内提供服务的 Agent。若已有 IP 但外网、DNS 或 Agent 不通，保留现有 Wi-Fi 并显示服务检查提示。

### 第二步，登录局域网管理页

手机切回同一局域网，访问 OLED 显示的 `http://设备IP/`，用同一板端账号登录。待机时按住 BOOT 满 1 秒、未满 3 秒松开可查看 IP。未配置 Agent 时自动提示打开设备后台。管理页提供四个入口。

- **设备状态**显示芯片、Flash、固件、内存、Wi-Fi、服务检测、最近报到、音频诊断和控制状态。页面上方「声音与屏幕」卡片可直接调节音量、亮度、字幕，执行静音/恢复、关屏/打开屏幕，并调用与语音控制相同的控制动作。页面底部的「恢复出厂设置」会清除本机 NVS 中的 Wi-Fi、服务连接、控制偏好等配置，确认后重启进入配网热点。
- **网络配置**支持扫描、添加/切换 Wi-Fi 和管理最多 8 组已保存网络。已保存网络可在列表中直接选择、留空密码沿用原密码，填写密码则更新；旧网络可忘记，当前正在使用的网络需通过配置新网络替换。
- **服务连接**保存下表所列的本机参数。地址不变时可留空令牌沿用旧值。
- **角色与音色**通过已配置的设备令牌读取本设备的只读角色模板，修改并保存音色、语速、合成音量、模型及思考开关（AgentServer 2.1.0，独立设备令牌）。角色模板由服务端受控发布，旧页面回传的 `system_prompt` 会被忽略并在响应中标记为 `ignored`。待机时保存，仅提交改动字段，下一次对话生效，无需重启。本机喇叭音量与服务端合成音量分别设置。

| 管理页字段 | 填写方式 |
|---|---|
| 服务根地址或 WebSocket 地址 | 填写设备能访问的服务地址，如 `https://agent.example.net`，固件会转换为 `wss://agent.example.net/ws`。也可直接填写完整 WSS 地址。 |
| 设备令牌 | 在本项目 AgentServer 的 `/admin` 中为设备创建或查看令牌，填写原始令牌即可。固件自动添加 `Bearer` 前缀。 |
| 等候服务端欢迎语 | 根据服务端是否发送欢迎语勾选。开启后，固件在握手成功后最多等待 3 秒以接收欢迎语。 |
| 允许 HTTP / WS 明文调试 | 仅在隔离的局域网测试时开启。例如服务运行在电脑的 8000 端口，可填 `http://192.168.1.20:8000`，将示例 IP 换成电脑的局域网 IP。 |

`POST /api/config` 仍兼容旧页面提交的 `volume`（0–80 原始档位），它只在首次迁移且尚未保存控制偏好时作为初始音量。日常音量在「声音与屏幕」卡片或语音指令中调整：默认偏好为原始值 60（显示 75%），由 `yee_voice/prefs_v1` 单独持久化，不随服务连接配置改写。

`..\agent_server` 只用于电脑上的源码联调。设备配置需要网络地址，填入 `localhost` 或 `127.0.0.1` 会指向设备自身。保存服务配置后设备自动重启，使用 HTTPS / WSS 前请等设备完成校时。

### 第三步，检测服务并开始对话

取得 IP 后固件自动检查服务。使用 WSS 时先等校时，再请求 `GET /healthz` 和携带设备令牌的 `POST /device`。服务可用且音频就绪后显示时间和「请按键说话」。短按 BOOT 才连接 `/ws`，看到「请说」后再说话。模拟模式也允许联调，不会调用真实模型。

检测失败时 OLED 显示设备 IP、原因和处理提示。一般每 10 秒重检，等待校时时每 2 秒检查一次。可在「服务连接」点「检测已保存的连接」。若检测通过仍不能对话，检查反向代理是否转发 WebSocket 升级和 Authorization 请求头。代理需同时放行 `/healthz`、`/device`、`/device/agent-config?scope=device` 和 `/ws`，HTTP 检测不跟随重定向。

待机通常每 20 秒向服务端报到一次。首次心跳网络错误或服务端 5xx 时，约 3 秒后再试。Agent 管理页每 5 秒刷新，在线数按已启用的设备去重。最近 65 秒内报到或有活跃会话均视为在线。每块板都需要独立令牌，共用令牌会计为一台。旧版固件缺少持续报到，可能只在对话期间显示在线。

### BOOT 按键与断线恢复

| 状态 | 操作 | 结果 |
|---|---|---|
| 待机 | 短按 | 开始对话 |
| 连接或聆听中 | 短按 | 结束会话 |
| 思考或播报中 | 短按 | 立即停止当前会话并重新连接，原会话上下文丢失 |
| 对话中 | 连续短按两次，间隔不超过 350 ms | 结束会话 |
| 联网待机 | 按住满 1 秒、未满 3 秒松开 | 显示 IP 和管理账号 60 秒 |
| 正常运行 | 按住至少 3 秒 | 进入热点配网 |

已建立的会话意外断网后，设备在 15 秒内最多尝试两次恢复，期间可以按键取消。恢复后看到“请重说”或 `REPEAT` 再重说，设备不会补传之前的录音。初次握手失败、协议异常、正常结束和空闲超时均不自动重开。

### 管理凭据与配置保存

板端管理页使用本地 HTTP，账号密码固定，NVS 尚未加密。请仅在可信网络使用，不要将管理页开放到公网。设备不回显 Wi-Fi 密码和设备令牌。连续 5 次登录失败会暂停登录 30 秒。会话最长 1 小时，支持 3 个并发登录，退出、重启或被新会话替换后需要重新登录。首次配网且没有已保存配置时，配网热点内的配网页无需登录，只开放 Wi-Fi 扫描和保存；已保存配置后再次进入配网热点、以及联网后的管理页仍需登录。「恢复出厂设置」清除本机 `yee_voice` NVS 命名空间中的 Wi-Fi 凭据与网络列表、服务地址、设备令牌、控制偏好和本地状态，不删除 AgentServer 上的设备记录；完成后设备重启并开启配网热点。

<a id="voice-control"></a>

## 硬件语音控制与场景联动

固件 0.3.2 与 AgentServer 2.1.0 在 `/ws` 握手中新增 `control_v1`（需同时协商 `turn_v1`）。固件在 `hello.config.control` 上报 `features`、`muted`、`revision`、`scene`，服务端只对设备实际声明的能力下发动作；旧固件或旧服务端仍按原对话流程工作，不会收到未知控制动作。

| 用户说法（示例） | 动作 | 效果与默认 |
| --- | --- | --- |
| 现在音量多少 / 音量调到五十 / 大声一点 / 小点声 / 静音 / 恢复声音 / 音量恢复到默认 / 记住现在的音量 | `get_status` / `set_volume` / `adjust_volume` / `set_mute` / `reset_audio` / `save_preferences` | 音量按 0–100% 交互，固件映射到 0–80 原始档位并回报采用值；默认偏好 75%。静音保留恢复音量，“恢复默认”只重置音量偏好。 |
| 现在亮度多少 / 亮度调到三十 / 屏幕亮一点 / 暗一点 / 关屏 / 亮屏 / 保持常亮 / 关闭字幕 / 显示字幕 | `get_status` / `set_brightness` / `adjust_brightness` / `set_screen` / `set_display_policy` / `set_captions` | 默认亮度 50%、字幕开启、待机 60 秒调暗、不自动息屏。自动调暗（0 或 5–3600 秒）和自动息屏（0 或 10–7200 秒）可分别设置；两者都开启时必须调暗早于息屏。 |
| 回到时钟 / 显示时间 / 显示设备信息 / 显示管理地址 / 打开日历 / 显示今天日期 / 显示西安天气 | `show_page` | 切换到时钟、设备页、日历页或天气页。天气页由服务端获取数据后下发，失败时不显示虚构数据；问“现在几点/今天天气怎么样”仍按普通问答回答，不切页。 |
| 安静模式 / 省电模式 / 夜间模式 / 开始学习 / 我要睡觉了 / 开启故事模式 / 退出夜间模式 | `set_scene` | 场景：`normal`、`quiet`、`eco`、`night`、`study`、`sleep`、`story`。安静/夜间等场景会限制音量和亮度上限（如安静模式音量 ≤30%、亮度 ≤35%）；夜间/省电待机自动调暗 15 秒、息屏 60 秒。睡眠场景在无会话时关屏，下次按键唤醒恢复 `normal`。 |
| 开灯 / 关灯 / 小夜灯 / 呼吸灯 / 彩虹灯 / 状态指示灯 / 把灯换成蓝色 / 小灯亮度调到五十 | `set_led` | 通过 RMT 驱动 GPIO2 上的单颗 WS2812，支持 `solid`、`breath`、`rainbow`、`status`、`night`、`off`；安静/夜间/学习/睡眠场景下不输出。仅在 `led` 能力可用时生效。 |
| 网络好吗 / 固件什么版本 / 运行多久了 / 设备有没有问题 / 连的是哪个 Wi-Fi / 你的 IP 是多少 / 电量还有多少 | `get_status` / `show_page(page=device)` | 从本机读取并回报 RSSI、运行秒数、固件版本等；电量只在 `battery` 能力可用且 ADC 读数有效时返回 0–100%，不提供充电状态。 |
| 说慢点 / 说快点 / 恢复默认语速 / 换成知小夏 / 恢复默认音色 / 再说一遍 | 服务端动作 | 语速每档 ±50（范围 −500–500）；音色只接受后台允许的列表；复述上一轮已播报回答，不重新执行动作。 |

**执行约束：**

- 只解析最终 ASR 整句。解释、翻译、建议、引用、假设句和模糊句保持普通问答（如“音量调到50合适吗”“别告诉我答案”）；“讲个睡前故事”取本地故事正文，只有“开启故事模式”才切换场景。
- 数值只接受明确整数或规范中文数字；“4.5%”“负五”“101”等小数、负数或越界值，以及“一百二”这类歧义数会追问，不截断、不取绝对值。复合命令（“把音量调到40再把亮度调到30”）和没有上下文时的“换成蓝色”先澄清。
- 省略目标的调整（“再小一点”“再加四”）仅在 15 秒内最近一次成功调节同一目标且未换话题时继承；否则先问调音量还是亮度。场景上限同样适用于继承后的值。
- 控制命令必须收到匹配 `request_id + turn_id + action` 的 `device.command.result` 才回答“已调到/已设置”；超时或断连时回答“没有收到设备确认”，不会自动重试，下一次状态查询重新读取实际值。已取消的回合不再播报成功，也不提交历史或口算状态。
- 「声音与屏幕」卡片（`POST /api/control`）和语音控制使用同一套动作、偏好与去重逻辑。

**能力与硬件差异：**

- 基础能力 `audio`、`display`、`status`、`scene_basic`；固件同时声明 `weather_page`、`calendar_page`；`led`、`battery` 按 GPIO2 上电探测结果附加。因为电池检测和 WS2812 共用 GPIO2，一块板通常只有其中一项。
- 电池百分比由 [battery_curve.hpp](boards/xmini_c3/include/battery_curve.hpp) 的分压曲线计算（有效 raw 2100–3400），没有充电状态或电流数据；不满足条件时语音会明确不支持，不编造百分比。
- 音量 0–100% 映射到驱动原始值 0–80；普通音量、亮度、字幕和显示策略偏好延迟约 3 秒合并写入 NVS。说“这次/暂时”只影响当前连接；连接结束会复位会话临时值，重启后场景回到 `normal`。
- 完整动作、参数、返回字段与错误码见[硬件语音控制与场景联动方案](../docs/ESP32-C3硬件语音控制与场景联动方案.md)、[control_policy.py](../agent_server/app/core/control_policy.py) 和 [control.cpp](components/control/control.cpp)。

## 对话协议与音频时序

AgentServer 2.1.0 支持实时识别、流式合成、首句开播、增量字幕、同连接取消、硬件语音控制（`control_v1`）和分段耗时日志，并补充风险优先级、工具调用修复、故障轮次收尾、纯闲聊早播与播放回执，当前固件可直接使用。服务端默认断句为 300 ms（短词 220 ms、未完句 760 ms、说话中上行中断 2 秒强制收尾）；已有部署须核对服务端环境变量。参见[语音响应优化与上线核对](../agent_server/README.md#voice-latency)与[对话理解与工具调用修复方案](../docs/AgentServer对话理解与工具调用修复方案.md)。

详见方案的[服务接口](../docs/ESP32-C3智能语音助手固件开发方案.md#protocol)和[对话时序](../docs/ESP32-C3智能语音助手固件开发方案.md#conversation)。协议变更时同时核对[固件编解码](components/agent/wire_format.cpp)、[会话状态机](components/agent/session.cpp)和[服务端语音管线](../agent_server/app/services/pipeline.py)。

1. **建连**　HTTP 检测及 WebSocket 握手均使用 `Authorization: Bearer <设备令牌>`。固件连接 `/ws` 后先发版本 2 的 `hello`，声明双向音频格式、能力列表 `turn_v1` / `text_delta_v1` / `cancel_v1` / `playback_report_v1` / `control_v1`，以及 `control` 运行时状态（`features`、`muted`、`revision`、`scene`），并在 `config.firmware_version` 上报编译版本（由 `esp_app_get_description()` 读取），服务端据此在会话记录中显示当时固件版本。收到 `hello_response` 且 `code=200` 后进入聆听；`send_greeting` 决定是否需要等待欢迎语。
2. **聆听与断句**　设备上传语音和自然停顿，由服务端判断一句话何时结束。`agent.activity` 表示服务端有活动，也可能来自工具调用。收到 `request_text` 后显示最终识别文本，暂停本轮上行。
3. **字幕与播报**　新协议先收 `response.text.delta` 增量字幕，首段 PCM 可能在完整回答前到达；旧协议仍收完整 `reply_text` 后再等音频。`response.audio.done` 仅表示服务端已发送完毕。设备继续播完队列，按播放峰值动态等待 120 ms（普通）或 160 ms（较响）尾音保护后恢复聆听。
4. **结束与打断**　`agent.command` 的 `end_session` 和 `show_weather` 都会结束当前会话。新协议下思考或播报时短按会本地静音、发送 `turn.cancel`，收到 `turn.cancelled` 后在同一连接继续聆听；若服务端不支持 `cancel_v1`，回退到发送 `interrupt` 并断开重连。

控制类动作使用带 `request_id` 的 `agent.command`（含 `action`、`turn_id`、`params` 及可选的 `scope` / `persist` / `if_revision` / `ttl_ms`）；固件执行后回 `device.command.result`（含 `request_id`、`turn_id`、`action`、`success`、`code`、`persistence`、`elapsed_ms` 和 `data`）。无语音的静音/切页/场景回合由服务端以 `control.complete`（`next=listen|home`，可带 `notice`）收尾。旧固件不声明 `control_v1` 时仍走不带 `request_id` 的 `end_session` / `show_weather` 兼容路径。

| 参数 | 固件当前值 |
|---|---|
| 音频格式 | 16 kHz、单声道、PCM16 小端。每帧 20 ms，320 个采样，640 字节 |
| 二进制帧 | 16 字节小端帧头加 640 字节载荷，共 656 字节。帧头依次为魔数 `0xF0D5`、标志、毫秒时间戳、序号、长度、CRC8 和 3 字节保留位 |
| 解析与校验 | 支持 WS 分片和多帧合包。启用 CRC 时，单帧校验失败补 20 ms 静音，连续 3 帧失败终止会话。640 字节全零载荷的 CRC8 为 `0xF3` |
| 缓冲 | 上行 8 帧，过期帧丢弃。下行 40 帧，最多 800 ms，积累 2 帧即 40 ms 后起播。欠载时补静音并重新缓冲；瞬时突发超过 FIFO 时丢弃队首一帧并继续，计数见 `down_drops` |
| 超时 | 握手 12 秒、欢迎语等待 3 秒、聆听空闲 35 秒、思考无活动 45 秒、音频阶段无进展 5 秒。服务端上报的 `idle_s` 目前仅用于诊断 |

<a id="tls-latency"></a>

### HTTPS 与 WSS 耗时诊断（0.3.3）

在设备后台填写 HTTPS 根地址，固件保留端口和反代前缀，自动生成对应的 WSS 地址。完整检查使用同一个 HTTP 客户端先请求 `/healthz` 再请求 `/device`。代理允许持久连接时只需建连一次。两次请求都保留认证头，禁止跟随重定向。

新建工程默认启用 `CONFIG_ESP_TLS_CLIENT_SESSION_TICKETS=y` 和 `CONFIG_ESP_HTTP_CLIENT_ENABLE_CUSTOM_TRANSPORT=y`。已有工程需核对本地 `sdkconfig` 的这两项，修改后运行 `idf.py reconfigure` 和 `idf.py build`。同一设备地址的检查、心跳和 WSS 通过 ESP-IDF 共享短期 TLS 会话，最多使用 10 分钟。仅缓存在内存中，切换端点或建连失败时清除。代理可以拒绝恢复并执行完整握手。证书链、主机名和设备令牌校验继续生效。网页配置读写独立建连。

待机时不维持语音连接。正常会话结束后留出 5 秒再报到，给连续按键让路。收到按键后暂停发起新的后台检查，正在进行的同步网络调用仍可能等到返回。安全连接的检测和对话期间请求最高 CPU 频率，WSS 升级后对实时数据启用 `TCP_NODELAY`。待机恢复原来的动态调频和 Wi-Fi 省电策略。实机验收要一起观察续航、上行丢帧和播放欠载。

在「设备状态 → 对话诊断」对比三组数据。第一组重启后按键，第二组结束会话后再次按键，第三组在同一会话内连续追问。使用相同的 Wi-Fi、音色、欢迎语和问题，每组重复几次。记录中位数和较慢的样本，不要把开机校时、欢迎语时长或网络重试计入每轮推理。

| 观察值 | 含义和排查方向 |
|---|---|
| 完整检测 / 建连次数 | 最近一次完整检查的耗时与实际连通次数，不被定期心跳覆盖。成功时若为 2，检查代理是否在第一个响应后关闭连接。 |
| 建连前等待 / WS 建连 | 前者从按键松开到网络任务开始处理，含音频恢复与可能的后台等待。后者包含 TCP、TLS、HTTP 升级及服务端握手鉴权，不单独代表 TLS。 |
| 协议应答 / TLS 恢复尝试 | 从 WS 连通到收到 `hello_response`。显示“是”表示设备尝试使用缓存，不证明代理接受了恢复。 |
| 按键至可说话 | 到麦克风完成初始清理为止，包含启用的欢迎语。自动重连后以本次重连开始为起点。 |
| 识别收尾 / 首帧 / 首播 | 识别收尾从 `finalizing` 算到识别字幕。首帧、首播从识别字幕算起，无识别字幕时从回答字幕算起。持续追问复用已建立的 WSS，优先对照服务端 `VOICE_TRACE` 的 `vad_tail_ms`、`asr_final_ms`、`llm_first_content_ms`、`tts_first_audio_ms` 和 `write_wait_ms`。 |

反代可对照 [Nginx 示例](../agent_server/deploy/nginx-voice.conf.example) 或 [Caddy 示例](../agent_server/deploy/Caddyfile.example)。Nginx 的 `$ssl_session_reused` 为 `r` 才表示该连接实际复用了 TLS 会话。WebSocket 访问日志通常在连接结束时写入，整条会话的 `$request_time` 不能当作建连耗时。

### 核心 C 调参（0.3.1）

- 单次探测的网络超时参数为 1.5 秒。固件状态页的 `tail_ms`、`stale`、`input_gain_db` 可直接核对。
- 尾音保护按播放峰值选择 `120` 或 `160` ms，DMA 残留默认清理 `4` 帧；0.3.2 起冷启动、播放后和取消场景的清理帧数可分别配置（0–8 帧）。相关 CMake 缓存变量为 `YEE_TAIL_QUIET_MS`、`YEE_TAIL_LOUD_MS`、`YEE_INPUT_GAIN_DB`、`YEE_STALE_FRAMES`、`YEE_STALE_COLD_FRAMES`、`YEE_STALE_PLAY_FRAMES` 和 `YEE_STALE_CANCEL_FRAMES`（后两项默认跟随 `YEE_STALE_FRAMES`，取消场景默认 `4`）。需要 A/B 时例如：

```powershell
idf.py -DYEE_TAIL_QUIET_MS=80 -DYEE_TAIL_LOUD_MS=160 -DYEE_STALE_COLD_FRAMES=4 -DYEE_STALE_PLAY_FRAMES=4 -DYEE_STALE_CANCEL_FRAMES=4 build
idf.py -DYEE_INPUT_GAIN_DB=24 build
```

- 输入增益默认仍为 30 dB；18/24/30 dB 三档通过清空 `build` 或删除 CMake 缓存后重新配置切换。每轮播放结束后只刷新 ASR 令牌，不向识别服务发送残音。
- OLED 已按 UTF-8 边界分页，长字幕每 4 秒翻页；主页状态新增尾音、DMA 清理和输入增益三项诊断。

## 板端 Web 接口与排障

[设备管理页](web/index.html)先向 [板端 HTTP 接口](components/admin/routes.cpp) 发起 `POST /api/login`，仅登录请求使用 `X-Yee-User` 和 `X-Yee-Pass`。后续请求用 `X-Yee-Session` 传递登录响应中的 `session`。首次配网时，页面通过 `GET /api/portal` 探测配网模式，并可在热点内免登录读取状态、扫描网络和保存 Wi-Fi；其余接口仍需会话。设备不保存对话录音，服务端可能保存识别文本和回答。

设备状态页的 AgentServer 卡片显示 `GET /api/status` 的 `agent_version`，值来自最近一次 `/healthz` 或 `/device` 探测返回的 `version`；旧版服务端未提供该字段时显示“—”。设备访问 AgentServer 的 HTTP 请求带有 `X-Yee-Firmware-Version` 头，其中 `POST /device` 心跳会用它刷新后台设备列表的当前固件版本。

| 接口 | 用途 |
|---|---|
| `GET /api/portal` | 探测首次配网模式；没有已保存配置且处于配网热点时返回 200，否则返回 403 |
| `POST /api/logout` | 注销当前会话 |
| `GET /api/status` | 硬件、网络、内存、音频、服务检测、已保存 Wi-Fi 列表、控制状态（音量/亮度/静音/开关屏/字幕/场景/持久化）与会话快照 |
| `GET /api/networks` | 热点或联网待机时扫描附近的加密网络 |
| `POST /api/wifi` | 添加或更新 Wi-Fi 候选（最多 8 组），返回 202 后重启试连 |
| `POST /api/wifi/forget` | 从已保存列表移除网络（当前正在使用的网络不可移除） |
| `POST /api/config` | 局域网内保存服务地址、令牌和欢迎语开关（兼容旧页面 `volume` 字段），返回 202 后重启 |
| `POST /api/control` | 校验并执行声音、屏幕、字幕、显示策略、切页、场景和彩灯动作并等待设备回执；参数错误/忙碌/超时返回 400/409/504 |
| `POST /api/check` | 待机时复检已保存的服务，返回 202 后轮询状态，忙碌时返回 409 |
| `GET /api/agent`、`POST /api/agent` | 通过设备代理读取设备专属配置，或更新音色、语速、合成音量、模型与思考开关；角色模板只读，旧提示词字段会被服务端忽略；浏览器无需持有 Agent 令牌 |
| `POST /api/factory-reset` | 清除本机 NVS 中的 Wi-Fi、服务连接、控制偏好等配置，返回 202 后重启进入配网；忙碌时返回 409 |

### 从状态快照定位问题

| 现象 | 优先查看 | 处理方式 |
|---|---|---|
| 无法联网或校时 | `online`、`rssi`、`wifi_reason`、`clock` | 确认 2.4 GHz 网络、密码和 IP，再检查校时及 DNS |
| 检测失败或只有模拟回复 | `check`、`http`、`mock`、`nls`、`llm` | 401/403 核对令牌和设备启用状态。模拟模式检查服务端配置，语音或模型未配置时在服务端处理 |
| 按键无响应或无声音 | `service`、`audio`、`phase`、`failure` | 先确认服务已配置且检测已结束，再检查 ES8311 探测、功放许可、喇叭连接和本机音量 |
| 播放断续或缺字 | `drops`、`gaps`、`crc`、`underruns`、`down_drops`、`high_water` | 分开检查上行丢帧、下行序号与校验异常、播放欠载、下行突发丢帧及队列峰值 |
| 长时间运行后重连失败 | `retries`、`heap_min`、`largest` | 对比待机和 WSS 握手期间的最低可用堆及最大连续块，记录复现时的网络和会话阶段 |

## 源码导航

| 入口 | 现有实现 |
|---|---|
| `main/app_main.cpp`、`boards/xmini_c3/` | 启动、按键、Flash 容量、I²C 探测、I²S、功放控制 |
| `components/agent/wire_format.cpp` | 16 字节小端帧头、640 字节 PCM16、CRC8、分片及合包 |
| `components/agent/session.cpp` | hello/能力协商、增量字幕、音频缓冲、同连接取消、尾音保护、超时与结束命令 |
| `components/agent/conversation.cpp`、`ws_client.cpp` | 连接控制、按键打断/取消、重连上限、Bearer 握手、分片回调 |
| `components/agent/device_api.cpp`、`probe.cpp` | 服务健康与设备 API 检测、模拟模式与鉴权结果分类 |
| `main/voice.cpp`、`components/audio/` | 录放与 WS 独立任务、8 帧上行、过期帧淘汰、40 帧下行、4 帧预缓冲、音频挂起与恢复 |
| `components/control/` | 控制状态机与动作执行、参数校验、去重与回执、偏好保存、场景限制、彩灯输出 |
| `boards/xmini_c3/battery.cpp`、`led.cpp`、`battery_curve.hpp` | GPIO2 电池分压采样与百分比曲线、WS2812 RMT 驱动、两者互斥探测 |
| `components/diagnostics/` | 当前连接的帧数、缺序、CRC、上行丢帧、播放欠载、缓存峰值和耗时快照 |
| `components/network/`、`components/storage/` | Wi-Fi 重试、校时、热点、最多 8 组 NVS 网络凭据、控制偏好 `prefs_v1`、自动回退 |
| `components/ui/` | 时钟、双页配网、对话与故障提示，按 8 像素页差分刷新，长字幕每 4 秒翻页 |
| `components/admin/routes.cpp`、`web/index.html` | 手机管理页、板端鉴权、网络扫描、状态查询与控制、检测和配置保存 |
| `tests/` | 10 项 CTest（657 种切分、CRC、序号回绕、连接复用、问候超时、字幕分页、控制、电池曲线、设置等）与管理页脚本、服务端联调 |

<a id="acceptance"></a>

## 实机验收与后续计划

### 本地验证记录

2026-12-13，固件 0.3.1 的 6 项 CTest、管理页脚本和四组各 10 轮的模拟对话通过。使用本机 ESP-IDF 5.5.4 官方 GCC 工具链完整构建，应用镜像约 1.38 MB，已烧录到 `COM13`（ESP32-C3 rev v0.4），启动日志确认版本 0.3.1、Wi-Fi 连接和 ES8311 初始化正常。真机语音时序仍需按《优化方案》第 11.2 节验收。

2026-12-23，0.3.3 使用 ESP-IDF 5.5.4 和 ESP Clang 19.1.2 完成独立验证构建，镜像校验通过。10 项主机 CTest、管理页脚本以及同级 AgentServer 2.2.0 的 4 组模拟联调通过。联调覆盖两种协议和欢迎语开关，每组 10 轮，逐字节比对解码 PCM。主机模拟未经过实际 TLS 代理，仍需真机确认握手、语音延时及耗电。

2026-12-22，0.3.2 的 9 项主机 CTest 和管理页脚本通过，同级 AgentServer 2.1.0 全量 `pytest` 445 项通过。

### 实机测试目标

**以下为方案目标，尚待真机测量。** 先验证连续 10 轮自然问答，再做[方案第 10.3 节](../docs/ESP32-C3智能语音助手固件开发方案.md#testing)的完整测试。记录板型、固件和服务端版本、模型、Wi-Fi 信号、样本量及失败原因，区分首次建连、连接复用、普通问答和工具查询。

| 场景 | 首版通过条件 |
|---|---|
| 多轮问答 | 正常网络 100 轮，含 20 轮追问，至少 98 轮完整收发，无串轮、死机或异常重启 |
| 首音延迟 | 已连接、无工具短回答至少 30 次。从最后有效人声到喇叭出声，P50 ≤2.5 秒、P95 ≤5 秒。首帧到本地起播 P95 ≤180 ms |
| 录放与打断 | 检查短词、停顿、0.2 秒短音及 30 秒长播报。正常网络下无溢出或非预期欠载，时长偏差 ≤1%。连续打断 30 次，按键至静音 P95 ≤150 ms |
| 网络与配网 | 测试路由器断电、服务重启、错误令牌、证书异常及换网中断电。网络恢复后 60 秒内可操作，无旧音频重放 |
| 资源与长稳 | 24 小时反复对话和重连，另测 72 小时待机。同状态空闲堆降幅 ≤5%。建议最低内部可用堆 ≥32 KiB、最大连续块 ≥16 KiB、任务剩余栈 ≥20% |

板端 `first_audio_ms` 和 `first_play_ms` 都从收到 `request_text` 开始计时，分别止于首帧入队和首帧出队。它们不包含断句、识别和扬声器实际出声的全部耗时。验收端到端首音时须另行测量。

### 后续计划

- **先完成真机验证与调优**。在持续对话、弱网、打断和播报过程中验证 0.3.2 的语音控制、音频恢复、自动轻睡与外设硬件差异，并补齐真机发现的问题。
- **再补充配网与管理**。扫码配网、mDNS、可修改的管理员密码尚未实现。板端已接入设备配置，后续可加入 `/device/voice-test` 试听。
- **按需扩展屏幕和硬件能力**。天气、农历、最近三轮回看和结构化卡片见[屏幕方案](../docs/ESP32-C3智能语音助手固件开发方案.md#screens)与[服务端扩展](../docs/ESP32-C3智能语音助手固件开发方案.md#extensions)。按住说话、WakeNet 本地唤醒、全双工语音打断和签名 OTA 均未开放。

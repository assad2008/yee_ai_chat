# ESP32-C3 电池供电与固件省电优化方案

**适用范围**　Xmini-C3 原版 Wi-Fi 板 · 300 mAh / 1000 mAh · YeeC3-Agent 0.3.1 · AgentServer 1.9.0 · ESP-IDF 5.5.4

**评审日期**　2026-12-13　　**状态**　P1（Wi-Fi 待机省电与 OLED 调暗）、P2（音频挂起）与 P3（事件等待、动态调频和自动轻睡）已实施。短按恢复、会话和省电模式切换已实机验证；整板电流与实际轻睡占比仍待电池侧测量。

[续航预算](#budget) · [代码分析](#audit) · [电源状态](#modes) · [音频与开聊](#audio) · [自动轻睡](#sleep) · [在线与配网](#network) · [改动清单](#changes) · [验收](#tests)

## 1. 建议先做什么

**推荐默认采用联网待机。** 空闲时保持 Wi-Fi 关联、设备报到和局域网管理，关闭显示、挂起音频，允许系统自动轻睡。短按一次 BOOT 就亮屏并发起对话，从准备连接到最后一轮追问结束，始终保持现有的低延迟网络和音频节拍。两种电池共用一套固件。

优先解决三个问题。当前固件按常插电设备配置 Wi-Fi，音频收发在待机时仍处于启用状态，三个任务还在频繁轮询。单独调暗 OLED 或打开一个省电开关，都无法同时解决这些问题。

| 顺序 | 先改哪里 | 改前 → 改后 | 如何判断值得保留 |
| --- | --- | --- | --- |
| 1 | Wi-Fi 和 OLED | 全程关闭无线省电、时钟常亮 → 空闲使用最小 Modem-sleep，15 秒调暗、60 秒息屏 | 整板平均电流下降，亮屏、状态查询和开聊正常 |
| 2 | ES8311、I²S 和功放 | 初始化一次后持续运行 → 会话外挂起，会话内保持就绪，功放按播放需要开启 | 待机 BCLK、WS 停止，首次发言不丢字，无爆音、残音 |
| 3 | 按键、任务和 CPU | 固定 160 MHz、多处毫秒级轮询 → 事件唤醒、动态调频、自动轻睡 | 实际进入轻睡，息屏一键开聊，待机无异常掉线 |
| 4 | 配网、断线和心跳 | 无网可能循环开热点、慢探测占住语音线程 → 有限配网、自动重试、对话优先 | 路由器和服务恢复后可用，后台在线状态可靠 |
| 5 | 可选的追问节能 | 保留现有追问窗口作对照，再对单台设备试验更短窗口 | 每次会话耗电降低，用户慢速追问仍能接上 |

**本轮默认保留的能力**包括半双工连续对话、同连接打断、现有欢迎语设置、设备 Web 管理、待机心跳、首次配网与旧网络回退。暂不做常开麦克风唤醒、整机定时断网、全程降频、降低 PCM 采样率或缩小播放缓冲。以上顺序是实施建议，实际收益以分项测量为准。

### 1.1 板级限制

- [板卡资料](Xmini-C3_硬件与驱动开发资料.md)记录原版没有电池电压 ADC 和可用的充电状态采集。300 mAh 与 1000 mAh 由用户选择，不需要为容量改变射频、主频或音频参数。网页可配置使用策略，不能据此显示真实电量、自动判定正在充电或可靠地触发低电量策略。
- [板级定义](../YeeC3-Agent/boards/xmini_c3/include/xmini.hpp)将 BOOT 接在低有效的 GPIO9。ESP32-C3 仅 GPIO0～5 支持直接从深睡眠唤醒，GPIO9 可以唤醒轻睡眠。深睡眠还会丢失现有联网状态。**本板默认不进入 Deep-sleep**，保留按键入口和后台可达性。长时间收纳可用现有电源开关。
- GPIO3/4 的 I²C 总线由 OLED 和 ES8311 共用。GPIO11 控制 NS4150B，沿用 [board.cpp](../YeeC3-Agent/boards/xmini_c3/board.cpp) 对板型、Codec 和 eFuse 的只读检查，只有 `pa_allowed` 成立才驱动 PA 脚。禁止为省电写 eFuse 或直接套用 V3 引脚。原版 LDO、充电电路、屏幕模块及 WS2812 的静态消耗均需纳入整板测量。

### 1.2 已实施的第一批改动（P1）

本轮只做无线与屏幕，不改音频生命周期、不改会话时序，便于先测出净收益：

- **Wi-Fi 待机省电。** 新增 `apply_wifi_ps()` 和 `wifi_ps()`（[wifi.hpp](../YeeC3-Agent/components/network/include/wifi.hpp)、[wifi.cpp](../YeeC3-Agent/components/network/wifi.cpp)）。建连和会话期间仍用 `WIFI_PS_NONE`；`network_worker` 确认 `busy()`、探测、维护和配网都不活跃后切 `WIFI_PS_MIN_MODEM`。Wi-Fi 停止/重启后强制重读驱动实际模式，避免缓存误判。`/api/status` 增加 `wifi_ps` 字段，便于核对实际模式。
- **OLED 调暗与息屏。** [oled.cpp](../YeeC3-Agent/components/ui/oled.cpp) 增加 `display_power()`：息屏发 `0xAE`，息屏期间 `present()` 直接返回，不渲染也不走 I²C；恢复时先恢复对比度、再发 `0xAF`，并强制全刷 8 页。主机测试覆盖了“息屏零刷新、恢复全刷”。**当前默认策略不自动息屏**，该接口保留给后续档位或手动控制。
- **空闲显示策略。** [app_main.cpp](../YeeC3-Agent/main/app_main.cpp) 使用独立的本地交互计时：待机 **60 秒调暗**，之后保持时钟显示，不自动息屏；会话进行中、设备信息页和首次报警保持全亮。按键按下立即恢复亮度并触发一次刷新；长按查看 IP、短按开聊都会重置计时。心跳、NTP 和网页轮询不会重置该计时。
- **构建结果。** 6 项主机 CTest、管理页脚本和 ESP-IDF 5.5.4 完整构建通过；应用镜像约 1.38 MB，OTA 槽剩余约 55%。

尚未实施：事件等待与自动轻睡（P3）、有限配网与心跳调度（P4）、可选策略档位（P5）。以上仍需上板测量与回归，不能仅凭编译通过判定省电效果。

### 1.3 已实施的 P2：会话外音频挂起

- **驱动拆分。** [codec.cpp](../YeeC3-Agent/boards/xmini_c3/codec.cpp) 把一次性的 `codec_open()` 拆成初始化、`codec_resume()` 和 `codec_suspend()`。挂起时先强制拉低 PA，再调用 `esp_codec_dev_close()`，这会停掉 ES8311、TX/RX I²S 通道；恢复时重新 `open()` 并重设保存的音量与输入增益。驱动句柄、I²S 通道和 I²C 设备不在每轮对话重复申请。
- **状态机。** [voice.cpp](../YeeC3-Agent/main/voice.cpp) 中只有 `voice_io` 执行真正的 codec 挂起/恢复，`link.mutex` 内只改请求标志。空闲 2 秒后挂起；进入配网时立即挂起。
- **按键恢复。** 音频挂起时短按只记录 `press_after_resume + press_at`，`voice_io` 先恢复 codec，确认成功后再调用 `Conversation::press()`，避免会话先开始但麦克风尚未就绪。挂起过程中的并发按键会等挂起结束再恢复并开聊。
- **失败可见。** 恢复失败置 `audio_fault`，不开始会话；`/api/status` 新增 `audio_open` 和 `audio_fault`，便于区分“硬件已初始化但当前挂起”和“恢复失败”。
- **已实测。** 待机 111 秒后 `audio: true`、`audio_open: false`、`audio_fault: false`，心跳和 Wi-Fi 待机省电均正常。恢复、首字、爆音和 1000 次挂起/恢复仍需上板按键验证。

### 1.4 已实施的 P3：事件等待、动态调频与自动轻睡

- **事件等待。** [voice.cpp](../YeeC3-Agent/main/voice.cpp) 的空闲音频任务在音频挂起后阻塞等待通知；[app_main.cpp](../YeeC3-Agent/main/app_main.cpp) 的主循环按 200 ms / 1 s / 15 ms 的期限等待，不再固定 15 ms 轮询；`network_worker` 等待最近一次心跳或重连期限，短按、手动检查和维护结束通过任务通知立即唤醒。
- **GPIO9 唤醒。** 安装 BOOT 的 GPIO ISR，调用 `gpio_wakeup_enable(GPIO9, GPIO_INTR_LOW_LEVEL)` 和 `esp_sleep_enable_gpio_wakeup()`。ISR 记录按下时刻、关闭该脚中断并通知主任务；松开后重新布防。主任务用 ISR 时间戳补处理“唤醒过程中已经松开”的短按，避免轻睡后漏掉快速点按。
- **PM 配置。** `sdkconfig.defaults` 和本机构建启用 `CONFIG_PM_ENABLE`、`CONFIG_FREERTOS_USE_TICKLESS_IDLE`、`CONFIG_FREERTOS_IDLE_TIME_BEFORE_SLEEP=8`、`CONFIG_GPIO_CTRL_FUNC_IN_IRAM`。`esp_pm_configure()` 设置 40–160 MHz 动态调频，并在 GPIO 唤醒配置成功后开启自动轻睡；启动日志显示 `CPU_MAX: 160, APB_MAX: 80, APB_MIN: 40, Light sleep: ENABLED`。
- **USB 调试保护。** 启用 `CONFIG_USJ_NO_AUTO_LS_ON_CONNECTION=y`，USB 连接时不做自动轻睡，避免 USB-Serial/JTAG 失联；拔掉 USB、用电池运行时才进入自动轻睡。因此 USB 供电下的电流和睡眠占比不能代表电池续航。
- **已实测。** 音频挂起时短按：状态从 `READY` 进入 `SPEAKING`，`wifi_ps=none`、`audio_open=true`、`audio_fault=false`；会话结束约 40 秒后回到 `wifi_ps=min_modem`、`audio_open=false`、`phase=CLOSED`，无异常重启。
- **电池供电下的轻睡唤醒已验证。** 拔掉 USB 后 80 秒仍在线、心跳正常、`audio_open=false`；短按后直接从轻睡唤醒并进入 `LISTENING`，`wifi_ps=none`、`audio_open=true`、无 `audio_fault`；45 秒后会话结束，再次回到 `min_modem` 和音频挂起，仍保持在线。说明 GPIO9 唤醒、任务通知、音频恢复和 Wi-Fi 心跳能协同工作。
- **仍待测。** 电池侧整板均流与轻睡占比、1000 次挂起/恢复、播报中按键打断、弱网和路由器 DTIM 差异。以上未完成前，不能把设计值当作实测续航。

<a id="budget"></a>

## 2. 用续航目标反推允许的电流

用户尚未指定必须达到的小时数。下面用 **300 mAh 使用一天、1000 mAh 使用三天**作为设计检查点，方便判断优化到哪一步够用。这里所有电流、容量折算和小时数均为假设或计算结果，没有本板实测值。

在电池侧积分，`有效容量 = 标称容量 × 可用比例`，`运行小时数 ≈ 有效容量 / 整板平均电流`。初算暂取可用比例 85%，对应 255 和 850 mAh。实测后换成从满电到设备无法正常工作的实际可用容量。使用电池侧电流时，电源转换损耗已体现在电流里，避免重复扣减。

### 2.1 平均电流预算

假设每天有 30 分钟处在高性能状态，期间整板平均电流暂取 150 mA。这里包括建连、等待、录音、推理、播报、追问空窗和收尾，剩余 23.5 小时包括亮暗屏、联网待机、心跳及短时重连。全天高性能阶段消耗 `150 × 0.5 = 75 mAh`。

| 电池 | 设计时长 | 全程平均电流上限 | 每天活跃 30 分钟时，其余时段平均电流上限 | 每天活跃 60 分钟时，其余时段平均电流上限 |
| --- | ---: | ---: | ---: | ---: |
| 300 mAh | 12 小时 | 21.25 mA | 18.51 mA | 15.65 mA |
| 300 mAh | 24 小时 | 10.63 mA | **7.66 mA** | **4.57 mA** |
| 300 mAh | 48 小时 | 5.31 mA | 2.23 mA | 仅活跃耗电已超预算 |
| 1000 mAh | 24 小时 | 35.42 mA | 32.98 mA | 30.43 mA |
| 1000 mAh | 48 小时 | 17.71 mA | 14.89 mA | 11.96 mA |
| 1000 mAh | 72 小时 | 11.81 mA | **8.87 mA** | **5.80 mA** |

计算采用相同的日均使用比例，数值四舍五入。设目标时长为 `H` 小时，每天活跃 `t` 小时，则 `其余时段平均电流上限 = (有效容量 × 24 / H − 活跃平均电流 × t) / (24 − t)`。例如 300 mAh 使用一天，只剩 `(255 − 75) / 23.5 ≈ 7.66 mA`。这个数包含正常心跳，不能只拿两次心跳之间的最低值来比较。

### 2.2 同一固件换电池能改善多少

仍用每天活跃 30 分钟、150 mA 的假设，按日均负载折算。短于一天时，实际结果还取决于当天的使用顺序。

| 其余时段整板平均电流（假设） | 全程平均电流 | 300 mAh 推算时长 | 1000 mAh 推算时长 |
| ---: | ---: | ---: | ---: |
| 20 mA | 22.71 mA | 11.2 小时 | 37.4 小时 |
| 15 mA | 17.81 mA | 14.3 小时 | 47.7 小时 |
| 10 mA | 12.92 mA | 19.7 小时 | 65.8 小时 |
| 8 mA | 10.96 mA | 23.3 小时 | 77.6 小时 |
| 5 mA | 8.02 mA | 31.8 小时 | 106.0 小时 |

**决策建议**　先实测 300 mAh 版。若联网待机综合电流在 10 mA 附近，在上述负载下全天使用仍有缺口，换 1000 mAh 能显著增加余量。若每天只发生几次短对话，优先压低待机电流。若经常讲故事或追问，优先测扬声器和等待追问的耗电。相同使用模式、可用比例和供电条件下，两种容量的理论时长比约为 3.33，实际以两种电池分别放电测试为准。

<a id="audit"></a>

## 3. 当前实现与耗电原因

下表按仓库当前固件追踪。代码行号只对本次评审快照有效。配置核对了 `sdkconfig.defaults`、本地 `sdkconfig`、`build/config/sdkconfig.h` 和 `build/CMakeCache.txt`。项目构建配置与板上实际运行的二进制要分开记录。

| 代码位置 | 当前行为 | 省电改动要防止的问题 |
| --- | --- | --- |
| [wifi.cpp](../YeeC3-Agent/components/network/wifi.cpp) · `connect()` 102–126 | 启动后无条件 `esp_wifi_set_ps(WIFI_PS_NONE)`，注释明确假设 USB 或市电供电 | 若改成全程省电，路由器按 DTIM 缓存下行可能使音频突发到达。应只在待机省电 |
| [app_main.cpp](../YeeC3-Agent/main/app_main.cpp) 175–180、[codec.cpp](../YeeC3-Agent/boards/xmini_c3/codec.cpp) 13–75 | 有服务配置便打开 TX、RX 和 ES8311 双向模式，尚未等服务探测成功。`speaker(false)` 只控制外部功放，无对应的音频挂起路径 | Agent 故障页面也可能长期开着音频。仅停录音任务不能释放驱动占用 |
| [voice.cpp](../YeeC3-Agent/main/voice.cpp) 26–62、63–123 | 无收发时 `voice_io` 每 5 ms 醒来，`network_worker` 空闲每 20 ms 检查一次 | 在 1 kHz tick 下，5 ms 周期甚至短于当前 IDF 常用的 8 tick 自动轻睡门槛。应改成任务通知与到期唤醒 |
| [app_main.cpp](../YeeC3-Agent/main/app_main.cpp) 81–137、181–214 | 主循环延迟 15 ms，约每 200 ms 构造界面，通常每 5 秒查信号。时钟页 60 秒后才调暗 | 三个任务空转时合计理论约 317 次循环/秒，表示循环次数的量级，不能等同于芯片唤醒次数 |
| [oled.cpp](../YeeC3-Agent/components/ui/oled.cpp) 26–48、[screen.cpp](../YeeC3-Agent/components/ui/screen.cpp) 202–221 | 有 8 页差异刷新，调暗时对比度从 `0x80` 降到 `0x20`，时钟冒号停止闪动。运行期没有息屏命令 | 差异刷新减少总线传输，像素仍发光。错误页和配置页还绕过了时钟页的调暗条件 |
| [device_api.cpp](../YeeC3-Agent/components/agent/device_api.cpp) 16–49、78–88 | 完整检查走 `GET /healthz` 和 `POST /device`。支持心跳后走单次 POST。每个请求重新创建并清理 HTTP 客户端 | HTTPS 连接和握手有能耗。同步请求与建聊使用同一个网络任务，慢请求能拖延按键响应 |
| [wifi.cpp](../YeeC3-Agent/components/network/wifi.cpp) 23–63、128–140，`app_main.cpp::portal()` 32–68 | STA 以 1、2、4 秒加随机抖动重试。耗尽或断网满 30 秒进 APSTA，配网最长 600 秒，之后无条件重启 | 家中路由器关机后，热点与重启可能循环。需保留重新配网入口并限制无人连接时的工作时长 |
| [web/index.html](../YeeC3-Agent/web/index.html) 193–209、[routes.cpp](../YeeC3-Agent/components/admin/routes.cpp) 127–212 | 可见管理页正常每 4 秒读状态，检测中每 1 秒，后台标签已暂停。状态接口每次读设备信息、RSSI 和 NVS | 长期开着管理页会增加唤醒。正常使用与打开后台的功耗需分开测 |
| [sdkconfig.defaults](../YeeC3-Agent/sdkconfig.defaults) 与本机构建 | 160 MHz、`CONFIG_FREERTOS_HZ=1000`，`CONFIG_PM_ENABLE` 未启用，蓝牙已关闭，USB Serial/JTAG 为控制台 | 不必重复优化蓝牙。调频和自动轻睡需要同时处理配置、定时唤醒、驱动锁和按键 |

### 当前对话路径里值得保留的设计

- [conversation.cpp](../YeeC3-Agent/components/agent/conversation.cpp) 和 [ws_client.cpp](../YeeC3-Agent/components/agent/ws_client.cpp) 已按需建立 WebSocket。闲置时没有一条永久运行的聊天连接。会话中的 2/5 ms 发送节拍和 10 秒 WebSocket ping 与待机心跳是两套机制。
- [pcm.hpp](../YeeC3-Agent/components/audio/include/pcm.hpp)、[session.cpp](../YeeC3-Agent/components/agent/session.cpp)、[capture.cpp](../YeeC3-Agent/components/audio/capture.cpp) 使用 16 kHz、16 位、单声道、20 ms 一帧，PCM 640 字节。上行 8 帧约 160 ms，下行 40 帧约 800 ms，正常累计 2 帧启动播放。尾音保护为 120/160 ms，清理旧采样默认 4 帧。首轮省电改造全部保留。
- 播报结束会重新进入 `Listen`。这时仍要收音、上传并等待追问。`Thinking`、`Buffer`、`Drain`、`Tail`、`Cancel` 等阶段即便没有即时 PCM 工作，也属于会话期间。以“几秒无音频”作为休眠条件会破坏多轮体验。

<a id="modes"></a>

## 4. 统一管理电源状态

建议在 `YeeC3-Agent/components/power/` 新增一个小型策略模块，复用现有主任务执行决策。`Session` 继续负责协议，`Conversation` 继续负责打断与重连，电源模块只接收状态快照并决定资源需求。避免另起一个定时轮询的电源任务。

### 4.1 状态与资源

| 状态 | 进入与离开 | CPU / 睡眠 | Wi-Fi | 音频与屏幕 |
| --- | --- | --- | --- | --- |
| 启动、连网 | 初始化、首次校时、试连、回退 | 首次连接保持性能，失败后的等待允许降频 | STA 建连期间 `NONE`，成功后按业务切换 | PA 低，音频自检一次，显示进度 |
| 联网待机 | 没有会话、未在维护，能正常报到 | 动态 40～160 MHz，空闲允许自动轻睡 | `MIN_MODEM`，保留 STA | 音频挂起，时钟先亮后暗，超时息屏 |
| 准备对话 | 按键按下唤醒，松开判定有效短按 | 获取最高频与禁止轻睡锁 | 在建 WebSocket 之前切 `NONE` | 亮屏并显示连接中，开始恢复 Codec，PA 低 |
| 对话和短时恢复 | `busy()` 为真，含等待连接、听说、打断与有限重连 | 160 MHz，禁止轻睡 | `NONE` | 录放链路就绪，只有播放及必要排空时开 PA |
| 会话收尾 | 会话结束，等待旧连接销毁与音频停稳 | 保持会话保护，初始宽限 2 秒 | 收尾期间 `NONE` | 立即静音并停止上传，宽限期后挂起。期间按键可取消挂起 |
| 心跳、管理操作 | 报到、扫描、检测、保存、读写 Agent 参数 | 仅实际 I/O 短时保护，完成即释放 | 心跳先沿用 `MIN_MODEM`，扫描等按需切换 | 不开启音频，普通状态查询不点亮屏幕 |
| 故障或配网 | Wi-Fi 丢失、Agent 异常、手动配网 | 重试间隔允许省电，热点服务期间保护交互 | Agent 故障仍用 STA，配网时才开热点 | 关闭音频，显示原因和恢复入口，按第 7 节限时 |

时钟亮暗与 CPU 电源状态独立。进入时钟页即可让无线和音频省电，无需等满 60 秒。屏幕计时仅由本地有效操作、会话结束或需要提示的新故障重置。心跳、NTP 校时、网页轮询、同一故障重复探测不重置计时。

### 4.2 状态归属与并发约束

1. **对话优先级最高。** [Conversation::busy()](../YeeC3-Agent/components/agent/include/conversation.hpp) 包含 `pending_ || active()`。另设 `socket_running` 和 `audio_in_flight`，覆盖 `call` 已结束但 `run_socket()` 尚在关闭、最后一次读写还未返回的时间。`link.connected` 无法覆盖握手与销毁全过程。`voice_priority()` 用于让探测让路，不能单独决定电源状态。
2. **同一资源只有一个执行者。** 主任务持有应用 PM 锁并决定模式，网络模块串行执行 Wi-Fi 设置，`voice_io` 独占 Codec 启停和 PCM 读写。主任务保留立即拉低 PA 的静音通道。音频任务在重新拉高 PA 前校验会话代次、静音标志和播放状态，防止取消后旧任务把喇叭重新打开。
3. **异步动作需要确认。** 锁内读取状态、递增请求序号并发送通知，锁外执行驱动操作。使用独立的电源请求序号识别过期完成事件，沿用 `call.epoch()` 识别过期 PCM。后者在轮次中也会变化，不适合单独判断会话是否结束。旧挂起请求尚未执行时可撤销，若已执行则等完成后再恢复，不允许同时 open 和 close。
4. **异常出口走相同清理流程。** 主动结束、双击、鉴权失败、协议异常、断网耗尽、切配网、重启前都要取消遗留计时器、关闭 PA、停止音频并成对释放锁。维护、心跳与会话分别记录原因，退出其中一个不能释放另一个仍需的资源。

以下为策略伪代码。调用点放在状态事件和截止时间到达时，每次只应用实际变化的设置。

```cpp
// 仅表达优先级。设备 I/O 和等待确认都在 link.mutex 之外。
if (entering_portal || restarting)  return stop_voice_then_switch();
if (voice_requested || call_busy || socket_running || audio_in_flight)
    return require_voice_performance();
if (audio_warm_deadline_pending)    return keep_warm_without_capture();
if (!audio_suspended)               request_audio_suspend_once();
if (maintenance || probe_in_flight) return require_only_needed_io();
if (!audio_suspended)               return wait_for_audio_ack();
return apply_idle_policy(network_state, screen_deadline);
```

音频挂起完成前继续持有必要保护。若心跳恰逢宽限到期，也应独立下发挂起，避免慢 HTTP 拖住音频。正常报到可安排在会话结束后，与收尾共用一次唤醒。

<a id="audio"></a>

## 5. 保护第一句话与连续追问

### 5.1 Wi-Fi 切换和按键时序

修改 `components/network/wifi.cpp` 和 `include/wifi.hpp`，封装 `apply_wifi_ps()`。记录请求模式、实际模式、最后错误和当前 STA 代次。开机建连沿用 `WIFI_PS_NONE`，拿到 IP 且无会话时才切 `WIFI_PS_MIN_MODEM`。只在模式变化、Wi-Fi 重新启动或重新获取 IP 后调用，检查返回值并用 `esp_wifi_get_ps()` 核对。APSTA 配网期间单独处理。

- **按下**即唤醒、提升性能并点亮屏幕。若正在播报，优先执行本地静音，避免等网络确认才停声。待机按下只做可撤销的准备，长按、误触或按键抖动不得提前上传录音。
- **松开判定有效短按**后触发 `toggle_voice()`。先确认网络模式切换，再让音频任务恢复、网络任务建立 WSS，两者尽可能并行。`network_worker` 不能越过“模式已设置”的确认直接建连。若协议允许欢迎语，保证开始读取播放队列前音频已就绪。初期可把发送 `hello` 设为同步点，避免恢复过慢导致欢迎语堆满缓冲。
- **允许开口**要同时满足板端会话进入 `Listen`、本地 ADC 和 DMA 已稳定且可保留下一帧。当前 `choose_view()` 只看 `Phase::Listen` 就显示“请说”，需要再看 `capture_ready`。进入可说状态立即刷新界面，不能再等下一次 200 ms 刷新。记录首帧入队及实际发包时刻，不必等用户已经说出第一个字再出现提示。
- **会话结束**后保持 2 秒宽限用于快速重按，只保留已准备好的资源，不延长录音或上传。沿用断线恢复逻辑，在恢复窗口开始后约第 1 秒、第 4 秒尝试，最多两次，整个窗口限 15 秒。不要在两次尝试中间关闭音频再重开。
- **切换失败时优先保留对话。** 无法进入省电模式时维持可用模式并记录原因。切回 `NONE` 失败先在有效 STA 上重试一次，允许在实际网络模式下继续建聊并标记降级。若某路由器下反复掉线或首帧超标，临时对本次连接关闭待机省电，保留其他优化。首版不启用 `MAX_MODEM`，不降低发射功率。

建议延续当前短按一次即可对话的习惯。与[早期开发方案](ESP32-C3智能语音助手固件开发方案.md)中“息屏首按仅点亮”的设想不同，本方案选择一次短按同时唤醒和开聊。按住 1 秒至不足 3 秒松开仍查看 IP，满 3 秒仍进配网。保留当前约 35 ms 有效短按门槛、350 ms 双击逻辑和开机配网入口。

### 5.2 ES8311 和 I²S 挂起

将 [codec.cpp](../YeeC3-Agent/boards/xmini_c3/codec.cpp) 当前单个 `codec_open()` 拆成四个职责，在 `include/xmini.hpp` 暴露必要接口。驱动上下文保存 TX、RX、各接口句柄、音量、增益和状态。不要在每轮对话重新申请 DMA 和 I²C 设备。

| 建议接口 | 操作与完成条件 |
| --- | --- |
| `codec_init()` | 通过板级校验后尽早把 PA 置低，创建驱动资源、自检一次，进入可恢复状态。对部分初始化失败按创建顺序逆序清理 |
| `codec_resume()` | 保持 PA 低，创建一份新的单声道采样格式，调用 `esp_codec_dev_open()`，校验音量与增益恢复，验证采集，报告就绪。重复请求应无副作用 |
| `codec_suspend()` | 确认无旧读写，再将 PA 置低，清除播放与采集残留，调用 `esp_codec_dev_close()`，保留句柄供下次恢复。严格区分正常挂起与设备故障 |
| `codec_deinit()` | 仅在最终释放、不可恢复的驱动错误或单独验证完全停钟时使用。成对释放所属接口、通道和资源，不能删除 OLED 正在使用的 I²C 总线 |

**依据本机锁定的 `esp_codec_dev 1.5.11` 源码，实施时有四个容易遗漏的细节。**

1. `esp_codec_dev.c` 默认 `disable_when_closed=true`。`close()` 会先请求禁用 Codec，再请求停数据接口。`device/es8311/es8311.c` 在禁用时走静音与 `es8311_suspend()`。本项目配置 `es.pa_pin=-1`，外部 GPIO11 仍须由板级代码置低。当前 `speaker(false)` 受 `enabled` 限制，必须先静音再清标志，另设经过板型检查的强制关闭路径。
2. `platform/audio_codec_data_i2s.c` 的双向数据接口管理 TX/RX。单声道格式可能被驱动改写，每次重开重新构造 `fmt`。避免在 `close/open` 外再无条件重复 disable/enable。`open()`、`close()` 未完整向上传递部分底层操作的错误，需额外检查首次 I/O、PM 锁与波形。部分打开失败时先关闭清理，再允许一次重建，避免下一次 open 因残留的 opened 标志误报成功。
3. IDF 5.5.4 的 `esp_driver_i2s/i2s_common.c` 在启用、禁用通道时分别获取、释放 PM 锁。`i2s_channel_disable()` 会停 BCLK 和 WS，**不会单独关掉 MCLK**。分别检查 GPIO8、GPIO6 和 GPIO10。若挂起后 MCLK 仍有明显耗电，另做释放并重建两通道的对照，比较节省量、重开时延和堆碎片后再决定。避免直接改写时钟寄存器。
4. 现有封装读写等待参数为 1000 ms。取消时先静音、使旧帧失效，再等音频任务确认退出 I/O。不可在 `link.mutex` 内等驱动，超时不并发销毁句柄。只有在正常退出后才能重新初始化，重复失败时显示音频异常，保持管理页可用。

**音量为零时也应关功放。** 目前 `voice_io()` 在拿到播放帧时调用 `speaker(true)`，没有判断本机音量。建议本机音量为 0 时始终保持 GPIO11 为低，仍按原时钟消费下行帧，保证字幕、播放结束和追问时序一致。常用音量沿用用户设置，不强制调低。

### 5.3 处理旧采样、打断和音频恢复失败

`link.audio_ready` 和 `app_main.cpp` 的 `sound` 现在决定能否进入对话。建议区分“已通过自检，可恢复”“当前已开启”和“可采集首帧”。正常挂起仍让短按生效。若恢复失败，取消本次连接及遗留任务，清空队列并允许用户重试，不能永久卡在“连接中”或显示虚假的“请说”。

`CaptureQueue::clear()` 会重置 4 帧丢弃计数，`Conversation::begin()`、打断确认等路径又会触发清理。4 帧对应 80 ms 样本，实际排空时间取决于 DMA 已积累的数据。启动时可在握手期间预热并丢弃未经授权的旧采样，**不上传、不留存**。区分首次恢复和播完接话的清理，每次边界只执行一轮必要丢弃。若提前清理，须防止后续 `mic.reset()` 重复丢帧，以及等待握手时 DMA 再堆入旧音频。

保持 `response.audio.done → Drain → Tail → Listen` 和 `turn.cancel → turn.cancelled` 两条路径。尾音保护与旧帧清理会占用接话时间，不能靠提前显示“请说”来缩短指标。先测原版，再验证不同音量下播完 0、100、250、500 ms 开口，单独记录回声误识别、首字丢失与可接话时间。

<a id="sleep"></a>

## 6. 让 CPU 真正有时间休眠

### 6.1 将空闲轮询改成事件等待

| 任务 | 建议改法 | 必须通知的时机 |
| --- | --- | --- |
| `app_main` | 队列或任务通知等待最近期限，替代常驻 15 ms 轮询。按下期间局部 10～15 ms 采样判定松开和长按 | BOOT、网络变化、界面状态改变、亮暗屏到期、设备页超时、保存重启 |
| `voice_io` | 无会话时阻塞等待任务通知。第一版可保留会话内非收发阶段的 5 ms 等待，收发仍依赖 I²S 节拍 | 恢复、挂起、开始或取消会话、外设异常、配网退出。若进一步改造会话内阻塞，必须覆盖音频到达、排空和尾音截止 |
| `network_worker` | 无会话时等待 `next_check`、重试期限或任务通知。保留 `run_socket()` 内的发包节拍和超时 | 初始化完成、短按、手动检查、恢复网络、维护结束、心跳到期、重连时点、配网取消 |
| OLED | 状态切换立即刷新。活跃动画最多沿用 5 Hz，亮屏时钟按秒，暗屏按分钟，息屏不绘制 | 时钟同步、分钟变化、有效按键、音量或链路状态变化、显示恢复 |

任务句柄应在允许事件进入前准备好。`start_audio_workers()` 现在先创建任务、再设置 `worker_ready` 和 `link.checking`，改成阻塞后必须补一次初始化通知。等待前重读共享条件，避免检查与睡眠之间丢失事件。短按和双击这类需要计数、时序的输入用队列，不能合并为单个事件位。

时长使用单调时钟，保留现有 `uint32_t` 毫秒差值的回绕处理，或在新模块统一采用 64 位。NTP 仅影响日历。重连、断网 30 秒、3 秒长按、60 秒设备页等都要进入最近截止时间计算。注意 `connect()` 目前最多阻塞 30 秒，后台重试应由网络任务异步执行，不能使按键任务等同样长的时间。

### 6.2 GPIO9 唤醒与自动轻睡

1. [board.cpp](../YeeC3-Agent/boards/xmini_c3/board.cpp) 保留 BOOT 输入上拉。安装 GPIO 中断处理后，调用 `gpio_wakeup_enable(GPIO_NUM_9, GPIO_INTR_LOW_LEVEL)` 和 `esp_sleep_enable_gpio_wakeup()` 并检查返回。睡眠唤醒源和向任务投递的普通 GPIO 中断均需配置。仅设置唤醒源无法保证被长期阻塞的按键任务立即运行。
2. 低电平中断触发后暂时屏蔽重复中断，用 ISR 安全接口通知任务。任务检查真实电平，按下期间禁止再次轻睡，松开消抖后重新布防并回读一次。IDF 的 `gpio_wakeup_enable()` 会设置中断类型，同一脚避免再覆盖成双边沿。验证持续按住不会引发中断风暴、误双击或反复唤醒。
3. 若唤醒配置失败，禁用自动轻睡，保留按键轮询、Wi-Fi 省电及音频挂起。初期不启用全 GPIO 休眠禁用或实验性外设域断电。用示波器确认休眠期间 PA 低电平稳定、BOOT 可唤醒，且共享 I²C 恢复正常。
4. 保留原生 USB 调试能力。调试构建可启用 `CONFIG_USJ_NO_AUTO_LS_ON_CONNECTION` 防止连电脑时自动轻睡。该条件会改变测量结果，USB 主机连接状态也不能用来判定电池正在充电。

### 6.3 ESP-IDF 构建与运行设置

先让第 5 节音频可挂起、按键可唤醒，再开启自动轻睡。建议将策略放入 `components/power`，在对应 `CMakeLists.txt` 声明 `esp_pm`、`esp_timer` 等直接依赖，`main/CMakeLists.txt` 加入 `power`。引脚操作留在板级组件。已有 `sdkconfig` 的工作目录需要同步配置并检查生成的 `build/config/sdkconfig.h`，仅改 defaults 不能保证旧配置被覆盖。

```ini
# sdkconfig.defaults 的候选配置，保留原有 1 ms tick 精度
CONFIG_PM_ENABLE=y
CONFIG_FREERTOS_USE_TICKLESS_IDLE=y
CONFIG_FREERTOS_HZ=1000
CONFIG_FREERTOS_IDLE_TIME_BEFORE_SLEEP=8
CONFIG_ESP_DEFAULT_CPU_FREQ_MHZ_160=y
```

```cpp
// 示意。先创建锁并验证 GPIO 唤醒，再由应用统一配置。
esp_pm_config_t cfg{};
cfg.max_freq_mhz = 160;
cfg.min_freq_mhz = 40;
cfg.light_sleep_enable = wake_ok && auto_sleep_enabled;
const esp_err_t result = esp_pm_configure(&cfg);
// 失败时记录错误，回退到已验证的性能配置，继续提供按键和语音服务。
```

- 分两步验证。先设 `light_sleep_enable=false`，观察 40～160 MHz 动态调频，再开启自动轻睡。保留 1 kHz tick，避免原有 2/5 ms 等待换算成 0 tick。8 tick 是初始试验值，结合实际睡眠次数、拒绝率和电流调整。
- 启动时创建 `ESP_PM_CPU_FREQ_MAX` 和 `ESP_PM_NO_LIGHT_SLEEP` 锁。由同一任务按状态边沿获取、释放，失败时撤销已完成的部分操作。锁具备计数语义，不能每次刷新都获取。若无法保证对话性能，恢复固定 160 MHz 且禁用自动轻睡的配置。
- 由系统在空闲时自动决定入睡。联网状态不得直接调用 `esp_light_sleep_start()`。调试版用 `CONFIG_PM_PROFILING=y` 加 `esp_pm_dump_locks()` 检查待机时是否有 I²S、USB、Wi-Fi 或应用锁长期占用。对照电流波形判断实际休眠占比，发布版关闭高频诊断。

### 6.4 OLED 和管理页

在 `components/ui/oled.cpp` 增加 `set_display_power(bool)`。息屏发送 `0xAE`，成功后跳过 `render()` 和 `flush()`。唤醒时恢复对比度、使 `force=true` 并重绘 8 页，尽量在面板关闭时更新内容，最后发送 `0xAF`，避免闪现上轮字幕。I²C 失败时不更新成功标志，有限重试，必要时仅重新初始化面板。面板休眠仍可能有模块静态电流。

在 `app_main.cpp` 改用独立的最近交互时间。正常时钟 15 秒调暗、60 秒息屏，设备信息页保留完整 60 秒。异常页首次给出原因、IP 或操作提示，随后允许调暗和息屏，按键可重看。热点凭据应在配网有效期内随时可通过按键查看。音频恢复与 OLED 同用 I²C 时优先短音频事务，避免持有总线连续绘制多帧。

`web/index.html` 保留不可见暂停、手动刷新和检测期间短轮询。空闲状态页建议 15 秒一次，配置表单页只在切入、提交和手动操作时刷新，正常会话可保持当前刷新频率。`routes.cpp::status()` 缓存静态设备信息，按配置变更更新缓存，RSSI 复用近期采样。普通 HTTP 请求不重置亮屏计时，不长期持有性能锁。

<a id="network"></a>

## 7. 在线状态、断网与配网

### 7.1 先保住设备在线，再优化报到耗电

[服务端设备接口](../agent_server/app/api/routes/device.py)在识别出设备后更新 `last_seen_at`。[在线统计](../agent_server/app/core/devices.py)按活跃会话和最近 **65 秒**内有报到的启用设备去重。当前固件成功后约 **20 秒**再检查，支持心跳时跳过 `/healthz`。第一次瞬时心跳失败约 3 秒后重试，常规失败约 10 秒后再查。这里的在线窗口与聊天静默超时相互独立。

1. **第一版保留 20 秒。** 健康待机每小时约 180 次 POST，实际次数随请求耗时变化。保留初次完整检查、单次瞬时故障容忍、会话结束后及时报到。未返回 `heartbeat=true` 的兼容服务不能直接套用单 POST，也不能承诺服务端能按设备统计在线。
2. **修复按键撞上心跳的等待。** 当前 `check_service()` 和 `run_socket()` 都在 `network_worker` 里。`voice_priority()` 能跳过部分操作，但回调返回失败无法保证中断阻塞中的 DNS、TCP 或 TLS。`timeout_ms=1500` 也不代表两次请求全程只花 1.5 秒。记录 `probe_block_ms`，专门在心跳开始、握手中和读取响应时按键。
3. **给语音明确的优先权。** 建议把周期探测移到低优先级、单个在途的探测任务，语音任务不等待探测结果即可使用最近有效的服务状态发起正常鉴权建聊。探测结果附连接代次与配置代次，遇到新会话、切网、切配网或配置更新则丢弃过时结果，不能把主动让路记成掉线。已知令牌失效、未配置、正在写配置时继续阻止开聊并给出提示。首次检查尚未完成时最多保留一次有时限的按键意图，允许取消，超时后不自动开麦。
4. **限制两个 TLS 连接重叠。** 先量双握手时的最低内部堆和最大连续块。若内存不够，改成由请求持有者分步执行、在可退出点主动让路的串行探测，保留明文调试路径的兼容性。不要从另一个任务并发清理 HTTP 句柄。若分离探测不改善按键延迟，则保留原任务与优先级优化，减少常驻栈。
5. **再考虑减少报到。** 先测单次 HTTPS 报到的增量电量与耗时，后续可试 25 秒，要求漏报一次再加网络抖动仍留有余量，实测成功间隔控制在 55 秒内。现有 65 秒窗口下直接改到 60 秒容易误判离线。只有代理支持连接复用、空闲堆足够且实测有收益时，才保留 HTTP 客户端。连接失效需能及时重建。不得关闭证书校验来换速度。

用 `单次额外耗电量（mAh） × 每小时次数` 计算心跳给平均电流增加的 mA 数。例如一次实测增量若为 0.01 mAh，180 次/小时即增加 1.8 mA。该数仅举例，若用已包含心跳的整段电流计算续航，不能重复相加。

### 7.2 避免无网时反复开热点

| 场景 | 推荐动作 | 用户如何恢复 |
| --- | --- | --- |
| 初次开机、无有效 Wi-Fi | 立即开配网热点。无人连接 3 分钟后关闭，显示可再次进入的方式，进入按键等待 | 按 BOOT 重新开热点，保留首次免登录配网条件 |
| 曾成功配网，STA 重试耗尽 | 保留快速重试及现有自动配网提示。首轮无人连接热点建议开 30 秒，随后关闭并后台重试已保存 SSID。一次故障只自动开一次 | 路由器恢复时自动重连，短按立即试一次，长按 3 秒手动配网 |
| 手动进入或已有客户端 | 保留原有 10 分钟配网窗口，提交中不强关，超时前提示并允许主动延长 | 保存成功后沿用现有重启试连，未改设置则退出并尝试旧网络 |
| Wi-Fi 正常、Agent 不可用 | 保留 STA 和本地管理。网络类失败按 10、20、30 秒退避并加小幅抖动，认证或配置类错误降低检查频率，建议 60 秒 | 屏幕显示管理 IP 与原因，用户按键、手动检测或配置更新可立即复查。此类错误不进配网热点 |
| 无人处理、长时间离线 | STA 快速失败后以 15、30 秒为间隔后台重试。给单次连接设截止时间，限制重复扫描。重试等待时关闭音频并允许息屏 | 以可用网络恢复后 60 秒内重新可操作为验收条件，若超时应缩短等待或热点窗口 |

**不能只删掉 `portal()` 最后的 `esp_restart()`。** 当前流程默认靠重启恢复干净状态。改造时需同步处理以下路径。

- 将 `portal()` 改成有明确返回原因的限时流程，去掉超时必重启的行为。保存成功仍走原来 `pending → 试连 → promote / 回退 active`。无人超时或退出不写 NVS，不丢弃已保存网络，不重复触发启动配网快捷键。
- `start_ap()` 会将模式改为 APSTA，目前与普通 STA 共用的 `started` 标志没有在热点启动后置真。退出时要显式停热点并同步等待相应停止事件，清理客户端、定时器和网络位，切回 `WIFI_MODE_STA` 再连接。防止旧网络事件误触重试。校时服务只初始化一次或成对反初始化，避免重复 `esp_netif_sntp_init()` 引发失败。
- `stop_voice()` 会设 `portal_mode=true`，`enable_config()` 会设 `editable=true`，两者都需要退出路径。清除配网会话和授权状态，恢复正常管理鉴权。开机没走到音频初始化时，重连成功后要继续启动服务。运行中已启动则只恢复任务，避免重复创建。
- 断线重连、心跳失败和用户操作要分开计时。限制自动弹亮次数，禁止每次失败都重新开启热点或重新创建线程。AP 与重连窗口的具体秒数是首轮试验值，需通过第 9 节的恢复测试。

<a id="changes"></a>

## 8. 改动清单与发布顺序

下列路径默认相对 `YeeC3-Agent/`。建议每阶段单独构建、测量和回退。P0 至 P4 均沿用 AgentServer 现有协议。

| 批次 | 文件或模块 | 改动范围 | 回退方式 |
| --- | --- | --- | --- |
| P0 基线 | `components/diagnostics/{include/diagnostics.hpp,metrics.cpp}`、`main/voice.cpp`、`components/admin/routes.cpp` | 增加聚合计时、唤醒和故障统计，先测原版 | 关闭详细采样，保留错误计数 |
| P1 无线与屏幕 | `components/network/{wifi.cpp,include/wifi.hpp}`、`components/ui/{oled.cpp,include/oled.hpp,screen.cpp}`、`main/{app_main.cpp,voice.cpp}` | 待机切换、息屏恢复、异常页限时 | 分别恢复全程 `NONE` 或仅调暗 |
| P2 音频 | `boards/xmini_c3/{board.cpp,codec.cpp,include/xmini.hpp}`、`main/voice.{cpp,hpp}`、`components/agent/{include/ws_client.hpp,ws_client.cpp}`、`components/audio/{capture.cpp,include/capture.hpp}`、`components/ui/screen.cpp` | 挂起、恢复、消音、首帧确认，增加真实就绪状态 | 恢复音频常开，禁止音频在运行时轻睡，保留 P1 |
| P3 事件与轻睡 | 新增 `components/power/{include/power.hpp,power.cpp,CMakeLists.txt}`，修改 `main/CMakeLists.txt`、`sdkconfig.defaults`、`boards/xmini_c3/board.cpp`、`main/app_main.cpp`、`main/voice.cpp`、`components/agent/ws_client.cpp` | 事件等待、GPIO9 唤醒、状态边沿通知、调频和 PM 锁 | 先禁自动轻睡，再单独禁调频。按键中断不稳时恢复轮询 |
| P4 断线与管理 | `components/agent/{device_api.cpp,probe.cpp}`、`components/network/wifi.cpp`、`components/admin/{routes.cpp,include/admin.hpp}`、`main/{voice.cpp,app_main.cpp}`、`web/index.html` | 探测让路、有限热点、STA 恢复、网页降频 | 按模块恢复旧调度，保留配网与手动重试入口 |
| P5 可选设置 | `components/storage/{include/settings.hpp,settings.cpp,config.cpp}`、`components/admin/routes.cpp`、`web/index.html`、服务端单设备设置 | 管理页可选策略和单设备追问窗口 | 默认恢复均衡方案及原追问超时 |

### 8.1 两个可选档位

首版用编译开关进行分项试验，验收稳定后在设备管理页提供以下选项。容量和档位解耦，1000 mAh 版也能用均衡档。

| 参数 | 均衡档，建议默认 | 桌面时钟档 |
| --- | --- | --- |
| 屏幕 | 空闲 15 秒调暗、60 秒关闭 | 60 秒调暗并保持时钟，每分钟刷新 |
| Wi-Fi、音频、CPU | 按第 4 节区分待机与会话 | 沿用同一策略，保持管理页可用 |
| 设备报到 | 20 秒 | 20 秒 |
| 追问窗口 | 首版保留服务端当前值 | 保留服务端当前值 |

当前固件默认采用**桌面时钟档**：空闲 60 秒只调暗，不自动息屏。均衡档的 60 秒息屏策略仍保留在 OLED 驱动接口（`display_power`）中，后续可通过策略开关或管理页选项切换，无需改驱动。

持久化时建议在 `yee_voice` 命名空间新增独立的版本化 `power_v1` 键，只在用户保存时写入。现有 [settings.cpp](../YeeC3-Agent/components/storage/settings.cpp) 严格校验 `version==1` 和 `len==sizeof(Settings)`，直接扩展旧结构会让已保存的 Wi-Fi、Agent 配置读取失败。新键缺失或非法时回退默认，保留 `active/pending` 原样。同步覆盖恢复出厂设置、登录权限和旧版固件回退测试。

### 8.2 追问窗口单独试验

[服务端设置](../agent_server/app/core/settings.py)的静默默认值为 30 秒，可被运行配置、单设备配置覆盖。[pipeline.py](../agent_server/app/services/pipeline.py) 的 `idle_watch()` 会避开正在说话、正在处理的轮次和进行中的合成。[Session::tick()](../YeeC3-Agent/components/agent/session.cpp) 的 `Listen` 本地兜底则为 35 秒。两边计时起点有差异，不应简单相加。

在确认“回答结束后长时间等追问”占比高时，可先在 AgentServer 对单台设备将 `idle_timeout_s` 从 30 秒试调至 20 秒，仍由服务端基于语音活动结束会话。服务端给板端管理页使用的 `BOARD_CONFIG_FIELDS` 白名单目前不包含该字段，首版无需扩展接口。不要修改 VAD 断句时间，也不要在板端按音量自行停止上传。

例如每天 30 次会话都自然等待退出，每次减少 10 秒，相当于减少 5 分钟高性能时间。若等待时 100 mA、待机 8 mA，理论可省 `(100 − 8) × 5 / 60 ≈ 7.67 mAh/天`。主动退出的会话没有这部分收益。若慢速用户需要更频繁重新按键，恢复原超时。

<a id="tests"></a>

## 9. 怎样验证省电且仍然好用

### 9.1 电流与续航测量

1. **统一测量点。** 在电池供电路径测整板电流并同步记录供电电压，断开 USB 供电和调试器影响。记录电池规格、板卡批次、固件构建配置、音量、亮度、RSSI、路由器及 DTIM、服务器和使用脚本。调试日志先存 RAM，测试结束后读出。整板续航不能用 ESP32-C3 芯片睡眠电流或 USB 口电流直接代替。
2. **固定场景逐项对照。** 先基线，再依次只加入 Wi-Fi 待机省电、息屏、音频挂起、事件等待、调频、自动轻睡。每项测稳定待机至少 30 分钟、至少 3 组，覆盖正常报到。另测管理页开启、路由器断电、Agent 停服，每种故障记录全过程，不只取平稳段。
3. **测真实对话。** 固定扬声器音量和同一测试音源，区分建连、欢迎语、录音、思考、播报、追问、收尾。自建模拟服务做稳定复现，再用真实 Agent、WSS 和实际网络做端到端复核。分别测试音量 0、日常值、允许上限，观察 Wi-Fi 发射与大音量叠加时的电压最低值、失真和复位原因。
4. **积分计算。** `耗电量 mAh = Σ(电流 mA × 采样间隔秒) / 3600`。每轮能耗可按“按键到回到稳定待机”的完整区间统计。用“全天待机电流 × 24 + 额外事件耗电量”估算时，每个事件要扣除同时段原本的待机部分。电流仪要能覆盖待机小电流和射频脉冲，检查量程切换和串入压降。
5. **最后做两种容量的完整放电测试。** 记录首次无法完成正常对话的时刻、当时电压和是否复位，同时记录到设备关机的时间。以保持正常对话的时间报告可用续航。24/72 小时的固件稳定性测试可用稳定的电池模拟供电独立进行，不能当作单次充电续航。

| 同条件版本 | 稳定待机均流 mA | 心跳增量 mAh/次 | 短按释放到可说 P95 | 每次完整会话 mAh | 异常或复位 | 结论 |
| --- | ---: | ---: | ---: | ---: | --- | --- |
| 原版 0.3.1 | 待测 | 待测 | 待测 | 待测 | 待测 | 基准 |
| 仅 Wi-Fi 切换 | 待测 | 待测 | 待测 | 待测 | 待测 | — |
| 再加息屏 | 待测 | 待测 | 待测 | 待测 | 待测 | — |
| 再加音频挂起 | 待测 | 待测 | 待测 | 待测 | 待测 | — |
| 再加事件等待 | 待测 | 待测 | 待测 | 待测 | 待测 | — |
| 再加动态调频 | 待测 | 待测 | 待测 | 待测 | 待测 | — |
| 再加自动轻睡 | 待测 | 待测 | 待测 | 待测 | 待测 | — |
| 最终候选版 | 待测 | 待测 | 待测 | 待测 | 待测 | — |

### 9.2 体验和稳定性验收

下表是建议门槛。结合[固件验收清单](../YeeC3-Agent/README.md#acceptance)和[语音对话流畅性优化方案](ESP32-C3语音对话流畅性优化方案.md)分别保留已有要求及更高目标。各场景分别对照旧版，列出样本数、失败数、P50 和 P95。不得将未响应或失败样本直接丢弃。

| 测试场景 | 怎么测 | 通过条件或改进目标 |
| --- | --- | --- |
| 息屏唤醒 | 待机 1 分钟、10 分钟、1 小时后按键，覆盖心跳重叠、长按与双击 | 共 100 次有效短按无漏触、无重复建聊。按下至可见反馈 P95 ≤100 ms |
| 第一次开口 | 同网络、同欢迎语设置对比亮屏和息屏，各至少 50 次。以有效短按释放至首帧可保留为主指标 | 正常网络下息屏开聊相对原版新增 P95 延迟目标 ≤100 ms。WSS 新建、欢迎语、已连接接话分别统计，已连接可说目标 P95 ≤300 ms |
| 对话首音 | 已连接、无工具、普通短问答至少 30 次，同一录音时间轴测最后有效音节到喇叭首个有效回答 | 不劣于基线，首版至少 P50 ≤2.5 秒、P95 ≤5 秒，争取 P50 ≤1.3 秒、P95 ≤2 秒。首帧入队到出队 P95 ≤180 ms |
| 完整录放 | 共 100 轮含至少 20 轮追问，测试短词、停顿、0.2 秒短音、30 秒长回复及多音量 | 完整收发至少 98 轮，目标 100 轮。正常网络无新增截字、爆音、非预期欠载及丢帧，播放时长偏差 ≤1% |
| 打断与追问 | 连续打断 30 次，覆盖思考、播报、排空和取消确认，检查长回答后立即追问 | 按下至静音 P95 ≤150 ms，争取 ≤100 ms。无旧回答重放、错误开麦或重复追问。末音至可接话争取 P95 ≤150 ms |
| 在线与管理 | 正常待机 24 小时，后台关闭、开启分别测，强弱 Wi-Fi、不同路由器、单次心跳超时分别测 | 正常网络无误离线，鉴权和状态页可用，建议局域网状态查询 P95 ≤1 秒。故障时显示真实状态 |
| 断网及配置 | 路由器断电、恢复、Agent 重启、错误令牌、首次配网无人连接、切换失败回退、配置保存中断 | 热点按策略退出，没有循环重启。旧网络仍可用。网络和服务恢复且凭据有效后 60 秒内可操作 |
| 驱动与长稳 | 1000 次挂起恢复，24 小时混合通话与重连，另测 72 小时联网待机 | 无看门狗、异常重启、锁泄漏或持续内存下降。同状态空闲堆降幅 ≤5%，建议最低内部堆 ≥32 KiB、最大连续块 ≥16 KiB、任务剩余栈 ≥20% |

`first_audio_ms` 和 `first_play_ms` 起点均为收到 `request_text`，终点是首帧入队、出队。二者不包含完整断句、识别和喇叭出声时间。建议增加 `key_to_ui_ms`、`key_to_capture_ready_ms`、`codec_resume_ms`、`probe_block_ms`、`last_seen_gap_s`、实际 Wi-Fi PS 模式、挂起失败次数、各电源状态累计时长和最近一次降级原因。固件能记录成功报到的本地间隔，后台再核对真实 `last_seen_at`。状态时长不能冒充电流或实时电量。

### 9.3 回归测试与停止条件

- 新增 `tests/power_test.cpp` 并注册到 `tests/CMakeLists.txt`，用虚拟时间覆盖状态切换、毫秒回绕、重复通知、旧回调、锁配对、关停中重按和离线重试。扩展 `oled_driver_test.cpp` 检查息屏零刷新、唤醒全刷和 I²C 失败重试。
- 扩展 `conversation_test.cpp`、`core_test.cpp` 验证挂起不影响打断、追问和首次有效帧。扩展 `settings_test.cpp`、`web_test.js` 验证旧配置兼容、管理权限和前后台刷新。`test_agent_server.py` 覆盖报到及新旧协议。用 [Test-Host.ps1](../YeeC3-Agent/tools/Test-Host.ps1) 跑主机回归，用 [Build.ps1](../YeeC3-Agent/tools/Build.ps1) 做 IDF 编译和镜像检查。主机测试不能验证休眠电流和真实声音。
- 若新增按键无响应、首字丢失、播报中断、误离线或复位，先回退产生问题的单项，保留已通过测试的优化。若某项省电幅度小于测量波动且增加复杂度，暂不启用。
- 若语音全部达标但仍超预算，依次检查 PM 锁、MCLK、心跳握手、显示模块与板级静态电流。可用实验构建短时停 Wi-Fi 测整板底耗，仅用于定位。若硬件底耗已接近第 2 节预算，优先评估 1000 mAh 方案或下一版硬件，不继续牺牲对话质量。

## 10. 核对依据

项目代码链接见各节。[依赖锁文件](../YeeC3-Agent/dependencies.lock)对应 ESP-IDF 5.5.4、esp_codec_dev 1.5.11 和 esp_websocket_client 1.4.0。驱动行为另核对了本机 `$IDF_PATH/components/esp_driver_i2s/`、`esp_driver_gpio/`、`esp_pm/`、`freertos/Kconfig` 与工程 `managed_components/espressif__esp_codec_dev/`。这些目录由开发环境提供，改造应在项目组件中完成。

- Espressif [ESP32-C3 电源管理](https://docs.espressif.com/projects/esp-idf/en/v5.5.4/esp32c3/api-reference/system/power_management.html)与[睡眠模式](https://docs.espressif.com/projects/esp-idf/en/v5.5.4/esp32c3/api-reference/system/sleep_modes.html)，核对调频、Tickless Idle、锁和保持联网的条件。
- Espressif [GPIO 与 RTC GPIO](https://docs.espressif.com/projects/esp-idf/en/v5.5.4/esp32c3/api-reference/peripherals/gpio.html)与[原生 USB 控制台](https://docs.espressif.com/projects/esp-idf/en/v5.5.4/esp32c3/api-guides/usb-serial-jtag-console.html)，核对 GPIO9 唤醒能力和调试连接对轻睡的影响。
- Espressif [Wi-Fi 驱动](https://docs.espressif.com/projects/esp-idf/en/v5.5.4/esp32c3/api-guides/wifi.html)与[Wi-Fi API](https://docs.espressif.com/projects/esp-idf/en/v5.5.4/esp32c3/api-reference/network/esp_wifi.html)，核对 Modem-sleep、DTIM 和省电模式切换。
- Espressif [I²S API](https://docs.espressif.com/projects/esp-idf/en/v5.5.4/esp32c3/api-reference/peripherals/i2s.html)及 [SSD1306 数据手册第 10.1.12 节](https://cdn-shop.adafruit.com/datasheets/SSD1306.pdf)，核对停通道后时钟行为和 OLED 显示开关命令。

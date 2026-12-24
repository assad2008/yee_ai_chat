# YeeXiaozhi

YeeXiaozhi 是一套运行在 **Xmini-C3 原版 Wi-Fi 板**上的桌面语音助手。短按 BOOT，等 OLED 显示「请说」后提问。设备会显示识别结果和回答字幕，播报结束后可以继续追问。当前采用半双工对话，播报期间暂停上传麦克风音频，短按 BOOT 可以打断回答。除问答和工具查询外，还可以用语音调节音量、屏幕亮度、字幕、场景模式和 WS2812 彩灯，并查询设备状态与电池电量（以板卡实际硬件能力为准）。

| 模块 | 职责 | 开发入口 |
| --- | --- | --- |
| [YeeC3-Agent](YeeC3-Agent/README.md) · [0.3.3](YeeC3-Agent/CMakeLists.txt) | 设备配网、录音与播放、OLED 显示、按键控制、本地 Web 管理、硬件语音控制与场景联动 | [固件主程序](YeeC3-Agent/main/)、[板级驱动](YeeC3-Agent/boards/xmini_c3/)、[控制模块](YeeC3-Agent/components/control/)、[HTTPS 与 WSS 耗时诊断](YeeC3-Agent/README.md#tls-latency) |
| [AgentServer](agent_server/README.md) · [2.3.0](agent_server/app/core/version.py) | 语音断句、识别、模型对话、工具调用、设备语音控制、语音合成，以及设备与会话管理 | [FastAPI 入口](agent_server/app/main.py)、[语音处理](agent_server/app/services/)、[配置模板](agent_server/.env.example) |

设备通过 WebSocket 与自建 AgentServer 双向传输 16 kHz、16 位、单声道 PCM。每帧 20 ms，包含 640 字节音频和 16 字节[协议头](agent_server/app/core/protocol.py)。设备无需小智云激活。原厂固件使用的 Opus 协议与本项目不同，仅修改原厂服务地址无法接入。

> 固件适用于 16 MB Flash、ES8311 音频编解码器、128×64 SSD1306 OLED 的 Xmini-C3 原版 Wi-Fi 板。V3 和 4G 版不在支持范围内。服务端文档中的 BK7258 配置和唤醒词示例不适用于本板。

## 预览

<table>
  <tr>
    <td align="center" width="50%"><img src="board.png" alt="Xmini-C3 开发板" width="420"></td>
    <td align="center" width="50%"><img src="docs/oled-preview.png" alt="OLED 界面预览" width="420"></td>
  </tr>
  <tr>
    <td align="center">Xmini-C3 原版 Wi-Fi 板</td>
    <td align="center">OLED 界面</td>
  </tr>
</table>

## 先在电脑上验证

以下 PowerShell 命令均从 **YeeXiaozhi 根目录**开始。只做模拟联调时，无需开发板、ESP-IDF 或云端密钥。建议使用 Python 3.12，另需 CMake、Ninja、C 和 C++17 编译器。安装 Node.js 后，脚本还会测试设备管理网页。

```powershell
python -m venv .\agent_server\.venv
$python = (Resolve-Path .\agent_server\.venv\Scripts\python.exe).Path
& $python -m pip install -r .\agent_server\requirements-dev.txt
& .\YeeC3-Agent\tools\Test-Host.ps1 -AgentServer (Resolve-Path .\agent_server).Path -Python $python
```

[联调脚本](YeeC3-Agent/tests/test_agent_server.py) 在进程内启动测试应用，使用临时数据库和模拟语音服务。它检查设备鉴权、音频帧编解码和连续多轮对话。真实网络延迟、录音质量和扬声器效果需要上板验证。

## 启动 AgentServer

### 1. 准备配置

沿用上一步创建的 Python 环境。首次运行时复制模板，已有配置会保留。

```powershell
if (-not (Test-Path .\agent_server\.env)) {
    Copy-Item .\agent_server\.env.example .\agent_server\.env
}
```

编辑 `agent_server/.env`，根据用途选择运行方式。

| 用途 | 需要设置的参数 |
| --- | --- |
| 先验证连接 | 设置 `MOCK_PIPELINE=1`，用模拟识别、对话和合成检查收发流程 |
| 启用真实语音 | 设置 `MOCK_PIPELINE=0`，填写阿里云的 `ALIYUN_ACCESS_KEY_ID`、`ALIYUN_ACCESS_KEY_SECRET` 和 `NLS_APP_KEY` |
| 启用真实模型 | 使用模板默认的通义千问时填写 `LLM_API_KEY`。更换服务商时一并核对 `LLM_PROVIDER`、`LLM_BASE_URL` 和 `LLM_MODEL` |
| 设备鉴权 | 保留 `REQUIRE_DEVICE_TOKEN=1`，每台设备使用独立令牌 |

真实对话需要同时配置语音和模型服务。云端密钥仅保存在服务端。请勿公开 `.env`、`agent_server/data/`、设备令牌或整片 Flash 备份。

### 2. 启动并登记设备

在可信局域网中运行以下命令，服务监听本机所有网络接口的 8000 端口。只在电脑上调试时可将地址改为 `127.0.0.1`。

```powershell
Push-Location .\agent_server
try {
    & .\.venv\Scripts\python.exe -m uvicorn app.main:app --host 0.0.0.0 --port 8000
} finally {
    Pop-Location
}
```

1. 打开 [健康检查](http://127.0.0.1:8000/healthz)，确认 `ok` 为 `true`。真实模式下还应检查 `mock_pipeline` 为 `false`，且 `nls_configured` 和 `llm_configured` 均为 `true`。这些字段只反映配置状态，云端调用仍需实际对话验证。
2. 打开 [AgentServer 管理后台](http://127.0.0.1:8000/admin)。若未预设管理员且用户表为空，按页面提示创建首个管理员。
3. 在[设备管理](http://127.0.0.1:8000/admin/devices)中添加设备，保存生成的设备令牌。保持服务运行，另开终端进行后续操作。

## 构建 Xmini-C3 固件

已运行 YeeC3-Agent 的设备可以直接配网。需要构建时，在已激活 **ESP-IDF v5.5.4** 的 PowerShell 中执行以下命令。

```powershell
idf.py --version
& .\YeeC3-Agent\tools\Build.ps1
```

构建脚本只编译并统计体积，应用镜像为 `YeeC3-Agent/build/yee_xmini_c3.bin`。缺少本地字库时界面回退到英文。需要中文字幕时，使用已安装 Pillow 的 Python，运行 `.\YeeC3-Agent\tools\Build.ps1 -Font 'C:\Windows\Fonts\msyh.ttc'`，按实际情况替换字体路径。

首次上板前，请核对[板卡信息](docs/board-info.md)、[分区表](YeeC3-Agent/profiles/xmini_c3.csv)、当前启动槽及[原厂备份说明](firmware-backup/README.md)。应用镜像和整片 Flash 备份用途不同，不能混用。具体检查步骤见[硬件与构建](YeeC3-Agent/README.md#build)。

## 配网并完成第一次对话

1. **连接热点。** 首次启动且没有可用网络时，按 OLED 提示连接 `YEEAI-XXXX`，热点密码显示在屏幕上。运行中长按 BOOT 至少 3 秒可重新配网。
2. **配置 Wi-Fi。** 打开 [设备配网页](http://192.168.4.1/)，首次配网无需登录，直接进入「首次配网」页面。选择 2.4 GHz Wi-Fi 并保存，设备重启后，手机切回同一局域网。
3. **填写服务地址。** 浏览器访问 OLED 显示的设备 IP，用[板端管理账号](YeeC3-Agent/README.md#setup)登录后进入「服务连接」。填写设备可访问的 HTTPS 根地址或完整 WSS 地址，并粘贴原始设备令牌，无需添加 `Bearer`。按服务端 `SEND_GREETING` 设置匹配「等候服务端欢迎语」。
4. **开始对话。** 保存并重启后，设备会检查网络、服务和令牌。屏幕显示时间和「请按键说话」后，短按 BOOT，看到「请说」再提问。真实模式下可先问「今天星期几」，再追问「那明天呢」。

局域网调试时，假设电脑 IP 为 `192.168.1.20`，服务地址可填 `http://192.168.1.20:8000`，并在板端开启「允许 HTTP / WS 明文调试」。仅在隔离的测试网络中使用明文连接。设备上的 `localhost` 和 `127.0.0.1` 都指向设备自身。

## 语音控制与状态查询

在「请说」后直接说完整的句子即可（服务端按整句规则解析，不经过大模型）：

- **音量**：「音量调到五十」「大声一点」「静音」「恢复声音」「音量恢复到默认」「记住现在的音量」。
- **屏幕**：「亮度调到三十」「屏幕暗一点」「关屏」「亮屏」「关闭字幕」「显示字幕」「屏幕保持常亮」。
- **页面与场景**：「回到时钟」「显示设备信息」「打开日历」「显示西安天气」；「安静模式」「省电模式」「夜间模式」「学习模式」「睡眠模式」「故事模式」，以及「退出夜间模式」。
- **彩灯与电量**：「开灯」「呼吸灯」「彩虹灯」「把灯换成蓝色」「小灯亮度调到五十」；「电量还有多少」。彩灯和电池检测共用 GPIO2，同一块板只启用检测到的那一项。
- **播报**：「说慢点」「说快点」「恢复默认语速」「换成知小夏」「再说一遍」。

数值含糊（如“调到4.5%”“调到一百二”）或一句话包含多个操作时，设备会先追问，不会猜测执行。更多示例、场景上限与协议见 [YeeC3-Agent 的语音控制说明](YeeC3-Agent/README.md#voice-control)。

## 常见问题

| 现象 | 优先检查 |
| --- | --- |
| 忘记设备管理页地址 | 联网待机时按住 BOOT 满 1 秒、未满 3 秒松开，查看 OLED 上的 IP |
| 已取得 IP，仍提示检查 Agent | 先用同一局域网的手机访问服务的 `/healthz`，再检查防火墙、设备令牌和设备启用状态。使用 WSS 时等待设备校时 |
| 健康检查正常，按键后连接失败 | 检查反向代理是否转发 `/ws` 的 WebSocket 升级和鉴权头，同时放行 `/device` 和 `/device/agent-config` |
| 多台设备只显示一台在线 | 检查是否共用令牌。待机设备依靠周期报到维持在线，活跃会话数与在线设备数含义不同 |
| 对话能收发，但回答不随问题变化 | 检查服务端 `MOCK_PIPELINE` 和 `LLM_PROVIDER`，修改 `.env` 后重启服务 |
| 语音调音量或屏幕没生效 | 确认固件至少为 0.3.2、服务端至少为 2.1.0，且握手已协商 `control_v1`。一次只说一个操作，数值要明确。 |

## 设计与参考资料

- [硬件与驱动开发资料](docs/Xmini-C3_硬件与驱动开发资料.md) · 引脚、屏幕、音频与板型差异
- [固件开发方案](docs/ESP32-C3智能语音助手固件开发方案.md) · 系统设计、功能规划与验收目标
- [语音对话流畅性优化方案](docs/ESP32-C3语音对话流畅性优化方案.md) · 断句、首音延迟与播放缓冲
- [硬件语音控制与场景联动方案](docs/ESP32-C3硬件语音控制与场景联动方案.md) · 语音指令、场景、参数与反馈规则
- [电池供电与固件省电优化方案](docs/ESP32-C3电池供电与固件省电优化方案.md) · 电源状态、音频挂起、轻睡与续航测量
- [AgentServer 对话理解与工具调用修复方案](docs/AgentServer对话理解与工具调用修复方案.md) · 2.1.0 的风险优先级、控制精度、路由与回归清单
- [OLED 页面预览](docs/oled-preview.png) · [板卡照片](board.png) · [实机验收清单](YeeC3-Agent/README.md#acceptance)

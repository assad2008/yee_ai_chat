# Yee Agent Server · 自研实时语音 Agent（WebSocket + 阿里云 ASR/TTS）

## 1. 这是什么

Yee Agent Server 是本项目的自研语音服务（当前 **2.3.0**，包含对话与工具调用第一至第三阶段的功能更新），对接 [YeeC3-Agent](../YeeC3-Agent/README.md) 固件（0.3.2，Xmini-C3 原版 Wi-Fi 板）。设备通过同一条 WebSocket `/ws` 上传 16 kHz / 16-bit / 单声道 PCM（20 ms 一帧），服务端完成端点检测、语音识别、模型对话、工具调用、设备语音控制和语音合成，再以 PCM 下行播放。运行时不需要 Agora / ConvoAI，也无需小智云激活。

> 本文档保留了早期 BK7258 / Beken 板的协议与部署示例（`bk_wss`、`beken_genie` 等）。这些内容描述兼容路径，**不适用于** Xmini-C3 的引脚、配网、唤醒词或按键操作；Xmini-C3 的实际行为以 [YeeC3-Agent README](../YeeC3-Agent/README.md) 为准。

```text
设备（YeeC3-Agent 0.3.2 / 兼容 BK7258）麦克风 PCM 16k/20ms
        │  WebSocket binary：16 字节帧头 + 640 字节 PCM
        ▼
Python Agent Server（本目录）
        │  端点检测（自适应 VAD，可回退 energy）
        ├─ 阿里云 NLS 实时识别（ASR，失败自动回退一次 REST）
        ├─ 风险评估 → 意图识别 → 设备控制 / 工具路由 / 多轮上下文
        ├─ 通义千问 / DeepSeek / OpenAI 兼容 / Ollama（LLM）
        │     └─ 工具：日期时间 / 农历 / 天气 / 空气质量 / 生活指数 / 预警 / 计算 / 节气 / 节假日 / 诗词成语故事 / 数学口算 / 联网搜索
        ├─ 回复审核 → 播放偏好与设备控制策略（control_v1）
        └─ 阿里云 NLS 语音合成（TTS，PCM 16k）
        │  WebSocket binary
        ▼
设备扬声器播放 / 字幕与动画 / 本机控制执行
```

**运行时不再依赖 Agora / ConvoAI。** 音频通道复用 WebSocket（`/ws`），服务端完全自己实现断句、ASR、LLM、工具与 TTS。

### 1.1 代码结构

```text
agent_server/
├── app/
│   ├── main.py            # 应用工厂 + lifespan，只负责组装各层
│   ├── cli.py             # 账号维护、preflight 等命令行入口
│   ├── api/               # HTTP/WebSocket 层
│   │   ├── dependencies.py / security.py
│   │   └── routes/        # health / device / websocket / admin / admin_auth / admin_devices
│   ├── core/              # settings、protocol、devices、control_policy、privacy、prompt_stages、runtime_settings、store、version
│   ├── services/          # asr / tts / llm / pipeline / device_control / voice_stream
│   │   └── voice/         # vad、endpoint_detector、noise_estimator、pacer、reply_stream、turn_manager
│   ├── agent/             # intent、device_intent、router、safety、tools
│   ├── integrations/      # 和风天气、qweather_auth、联网搜索
│   ├── knowledge/         # calc、lunar、solar_terms、cn_holidays、culture(+culture_data)、math_quiz、city_tz
│   └── web/               # /admin 前端（无构建，见 web/README.md）
├── tests/
├── scripts/
├── deploy/
└── data/                  # 运行时生成（gitignore）
```

当前 `tests/` 共 445 项测试（2026-12-22 全量通过）。依赖方向：`api` → `services`/`agent`/`core`，`services` → `agent`/`core`，`agent` → `integrations`/`knowledge`/`core`；`core` 不依赖其他层。

---

## 2. 为什么不是原来的 `/agent/start`

原来的 `/agent/start` 只是让 Agora 把一个 ConvoAI Agent 拉进 RTC 频道。
只要音频还在 Agora RTC 里，服务端就必须有 Agora RTC 客户端；Python 没有成熟的
官方 RTC SDK。因此本方案改用固件里已有的 `bk_wss` WebSocket 音频通道：

- 设备端：`bk_wss` 把麦克风 PCM 打成二进制帧发到 `wss://<server>/ws`
- 服务端：Python 直接处理 PCM，运行 VAD/ASR/LLM/TTS
- 设备端：把服务端返回的 PCM 帧直接写扬声器

固件只需要：

1. 打开 `CONFIG_BK_WSS_TRANS`；
2. 把 WebSocket URL 指向本服务；
3. 唤醒时调用 `beken_auto_run()`，关闭时调用 `beken_rtc_stop()`。

---

## 3. 固件协议

### 3.1 握手

设备连上 `/ws` 后发送：

```json
{
  "type": "hello",
  "config": {
    "version": 2,
    "firmware_version": "0.3.2",
    "audio": {
      "to_server": {
        "format": "pcm",
        "sample_rate": 16000,
        "channels": 1,
        "frame_duration": 20
      },
      "from_server": {
        "format": "pcm",
        "sample_rate": 16000,
        "channels": 1,
        "frame_duration": 20
      }
    }
  }
}
```

服务端必须回：

```json
{"type": "hello_response", "code": 200, "msg": "ok"}
```

设备端 `rtc_websocket_parse_hello()` 检查 `code` 和 `msg`，`code` 必须是 200。

`config.firmware_version` 是固件编译版本（当前为 `0.3.2`），服务端记录到对应会话和设备当前版本，后台设备列表显示“当前固件版本”、会话列表和详情显示“当时版本”；旧固件不发送该字段时留空并显示“—”。固件心跳 `POST /device` 也会在 `X-Yee-Firmware-Version` 头中携带同一版本。

### 3.2 音频二进制帧

每个 WebSocket binary message：

| 偏移 | 长度 | 字段 | 值 |
|------|------|------|----|
| 0 | 2 | magic | `0xF0D5`，小端 |
| 2 | 2 | flags | bit0 = CRC 有效 |
| 4 | 4 | timestamp | 毫秒，小端 |
| 8 | 2 | sequence | 递增 |
| 10 | 2 | length | PCM 字节数 |
| 12 | 1 | crc | CRC8，初值 `0xFF` |
| 13 | 3 | reserved | 0 |
| 16 | N | payload | PCM s16le mono 16 kHz |

20 ms @ 16 kHz = 640 字节 PCM，整帧 656 字节。

### 3.3 可选文本消息

- `{"type":"request_text","text":"用户说的话"}`：设备可显示用户字幕
- `{"type":"reply_text","text":"小艾的回复"}`：设备可显示回复字幕
- `{"type":"response.audio.done"}`：本轮音频已发送完毕，设备还需播完本地队列
- `{"type":"agent.config","config":{...}}`：设备唤醒后上报板子网页保存的语音设置（音色、语速、音量、角色模板、模型、思考模式），服务端应用并写入 `data/agent_settings.json`
- `{"type":"agent.config.applied","applied":[...],"ignored":[...],"stage_id":"...","policy_version":"..."}`：服务端回报本次实际应用的字段；旧固件回传的 `system_prompt` 会出现在 `ignored` 中，不会生效
- `{"type":"agent.command","action":"show_weather","reason":"user_show_display","silent":true}`：设备切回天气 + 时钟页面，并结束当前对话
- `{"type":"agent.command","action":"end_session","reason":"idle_timeout","silent":true}`：设备结束对话。`silent=true` 时不播放“再见”提示音（30 秒空闲超时用）；用户明确说“对话结束/不想对话/再见”时为 `false`
- `{"type":"agent.activity"}`：VAD 检测到用户开始说话，设备收到后重置本地 35 秒空闲兜底计时（无需回复）

固件在收到 `hello_response` 后会发送一次 `agent.config`；当前非
`CONFIG_BK_WSS_TRANS_NOPSRAM` 固件只处理 `hello_response`、字幕和
`agent.command`，`reply_text` 在 `CONFIG_SINGLE_SCREEN_FONT_DISPLAY` 下显示。
不发字幕也不影响语音。

### 3.4 对话状态（固件行为）

> 以下是早期 BK7258/Beken 固件的行为记录；Xmini-C3 使用 BOOT 按键启动和单块 OLED，语音控制与页面交互以 [YeeC3-Agent README](../YeeC3-Agent/README.md#voice-control) 为准。

- 只有“小艾小艾”会启动会话；唤醒后两块屏幕显示 `/genie_eye.avi` 眨眼动画。
- 服务端连续 30 秒没有新的用户语音/回复时发送 `end_session`（`AGENT_IDLE_TIMEOUT`）；固件另有 35 秒本地兜底。
- 对话结束后固件不再关闭屏幕，而是立即重绘天气 + 时钟/日期/农历页面。
- 说“屏幕显示”时服务端识别为显示命令（离线 Wanson 词表没有该词，必须先唤醒）；说“对话结束/不想对话/再见/拜拜”会结束对话。

### 3.5 设备控制协议（control_v1，固件 0.3.2 / 服务端 2.1.0）

`hello.config.capabilities` **同时声明 `control_v1` 与 `turn_v1`** 时启用；`hello.config.control` 上报 `features`（`audio`、`display`、`status`、`scene_basic`，以及按设备能力附加的 `led`、`weather_page`、`calendar_page`、`battery`）、`muted`、`revision`、`scene`。服务端只下发设备已声明且参数合法的功能。

- 控制命令仍使用 `agent.command`，额外携带 `request_id`、`turn_id`、`action`、`params`，以及可选的 `scope`（`preference` / `session` / `scene` / `boot`）、`persist`、`if_revision`、`ttl_ms`。设备只接受当前回合处于 `thinking` 阶段且 `turn_id` 匹配的命令，过期或旧轮命令返回失败结果而不结束连接。
- 设备执行后回 `device.command.result`：`request_id`、`turn_id`、`action`、`success`、`code`、`data`、`persistence`（`none` / `pending` / `saved` / `failed`）、`elapsed_ms`。成功时 `data` 按动作返回实际生效值（如音量原始值与百分比、静音、亮度、开关屏、场景、LED 状态、查询摘要）；失败码包括 `invalid_params`、`unsupported`、`forbidden`、`busy`、`stale_turn`、`expired`、`revision_conflict`、`duplicate_conflict`、`hardware_error`、`partial_failure`、`storage_error`、`cancelled`。
- 服务端按 `request_id + turn_id + action` 严格匹配回执并校验字段范围；超时或格式不符记为结果未知，不重复执行。设备端保留 30 秒请求去重表，同编号同参数重发返回缓存结果，同编号不同参数返回 `duplicate_conflict`，不会重复加减。
- 不需要口头回答的控制回合由服务端发送 `{"type":"control.complete","turn_id":...,"request_id":"...","next":"listen|home","notice":"..."}` 作为唯一终态；`home` 用于切页/场景并结束当次会话。旧固件不声明 `control_v1` 时保留不带 `request_id` 的 `show_weather` / `end_session` 兼容路径。

| 类别 | 动作（参数） |
|---|---|
| 音量 | `set_volume(percent)`、`adjust_volume(delta)`、`set_mute(enabled)`、`reset_audio`、`save_preferences(section=audio)` |
| 屏幕 | `set_brightness(percent)`、`adjust_brightness(delta)`、`set_screen(on)`、`set_captions(enabled)`、`set_display_policy(dim_s / off_s)`、`save_preferences(section=display)` |
| 页面 / 场景 | `show_page(page=clock|device|weather|calendar)`、`set_scene(name=normal|quiet|eco|night|study|sleep|story)` |
| 彩灯 | `set_led(mode / color / brightness / delta)`（固件上报 `led` 能力时） |
| 查询 | `get_status(section=audio|display|network|system|summary|battery)` |
| 仅服务端 | `change_speech_rate(delta=±50)`、`reset_speech_rate`、`select_voice`、`reset_voice`、`repeat_last_reply` |

参数校验在服务端 `app/core/control_policy.py` 与固件 `components/control/control.cpp` 使用同一套契约。音量百分比 0–100 映射到驱动原始值 0–80；亮度 1–100；自动调暗为 0 或 5–3600 秒；自动息屏为 0 或 10–7200 秒，两者都开启时要求 `dim_s < off_s`。带 `persist=true` / `scope=preference` 的修改写 NVS，`scope=session` 仅当前连接有效，`set_scene` / `set_mute` / `set_screen` / `set_led` 不持久化。具体说法、场景上限与限制见 [YeeC3-Agent 语音控制说明](../YeeC3-Agent/README.md#voice-control)。

---

## 4. 阿里云准备

### 4.1 智能语音交互（ASR + TTS）

1. 开通 **智能语音交互**；
2. 创建项目，选择中文/16 kHz 模型，记录 **AppKey**；
3. 创建 RAM 用户，授予调用 `CreateToken` 的权限，记录 **AccessKey ID/Secret**；
4. 把 AccessKey、AppKey、地域填入 `.env`。

```dotenv
ALIYUN_ACCESS_KEY_ID=...
ALIYUN_ACCESS_KEY_SECRET=...
NLS_APP_KEY=...
NLS_REGION=cn-shanghai
NLS_TTS_VOICE=zhixiaobai
```

服务端用 AccessKey 调 `CreateToken` 拿 NLS Token（缓存到过期前 60 秒），
再用 Token 调：

- ASR：`POST https://nls-gateway-cn-shanghai.aliyuncs.com/stream/v1/asr`
- TTS：`POST https://nls-gateway-cn-shanghai.aliyuncs.com/stream/v1/tts`

> 国内站 Token 域名是 `nls-meta.cn-shanghai.aliyuncs.com`，API 版本 `2019-02-28`；
> 国际站是 `nlsmeta.<region>.aliyuncs.com`，版本 `2019-07-17`。代码会按
> `NLS_REGION` 自动选择，`.env` 里也可显式覆盖。

### 4.2 大模型（二选一）

**通义千问（推荐，和阿里云同一套账号）**

```dotenv
LLM_PROVIDER=dashscope
LLM_API_KEY=sk-...
LLM_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions
LLM_MODEL=qwen-plus
```

**DeepSeek**

```dotenv
LLM_PROVIDER=deepseek
LLM_API_KEY=sk-...
LLM_BASE_URL=https://api.deepseek.com/chat/completions
LLM_MODEL=deepseek-flash
```

**本地 Ollama**

```dotenv
LLM_PROVIDER=ollama
LLM_BASE_URL=http://127.0.0.1:11434/v1/chat/completions
LLM_MODEL=qwen2.5:7b
```

---

## 5. 本地先跑通协议（不需要阿里云 Key）

```bash
cd agent_server
python -m pip install -r requirements-dev.txt
cp .env.example .env
```

`.env` 里先设：

```dotenv
MOCK_PIPELINE=1
DEVICE_TOKENS=test-token
SEND_GREETING=0
```

> `DEVICE_TOKENS` 会在首次启动时导入为“旧版设备”，所以本地模拟仍然可用。
> 正式接入建议登录 `/admin/devices` 添加设备并使用页面生成的 Token。

启动：

```bash
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

另开终端，模拟设备：

```bash
python scripts/fake_device.py --host 127.0.0.1 --port 8000 --token test-token
```

预期：

```text
server: {"type": "hello_response", "code": 200, "msg": "ok"}
server text: {"type": "request_text", "text": "你好小艾"}
server text: {"type": "reply_text", "text": "..."}
server text: {"type": "response.audio.done", ...}
received ... bytes, saved received.wav
```

`received.wav` 就是服务端发给设备的 PCM（mock 模式是提示音）。

运行单测：

```bash
python -m pytest -q
```

---

## 6. 接真实阿里云

把 `.env` 改成：

```dotenv
MOCK_PIPELINE=0
ALIYUN_ACCESS_KEY_ID=...
ALIYUN_ACCESS_KEY_SECRET=...
NLS_APP_KEY=...
NLS_REGION=cn-shanghai
NLS_TTS_VOICE=zhixiaobai
LLM_API_KEY=...
LLM_MODEL=qwen-plus
```

重新启动，用一段 16k 单声道 16-bit WAV 测试：

```bash
python scripts/fake_device.py --host 127.0.0.1 --port 8000 \
  --token test-token --wav test.wav --output reply.wav
```

服务端日志应出现：

```text
device hello: format=pcm rate=16000 ...
VAD utterance: 1.60 s
user: ...
assistant: ...
TTS ok: ...
```

如果 ASR 报 `40000001`，检查 NLS Token/AccessKey/AppKey；如果 TTS 返回 JSON，
把日志里的错误码对照阿里云文档。

> 调试技巧：`MOCK_PIPELINE=0` + `LLM_PROVIDER=mock` 表示**真实阿里云 ASR/TTS +
> mock 大模型**，适合先验证整机语音链路；填好 `LLM_API_KEY` 后再把
> `LLM_PROVIDER` 改回 `dashscope`。

### 6.1 Yee Agent Server 管理后台（板子后台为主，`/admin`）

日常设置请在板子后台 `http://<板子IP>/` 的“AI / 大模型配置”里改：音色、语速、
音量、角色模板、模型、思考模式。保存后存在板子 `d_ai_agent_params`，每次唤醒连上
WebSocket 会作为 `agent.config` 发给服务端，并写入 `data/agent_settings.json`。
角色模板正文由服务端受控发布，板子回传的旧“人设”正文一律不采用。

Yee Agent Server 管理后台使用**账号密码登录**：

```text
http://<服务器IP>:<端口>/admin
```

本机调试就是 `http://127.0.0.1:8771/admin`（按实际端口），会自动进入
`/admin/overview`。第一次打开时，如果 `data/admin.db` 还没有账号，页面会进入
“初始化管理员”：

- 若 `.env` 里保留了旧的 `ADMIN_TOKEN`，需要输入一次该 Token 才允许创建账号
  （防止迁移期间被人抢先初始化）；
- 也可以在 `.env` 设置 `ADMIN_USERNAME` / `ADMIN_PASSWORD`，服务启动时自动创建
  第一个超级管理员；这两项只在用户表为空时生效，之后以数据库为准。

登录后可以：

- **概览** `/admin/overview`：服务版本、运行时长、NLS/LLM/天气/搜索配置、活跃会话、今日会话/轮次；
- **设备** `/admin/devices`：添加设备并生成专属 Token，查看在线状态/上次连接/当前固件版本，按设备选择
  角色模板并配置音色、大模型参数、工具和对话行为；
- **大模型** `/admin/llm`：OpenAI 兼容的接口地址、模型名称、调用 Key、温度、思考模式，以及“测试大模型 API”；
- **音色与语音** `/admin/voice`：音色、语速、TTS 合成音量、TTS 音调，以及阿里云 AccessKey ID /
  Secret、语音项目 AppKey、地域；Secret 只写不回显；
- **提示词与工具** `/admin/prompt`：六套只读角色模板（通用版 + 学前/小学/初中/高中/大学）的选择与预览、
  单工具启用/禁用、工具总开关、欢迎语、空闲超时、历史轮数、默认城市/时区；
- **会话** `/admin/sessions`：按设备/日期筛选、分页查看，列表与详情显示该次会话的固件版本；点“查看”进入
  `/admin/sessions/<id>`，按时间顺序显示用户和小艾的一来一往；
- **审计** `/admin/audit`：登录成功/失败、改密、设置变更记录；
- **账号** `/admin/account`：修改密码，其他登录会话自动失效。

每个视图都是独立 URL，浏览器刷新、收藏、前进/后退都保持当前页面。页面路由和
JSON 接口分开：接口在 `/admin/api/*`（会话详情是 `/admin/api/sessions/<id>`），
页面在 `/admin/<view>`。

对话内容保存在 `sessions.db` 的 `messages` 表（用户语句和模型回复），会话列表
的“最后一句”和轮次仍然保留。旧版本创建的会话没有历史消息，详情页会显示
当时记录的最后一句。`sessions` 表的 `firmware_version` 列保存建连握手时的
设备固件版本，旧库启动时自动补列；旧固件或历史会话没有版本时显示“—”。

大模型、语音和角色配置保存在 `data/agent_settings.json`。NLS Secret 只有在你
从页面显式修改时才会写进去；没改过时继续从 `.env` 读取。AccessKey ID / AppKey
在页面上只显示掩码。角色模板是六套受控只读正文（通用版和五个学段），随代码发布，
不能从页面编辑；旧的自定义提示词文件和自由正文不再读取。

设备、设备 Token 和每台设备的独立配置保存在 `data/devices.db`。每台设备在
`/admin/devices` 里单独添加，Token 在添加时生成，也可以随时重新生成（旧 Token
立即失效）。`devices` 表的 `firmware_version` 列保存设备最近一次在 WebSocket
`hello` 或 `POST /device` 心跳头 `X-Yee-Firmware-Version` 上报的固件版本，旧库升级时
自动补列；设备列表和详情页显示当前固件版本，未上报时显示“—”。设备配置是“全局默认 + 单设备覆盖”：

- 新设备默认继承全局 AI 配置；全局页面改了，没覆盖的字段会跟着变；
- 在设备页保存后，保存过的字段成为该设备的独立配置，不影响其他设备；
- 设备网页保存音色/角色时，只写入这台设备的覆盖项（不再覆盖全局）；
- 点“恢复继承全局”可以清除该设备的全部覆盖项。

每台设备用哪个 Token，就使用哪份配置；服务端不需要知道设备的 MAC 地址。旧的
`DEVICE_TOKENS` / `DEVICE_TOKEN` 会在启动时自动导入为“旧版设备”，仍然可用，并可
在设备页继续改名、配置或重新生成 Token。`REQUIRE_DEVICE_TOKEN=1` 时，未注册的
Token 会直接被拒绝；本地调试可设为 0 免 Token 接入（此时使用全局配置）。

设备管理接口（需管理员登录，写操作需要超级管理员或运营角色）：

```text
GET    /admin/api/devices                 设备列表（含在线状态和配置摘要）
POST   /admin/api/devices                 {"name":"客厅小艾","device_id":"可选"} → 返回 token
GET    /admin/api/devices/{id}            设备详情、覆盖项、生效配置
POST   /admin/api/devices/{id}            {"name":"...","enabled":true|false}
POST   /admin/api/devices/{id}/config     保存设备配置；{"reset":true} 恢复继承全局
POST   /admin/api/devices/{id}/token      重新生成 Token（旧 Token 立即失效）
DELETE /admin/api/devices/{id}            删除设备（会话记录保留）
```

设备接入时把 Token 放在 `Authorization: Bearer <token>`（也兼容 `/ws?token=`）。
`/device/agent-config`、`/device/voice-test` 和 `/ws` 都会按 Token 找到对应设备，
会话列表里的设备 ID 也会显示为该设备的 `device_id`。

账号和登录会话保存在 `data/admin.db`；密码使用 scrypt 加盐哈希，登录态是
`HttpOnly` Cookie（默认 7 天有效、24 小时无操作过期）。旧的 `X-Admin-Token` 仍可
给脚本使用，但网页不再使用；把 `.env` 的 `ADMIN_TOKEN` 留空即可完全关闭。

如果通过反向代理或端口转发访问，登录/初始化时提示“请求来源不匹配”，说明
代理改写后的 `Host` 与浏览器 `Origin` 不一致。优先确认代理是否传递
`Host` / `X-Forwarded-Host`；也可以在 `.env` 显式放行：

```dotenv
ADMIN_ALLOWED_ORIGINS=https://agent.example.com,http://192.168.1.10:8000
```

修改后重启服务。浏览器同源请求（`Sec-Fetch-Site: same-origin`）本身会被信任，
该配置主要用于旧浏览器或特殊代理。

忘记密码或需要恢复账号：

```bash
python -m app.cli list-users
python -m app.cli reset-password --username admin
```

前端源码在 `app/web/`（HTML + CSS + 原生 ES Module，无构建步骤），目录结构和
本地调试方法见 `app/web/README.md`。

服务端**全局**设置保存在 `data/agent_settings.json`，优先级高于 `.env`；点“恢复默认”回到 `.env` 的初始值。设备页或板载页面推送的音色、语速、模型等按设备覆盖写入 `data/devices.db`，不再改写全局；点设备页“恢复继承全局”可清除该设备的覆盖项。

### 6.2 工具调用（日期 / 农历 / 天气 / 计算 / 节气 / 节假日 / 诗词成语故事 / 数学口算 / 联网搜索）

服务端最多注册 12 个 function calling 工具（基础 8 个，和风天气 3 个，联网搜索 1 个，均按配置启用）：

| 工具 | 作用 | 数据来源 |
|------|------|----------|
| `get_current_datetime` | 当前日期、时间、星期、时区；支持城市或 IANA 时区 | 服务器时钟 + `AGENT_TIMEZONE` |
| `get_lunar_date` | 公历转农历、干支生肖、传统节日 | `lunardate`（1900–2099） |
| `calculate` | 数学表达式、单位换算 | 本地安全 AST 求值 + 单位表 |
| `get_solar_term` | 二十四节气日期和时间 | 本地天文计算（UTC+8） |
| `get_holiday` | 法定节假日、调休上班、放假天数 | 内置国务院 2026–2027 安排 |
| `get_culture_content` | 古诗词、成语故事、睡前故事 | 本地语料库 `app/knowledge/culture_data/*.json` |
| `math_quiz` | 数学口算游戏：出题、判题、计分 | 本地出题，按 WSS 会话保存状态 |
| `get_weather` | 当前天气 + 未来 3 天预报 | 和风天气（配 API Key 或 JWT 时）或 Open-Meteo（免 Key） |
| `get_air_quality` | AQI、污染等级、主要污染物、PM2.5 | 和风天气 `/v7/air/now`（需凭据） |
| `get_life_index` | 穿衣、紫外线、运动、感冒等生活指数 | 和风天气 `/v7/indices/1d`（需凭据） |
| `get_weather_warning` | 当前生效的暴雨/高温/大风等预警 | 和风天气 `/v7/warning/now`（需凭据） |
| `web_search` | 联网搜索实时信息 | DeepSeek Search API |

说明：

- `AGENT_TOOLS=1` 开启（默认），`AGENT_TOOLS=0` 关闭。非模拟部署启动时创建一次工具注册表（构造过程不发外部请求），运行期在后台切换 `tools_enabled` 或单工具开关**从下一轮对话立即生效，无需重启**；mock 模式不注册工具。
- `AGENT_TOOL_ROUTING=1`（默认）时，`decide_route()` 按整句任务与会话上下文返回 `direct` / `clarify` / `model` / `chat`。只有任务单一、参数明确且允许的工具才由服务端直接执行，模型只负责组织口语回答，少一轮 LLM 请求。可直连的是时间/日期、农历/节气/节假日、天气/空气质量/生活指数/预警、单位换算与算术/百分数、活动中的口算游戏、诗词成语/睡前故事和联网搜索。几何题中的“几度”、运动会获奖的“运动”、戴口罩的“空气”、写作请求等不会误触发天气或生活指数。
- 路由不猜参数：城市未知、存在多座城市、复合请求（“查天气，再算 5 加 6”）、表达式无法安全转换、搜索词为空或口算答案含糊时保留候选工具交给模型或先澄清；直连结果还会检查是否覆盖用户问题（如预报城市与天数、故事/诗词正文），不完整时不直接据此作答。
- 会话只保存经核对的最小结构化摘要：天气（城市、目标日期/天数，90 秒内）、算术（最近结果与单位，45 秒内）和 `MathQuiz` 当前对局（30 分钟 TTL）。支持“那明天会下雨吗”“上海呢”“那后天呢”“再加四”“再加百分之十”等连续追问；换人、断连、话题切换或过期后清除，不从模型自然语言里猜数字或城市。
- 一次用户语音可能需要多轮 LLM 请求（工具调用 + 最终回答）。
  `AGENT_TOOL_MAX_ROUNDS=3` 控制最多请求几次，最后一轮会强制 `tool_choice=none`
  直接回答，避免无限调用工具。直连路径只需要一次组织回答的请求。
- `calculate` 使用 AST 白名单求值，不会执行任意代码；支持四则运算、乘方、开方、三角函数（弧度）、对数、阶乘等；百分数、相对增减和取余按语义转写（`50%乘以80` → `(50/100)*80`，`200增加10%` → `200*(1+10/100)`，`10除以3的余数` → `10 % 3`；Python 表达式中 `%` 仅表示取余）。“一百二”等歧义中文数先追问。单位换算支持长度、重量、温度、面积、体积、速度、时间、数据量和压力，并接受中文单位名（公里、斤、摄氏度、GB 等）。
- `get_solar_term` 用天文公式计算 1900–2100 年的二十四节气（UTC+8，误差约几分钟）；不传年份时额外返回今天所处节气和下一个节气。
- `get_holiday` 内置国务院 2026–2027 年节假日和调休安排，支持按年份或日期查询；数据是静态表，每年通知发布后需要更新 `app/knowledge/cn_holidays.py`。
- `get_culture_content` 的 `kind` 取 `poem` / `idiom` / `story`，可按 `title`、`author`（仅诗词）或 `keyword` 查找；都不传时随机推荐，并避免最近 4 条重复。语料在 `app/knowledge/culture_data/`：`poems.json`（76 首，含 50 首从《唐诗三百首》挑选的五绝/七绝）、`idioms.json`（70 个成语故事）、`stories.json`（12 个原创睡前故事），按现有字段追加 JSON 即可扩充，无需改代码。古诗为公版作品，成语故事和睡前故事为本项目原创短文。“讲个睡前故事”“背一首静夜思”“讲守株待兔”走本地内容；只有“开启/进入故事模式”等明确口令才切换场景，原创故事（“编一个小恐龙的故事”）仍由模型生成；未收录的指定作品会说明无法核对原文。
- `math_quiz` 按 WebSocket 会话保存状态（`ToolContext.session_key`），默认每局 5 题、`easy/mixed`；支持 `start/answer/hint/next/stop/status`。答对自动下一题，答错一次给提示，第二次公布答案；`hint` 只给提示、不计答错；答案只保存在服务端，支持阿拉伯数字、中文数字与数值 `0`（`15`、`十五`），且只把整句明确答案计分（“我今年13岁”“12或13”不计分）。活动对局期间直接说“13”“下一题”“给个提示”“结束游戏”会被路由到对应动作；答案和题面只存服务端，会话结束时清理。每回合最多提交一次口算状态变更，变更先在单会话副本上暂存，回答成功交付前按对局版本原子提交。难度：`easy` 1–2 年级、`medium` 3–4 年级、`hard` 5–6 年级；题型：`add/sub/mul/div/mixed`。
- 天气默认使用 Open-Meteo，无需 Key。国内部署更稳可以配置
  [和风天气](https://console.qweather.com/) 的项目凭据，支持两种认证方式：
  ```dotenv
  # 方式一：API KEY
  QWEATHER_API_KEY=...
  QWEATHER_API_HOST=devapi.qweather.com

  # 方式二：Ed25519 JWT（kid / ProjectID / PKCS#8 私钥，支持 PEM 或纯 Base64）
  QWEATHER_API_HOST=abcxyz.qweatherapi.com
  QWEATHER_KID=...
  QWEATHER_PROJECT_ID=...
  QWEATHER_PRIVATE_KEY=...
  QWEATHER_TOKEN_TTL=3600
  ```
  服务端 JWT 模式用私钥本地签发 token 并以 `Authorization: Bearer` 发送，
  token 会缓存到过期前 60 秒自动续签；API KEY 模式用 `X-QW-Api-Key` 请求头。
  JWT 凭据优先于 API KEY，两者都未配置时用 Open-Meteo。和风天气失败时会自动
  回退到 Open-Meteo。
- `get_air_quality`、`get_life_index`、`get_weather_warning` 只在和风天气凭据配置后
  注册；三者复用 `get_weather` 的城市查询缓存（12 小时），空气质量/预警缓存 10 分钟，
  生活指数缓存 30 分钟。`get_life_index` 的 `types` 支持 1–16，不传默认
  `1,2,3,5,9`（运动、洗车、穿衣、紫外线、感冒）。
- 联网搜索使用 DeepSeek 官方 Search API
  （`POST https://api.deepseek.com/v1/tools/search`）。`LLM_PROVIDER=deepseek`
  时自动复用 `LLM_API_KEY`；如果 LLM 走代理或使用其他模型，单独配置：
  ```dotenv
  DEEPSEEK_SEARCH_API_KEY=sk-...
  ```
  DeepSeek Chat Completions 的内置 `deepseek_web_search` 服务端工具不能和普通
  function 工具同时声明，所以这里用同一搜索引擎的独立 Search API 作为
  `web_search` 工具，这样能和日期/农历/天气工具共存。没有可用 Key 时不会注册
  `web_search`，但日期/农历/天气仍可用。
- 两条工具调用路径（直连与模型 function calling）共用 `_run_turn_tool()`：检查当前回合、风险等级与授权、工具白名单和参数 JSON，按规范化参数在回合内去重（相同调用命中缓存、进行中的重复调用等待同一任务），口算每回合最多一次状态变更；外部工具共享从识别完成起的 6 秒累计预算（整轮到回答 12 秒），超时或上游错误返回稳定 JSON `{ok:false,error,code,retryable,tool}`，不重复请求同一已失败调用，也不把异常原文、密钥或完整上游响应交给模型。直连失败或结果不完整时退回模型路径。
- `AGENT_DEFAULT_CITY=西安`：用户只说“今天天气怎么样”时使用的默认城市。
- 完整工具结果不写入对话历史；历史里只保留用户原话和最终回复，以及上面提到的已核对短时上下文摘要。
- 验证：`GET http://127.0.0.1:8000/healthz`，`tools` 字段会显示是否启用、
  `web_search` 是否配置以及天气来源（`qweather` / `open-meteo`）。

---

## 7. 部署

### 7.1 systemd + venv

```bash
sudo useradd --system --home /opt/bk7258-wss-agent --shell /usr/sbin/nologin agent
sudo mkdir -p /opt/bk7258-wss-agent
sudo chown -R agent:agent /opt/bk7258-wss-agent

cd /opt/bk7258-wss-agent
sudo -u agent python3 -m venv .venv
sudo -u agent .venv/bin/pip install -r requirements.txt
sudo -u agent cp .env.example .env
sudo -u agent chmod 600 .env
sudo -u agent mkdir -p data
# 编辑 .env
```

安装 systemd：

```bash
sudo cp deploy/agent-server.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now agent-server
sudo systemctl status agent-server
curl http://127.0.0.1:8000/healthz
```

### 7.2 Docker

```bash
cp .env.example .env
mkdir -p data
# 如果容器内 UID 10001 无法写 data：
# sudo chown -R 10001:10001 data
docker compose up -d --build
docker compose logs -f
```

### 7.3 HTTPS / WebSocket 反代

Caddy（自动处理 WebSocket）：

```caddyfile
agent.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

Nginx：

```nginx
location /ws {
    proxy_pass http://127.0.0.1:8000;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_read_timeout 3600s;
}
```

设备使用：

```text
Agent 服务地址：https://agent.example.com
WebSocket：wss://agent.example.com/ws
Token：放在 WebSocket Upgrade 请求的 Authorization: Bearer <设备Token> 头里
```

只放行 80/443，不要直接暴露 8000。

---

## 8. 固件补丁（旧 BK7258/Beken 路径）

### 8.1 打开配置

`projects/beken_genie/config/bk7258/config` 增加：

```text
CONFIG_WEBSOCKET=y
CONFIG_WEBSOCKET_TLS=y
CONFIG_BK_WSS_TRANS=y
CONFIG_AGENT_WSS_URL="wss://agent.example.com/ws"
```

### 8.2 服务器 URL

`bk_wss_main.c` 里原本硬编码：

```c
websocket_cfg.uri = "wss://ai.aclsemi.com:9015";
```

改为从设备网页的 `d_ai_server_url` + `d_ai_token_id` 生成：

```text
http://192.168.10.55:8000  -> ws://192.168.10.55:8000/ws
https://agent.example.com  -> wss://agent.example.com/ws
ws://192.168.10.55:8000     -> ws://192.168.10.55:8000/ws
wss://agent.example.com     -> wss://agent.example.com/ws
```

Token 不再拼进 URL，而是作为 `Authorization: Bearer <token>\r\n` 放进
WebSocket Upgrade 请求头；服务端 `/ws` 同时兼容 query token 和 Authorization
头，固件现在优先用头。`http(s)://` 和 `ws(s)://` 两种写法都接受。

### 8.3 唤醒/关闭

`app_event.c`：

```c
#if CONFIG_BK_WSS_TRANS
    beken_auto_run();
#else
    agora_convoai_engine_start();
#endif
```

关闭同理调用 `beken_rtc_stop()`。

### 8.4 HTTP 配置页“停止 AI 会话”

`http_config_server.c` 的 `handle_ai_stop()` 在 `CONFIG_BK_WSS_TRANS` 下调用
`beken_rtc_stop()`。

### 8.5 设备自检与配置同步

- `POST /device` 除兼容字段外，还返回 `configured`、`nls_configured`、`llm_configured`、
  `voice`、`thinking`、`model`，供板子网页“检测 AI 配置”使用；Token 放在
  `Authorization: Bearer <token>` 头里。
- `GET /device/agent-config`（同样用 Authorization 头）返回当前生效的 `voice`、
  `speech_rate`、`volume`、`stage_id`、`stage_name`、`policy_version`、`llm_model`、
  `thinking`。板子网页每次打开 AI 页时调用它，合并进 `d_ai_agent_params` 并刷新表单。
- `POST /device/agent-config` 接收上述可写字段（其余字段忽略），写入这台设备的覆盖项
  并刷新运行配置。旧固件回传的 `system_prompt` 一律不生效，响应里通过
  `applied` / `ignored` 明确回报，不会改写全局或单设备角色。
- `POST /device/voice-test`（同样用 Authorization 头）请求体可带板子保存的
  `voice`、`speech_rate`、`volume`；用指定音色合成一句测试话并返回 WAV，板子下载到
  SD NAND 后通过扬声器播放，对应“测试语音”。

### 8.6 构建

```bash
cd bk_aidk
make bk7258_cp1 PROJECT=beken_genie -j8
make bk7258_cp2 PROJECT=beken_genie -j8
make bk7258 PROJECT=beken_genie -j8
```

OTA 包：`build/beken_genie/bk7258/encrypt/app_pack.rbl`。

> 板子网页“AI / 大模型配置”里的音色、语速、音量、模型、思考模式会保存到
> easyflash 的 `d_ai_agent_params`，唤醒后作为 `agent.config` 发给服务端；打开页面时
> 会先从服务端 `GET /device/agent-config` 同步，保存时会立即
> `POST /device/agent-config` 推送。这些值现在按设备保存到 `data/devices.db`，
> 只影响发送它们的那台设备；`.env` / 全局页面里的对应项只作为新设备的初始默认值。
> 角色由服务端六套模板决定，板子回传的旧 `system_prompt` 只会在响应 `ignored`
> 中标注，不会覆盖角色。

---

## 9. 设备配置与验收（旧 BK7258/Beken 路径）

1. 设备网页“Agent 服务地址”填 `https://agent.example.com`；
2. 登录 `/admin/devices`，点“添加设备”。Token 默认以脱敏形式显示；点“显示”查看完整内容，点“复制”可直接复制完整 Token。把它填到设备网页“设备 Token”；
3. 保存，重启/唤醒；
4. 对设备说“小艾小艾”，然后说话；
5. 服务端日志应依次出现：
   - `WebSocket /ws [accepted]`（Token 在 `Authorization` 头里）
   - `device hello: format=pcm ...`
   - `VAD utterance: ...`
   - `user: ...`
   - `assistant: ...`
   - `TTS ok ...`
6. 设备应能听到回复；说“再见”“对话结束”或“不想对话”停止会话；
7. 说完后 30 秒没有新对话，服务端日志出现 `conversation idle for 30.0 s, ending session`，设备屏幕回到天气/时钟页；
8. 对话中说“屏幕显示”，服务端日志出现 `voice command: show weather/clock page`，设备立即显示天气/时钟并结束会话；
9. 说“现在几点了”“今天农历几号”“西安天气怎么样”“搜一下今天的新闻”，服务端日志出现 `LLM tool call ...`，回复包含实时结果。

---

## 10. 配置项

| 变量 | 默认 | 说明 |
|------|------|------|
| `DEVICE_TOKENS` | 空 | 旧版设备 Token，逗号分隔；首次启动会导入为“旧版设备”。新设备请在 `/admin/devices` 添加并生成 Token |
| `REQUIRE_DEVICE_TOKEN` | 1 | 1 = `/ws` 必须使用已注册设备的 Token；0 = 允许免 Token 调试（使用全局配置） |
| `LOG_LEVEL` | INFO | 日志级别；`VOICE_TRACE` 明细需要 INFO |
| `LOG_FILE` | 空 | 可选轮转日志文件，如 `./data/agent.log`（10 MiB × 5）；空 = 只写 stdout/journald |
| `ADMIN_USERNAME` | 空 | 首次启动且用户表为空时创建的超管用户名；之后以数据库为准 |
| `ADMIN_PASSWORD` | 空 | 首次启动时使用的超管密码（至少 8 位）；只在建号时生效 |
| `ADMIN_TOKEN` | 空 | 旧版 `X-Admin-Token` 兼容；网页登录已改为账号密码，留空可关闭 |
| `ADMIN_SESSION_TTL_HOURS` | 168 | 登录 Cookie 最长有效小时数 |
| `ADMIN_SESSION_IDLE_HOURS` | 24 | 无操作自动退出小时数 |
| `ADMIN_LOGIN_MAX_FAILURES` | 5 | 同一 IP + 用户名连续失败多少次后锁定 |
| `ADMIN_LOGIN_LOCK_SECONDS` | 600 | 登录失败锁定时长（秒） |
| `ADMIN_COOKIE_SECURE` | `auto` | Cookie 是否加 `Secure`；auto 按浏览器 Origin 判断，代理误报时可设 `never` |
| `ADMIN_ALLOWED_ORIGINS` | 空 | 反向代理改写 Host 导致“请求来源不匹配”时，显式允许的来源，逗号分隔 |
| `ALIYUN_ACCESS_KEY_ID` | 空 | RAM AccessKey |
| `ALIYUN_ACCESS_KEY_SECRET` | 空 | RAM Secret |
| `NLS_APP_KEY` | 空 | 智能语音交互项目 AppKey |
| `NLS_REGION` | `cn-shanghai` | 地域 |
| `NLS_TTS_VOICE` | `zhixiaobai` | 发音人初始值，可在后台页面改 |
| `NLS_TTS_SPEED` | 0 | 语速初始值 -500~500，可在后台改 |
| `LLM_PROVIDER` | `dashscope` | dashscope/deepseek/openai/ollama |
| `LLM_API_KEY` | 空 | 大模型 Key |
| `LLM_MODEL` | `qwen-plus` | 模型名初始值，可在后台改 |
| `LLM_THINKING` | 0 | 模型思考模式初始值，默认关闭；后台可改 |
| `AGENT_TOOLS` | 1 | 是否启用日期/农历/天气/联网搜索工具 |
| `AGENT_DISABLED_TOOLS` | 空 | 初始禁用工具，逗号分隔；页面可按工具单独开关 |
| `AGENT_TIMEZONE` | `Asia/Shanghai` | 日期时间工具使用的时区 |
| `AGENT_DEFAULT_CITY` | `西安` | 天气工具默认城市 |
| `AGENT_TOOL_TIMEOUT` | 12 | 单个工具 HTTP 请求超时（秒） |
| `AGENT_TOOL_MAX_ROUNDS` | 3 | 每轮用户语音最多几次 LLM 请求（工具轮 + 最终回答） |
| `QWEATHER_API_KEY` | 空 | 和风天气 API KEY（`X-QW-Api-Key`）；为空用 Open-Meteo |
| `QWEATHER_API_HOST` | `devapi.qweather.com` | 和风天气 API Host，可用项目专属 Host |
| `QWEATHER_KID` | 空 | 和风天气 JWT KeyID（控制台上传公钥后获取） |
| `QWEATHER_PROJECT_ID` | 空 | 和风天气 JWT ProjectID（sub） |
| `QWEATHER_PRIVATE_KEY` | 空 | Ed25519 PKCS#8 私钥，PEM 或纯 Base64 |
| `QWEATHER_TOKEN_TTL` | 3600 | 本地签发的 JWT 有效期（秒，最长 86400） |
| `WEB_SEARCH` | 1 | 是否启用 DeepSeek 联网搜索工具 |
| `DEEPSEEK_SEARCH_API_KEY` | 空 | 独立搜索 Key；DeepSeek LLM 默认复用 `LLM_API_KEY` |
| `DEEPSEEK_SEARCH_URL` | `https://api.deepseek.com/v1/tools/search` | DeepSeek Search API 地址 |
| `WEB_SEARCH_TIMEOUT` | 12 | 联网搜索超时（秒） |
| `AGENT_STAGE` | `stage-general` | 角色模板（六选一），护栏由服务端组合 |
| `VAD_PROVIDER` | `adaptive` | `adaptive` = 去直流、底噪自适应、有效人声毫秒与短词收尾；`energy` = 旧均方阈值，用于回退 |
| `VAD_ENERGY_THRESHOLD` | 450 | 仅 `energy` 模式使用：未去直流的均方阈值，嘈杂环境调高 |
| `VAD_END_MS` | 300 | 普通句连续静音达到该时长后断句；旧 `energy` 模式可按回退配置设为 480 |
| `VAD_SHORT_END_MS` | 220 | “嗯、好、停、继续”等稳定短词的收尾静音；需文字证据 |
| `VAD_SLOW_END_MS` | 760 | 未完句保护上限，超时仍强制收尾；可在 650～900 间标定 |
| `VAD_MIN_SPEECH_MS` | 160 | 有效人声累计下限；低于该值按噪声拒绝，不再用帧数当毫秒 |
| `VAD_PREROLL_MS` | 300 | 起音前环形预录，避免漏掉第一个音节 |
| `VAD_TEXT_ASSIST` | 1 | 用云端中间文字辅助短词/未完句判断；无文字时仍按声学收尾 |
| `VAD_STALL_TIMEOUT_S` | 2.0 | 说话中上行中断超过该时长就强制收尾，避免把丢包当成无限静音 |
| `VAD_STATIONARY_REJECT_MS` | 3000 | 已起音的持续稳定电平（后启动的风扇/机器）超过该时长按噪声拒绝；0 关闭 |
| `NLS_ASR_INTERMEDIATE` | 1 | 请求 NLS 中间识别结果，供短词加速和未完句保护使用。最终转写仍以正式识别结果为准 |
| `ASR_DRAIN_TIMEOUT_MS` | 300 | 断句后等待实时识别发送队列排空的上限 |
| `ASR_FINAL_TIMEOUT_MS` | 800 | 发送 `StopTranscription` 后等待最终句的上限 |
| `ASR_FALLBACK_TIMEOUT_S` | 1.8 | 实时识别失败后单次 REST 回退的总预算 |
| `TTS_FIRST_AUDIO_TIMEOUT_S` | 1.5 | 首块语音超过该时间未到则结束本轮并保留文字 |
| `VOICE_PREFETCH` | 1 | 语音会话使用模型流式响应并提前合成首句，设为 0 后等待完整模型回答再开始合成 |
| `VOICE_STREAM_REPLY` | 1 | 阶段 B：新协议客户端按首句增量字幕和 PCM 提前播放；0 恢复完整文本路径 |
| `AGENT_TOOL_ROUTING` | 1 | 高置信请求由服务端直连对应工具（天气、搜索、计算、时间等），模型只组织回答；其余请求挂工具由模型判断。0 = 全部交模型判断 |
| `VOICE_TRACE` | 1 | 每轮语音在 INFO 日志打印 `VOICE_TRACE` 汇总和相对首帧的完整时间线；0 关闭 |
| `NLS_ASR_STREAMING` | 1 | 说话时持续送入实时识别，断句后只等待最终结果；失败自动回退一次 REST 识别 |
| `NLS_ASR_SILENCE_MS` | 1000 | 识别服务的内部断句静音；本地 `VAD_END_MS` 仍负责实际断句 |
| `NLS_ASR_WS_URL` | 地域推导 | 实时识别 WebSocket 地址，一般无需填写 |
| `NLS_TTS_STREAMING` | 1 | 使用 FlowingSpeechSynthesizer 流式合成，首帧约 250 ms；设为 0 改用 REST（两者不自动互切） |
| `NLS_TTS_WS_URL` | 地域推导 | 流式合成 WebSocket 地址，一般无需填写 |
| `VAD_MAX_SPEECH_MS` | 15000 | 单段最长 |
| `MOCK_PIPELINE` | 0 | 1 = 本地假 ASR/LLM/TTS |
| `SEND_GREETING` | 1 | 连接后是否主动问候 |
| `AGENT_IDLE_TIMEOUT` | 30 | 多少秒没有新对话就结束会话；0 = 关闭服务端空闲计时（固件仍有 35 秒兜底） |
| `TTS_PREBUFFER_MS` | 200 | 首个语音帧前预填给设备的音频量 |
| `TTS_BUFFER_LOW_MS` | 240 | 设备缓冲区低于该值就补发（估算值） |
| `TTS_BURST_MS` | 80 | 每次补发的音频长度 |
| `TTS_SEND_TICK_MS` | 20 | 缓冲区检查周期 |

---

<a id="voice-latency"></a>

### 10.1 语音响应优化与上线核对（1.9.0）

此版本兼容 YeeC3-Agent 0.2.0、0.3.0 与 0.3.1：0.3.0 起协商 `turn_v1/text_delta_v1/cancel_v1`，启用首句开播和同连接取消；0.3.1 增加核心 C 的接话恢复和诊断；0.2.0 自动走完整文本与断线打断。板端 0.2.0 的 2 帧起播、下行丢帧保护、关闭 Wi-Fi modem sleep 会进一步减少首音和设备侧抖动。

- **自适应断句（阶段 A）。** `VAD_PROVIDER=adaptive` 时，每帧先去除直流再计算 RMS、峰值和削波；用冷启动 300 ms 与近 3 秒低分位数估计环境底噪，起音阈值高于保持阈值。持续风扇、白噪声或直流偏移不会再被当成 15 秒长句。预录扩大到 300 ms，有效发声按毫秒累计，120 ms 的敲击会被拒绝，180 ms 的“嗯/好”可以提交。普通句静音 300 ms 收尾，明确短词 220 ms，未完句保护 760 ms。停顿中孤立的单帧响声不会重新计时，连续两帧人声会恢复收音并保留这两帧。管理后台「提示词与工具 → 断句与收尾」可调全局值，设备 API 支持单设备覆盖，均从下一轮聆听生效。`VAD_PROVIDER=energy` 保留旧均方阈值语义，可单独回退。可选安装 `webrtcvad` 增加人声证据；未安装时自动降级为能量+底噪，`/healthz` 的 `voice.vad_webrtcvad` 会显示 `false`。
- **实时识别。** `NLS_ASR_STREAMING=1` 时，说话期间把 20 ms 音频持续送入 NLS `SpeechTranscriber`；本地 VAD 仍负责起音、打断和断句。断句后只发送 `StopTranscription` 并等待最终句（实测约 180–250 ms），不再把整段录音重新上传（约 450–500 ms）。`NLS_ASR_SILENCE_MS=1000` 防止识别服务在句中短停时提前切句；实际断句仍由本地 VAD 决定。断句后发送队列排空最多等 300 ms、最终句最多等 800 ms，发送任务已退出时不会卡在 `queue.join()`；失败自动回退一次 REST 识别（1.8 秒预算）。默认开启 `NLS_ASR_INTERMEDIATE=1` 和 `VAD_TEXT_ASSIST=1`。中间结果到达后，如果又累计说了 300 ms 且没有新文字，旧结果不再参与断句。未收到可用文字时按普通句收尾，不额外等待。
- **轮次隔离。** 断句提交后暂停接收旧板上传，残帧计入 `isolated_frames`，不会生成虚假第二轮。旧 TTS/ASR 关闭放到后台，新一句不必等旧连接清理完；播放结束立即重新开放上行。每轮携带自己的 `turn` 状态，旧回调只能释放自己的句柄。说话中上行突然中断超过 `VAD_STALL_TIMEOUT_S`（默认 2 秒）会标记 `interrupted` 并强制收尾，不会把网络丢包当作静音。若一个后启动的风扇等稳定噪声已经误起音，持续 `VAD_STATIONARY_REJECT_MS`（默认 3 秒）且电平波动很小时会按噪声拒绝，并把该电平学习为新底噪，避免反复触发。
- **流式合成。** `NLS_TTS_STREAMING=1` 使用 `FlowingSpeechSynthesizer` WebSocket，首帧实测约 250 ms（REST 约 600 ms）。每轮回复建立一个连接，并在识别/模型等待期间完成握手；同一连接逐句复用。合成前会去掉模型输出中的 SSML/XML 标签，并跳过没有任何汉字、字母或数字的片段（纯引号、省略号、表情），避免 NLS 返回 `41020001 Please ensure input text is valid`；某个片段仍被判为文本非法时只跳过该片段，后续片段继续播放，字幕不受影响。发音人错误（`Engine return error code: 418`）和网络错误仍会结束本轮音频并保留字幕。流式与 REST 是启动时二选一，不会自动互切。
- **短首句提示。** 服务端在每轮系统提示后临时追加“先用一句不超过 15 个字的话直接回应”，不写入历史。首句更短，标点更早到达，TTS 更早起播。实测首句前缀从约 500–700 ms 降到约 300–390 ms。
- **发送水位。** 默认 `TTS_PREBUFFER_MS=200`、`TTS_BUFFER_LOW_MS=240`、`TTS_BURST_MS=80`、`TTS_SEND_TICK_MS=20`，设备队列通常不超过约 320 ms，为 Wi-Fi 突发留出余量。
- **历史实测（普通句使用 400 ms 收尾）。** 本机同一段 2.82 s 语音：最后有效人声→服务器首帧 `est_end_to_send` 从约 1.71 s 降到约 1.29 s；设备收到首帧约 1.34 s。剩余主要为 VAD 收尾 400 ms、模型首句约 300–500 ms。继续压低静音阈值容易截断儿童说话；再要进一步加速应做推测式模型或本地模型，而不是压缩传输。

- 听到起音时预取语音服务令牌。自适应模式普通句默认等待 300 ms 连续静音。回退到整段识别时，保留末尾 200 ms 静音。句中停顿不裁剪；检测到“我想/然后”等未完句时保护到 760 ms。用户习惯慢速讲话时，可把 `VAD_END_MS` 调到 600 或把 `VAD_SLOW_END_MS` 调到 900。回退到 `VAD_PROVIDER=energy` 时，配置恢复旧均方语义。
- 对话请求支持模型流式返回。遇到合适的标点先合成一段，模型继续生成后文。只在最终回答与预合成内容匹配时使用这段音频。工具参数和模型思考内容不会进入语音合成。若模型先输出过渡语再调用工具，丢弃的预合成片段也可能产生合成费用。
- 现有板端需要在音频之前收到完整字幕，因此首帧仍等模型回答确认。语音合成接口返回原始 PCM 时按块下发，整轮只使用一个发送队列、连续序号和一个结束事件。返回 WAV 时等容器完整后解析。试听接口仍返回完整音频。
- 语音识别、模型和合成客户端的空闲连接保留时间设为 60 秒。会话消息在后台按顺序写入 SQLite。

**更新已有服务**

1. 备份服务器的 `app/` 与配置。将本项目 `agent_server/app/` 的源码整体同步到对应目录，本次重点为 `services/asr.py`、`services/tts.py`、`services/pipeline.py`、`services/voice_stream.py`、`core/settings.py` 和 `api/routes/health.py`。保留线上 `.env`、`data/`、设备令牌和管理员数据。依赖清单未变，`websockets` 仍由 `uvicorn[standard]` 和 `requirements.txt` 提供。
2. 已有环境变量优先于代码默认值。确认 `.env` 包含 `NLS_TTS_STREAMING=1`、`NLS_ASR_STREAMING=1`、`VAD_PROVIDER=adaptive`、`VAD_END_MS=300`、`VAD_SHORT_END_MS=220`、`VAD_SLOW_END_MS=760`、`NLS_ASR_INTERMEDIATE=1`、`VAD_TEXT_ASSIST=1`、`VOICE_PREFETCH=1` 和上面的 `TTS_*` 水位。若网络或阿里云项目不支持流式接口，可单独设为 `NLS_TTS_STREAMING=0` 或 `NLS_ASR_STREAMING=0` 回退 REST。若希望快速日常问答，核对管理后台中该设备实际使用的模型和思考开关。无须关闭工具。
3. 在无活跃会话时按已有部署方式重启。Docker Compose 执行 `docker compose up -d --build agent`。使用第 7 节 systemd 示例的服务执行 `sudo systemctl restart agent-server`。二者只选当前部署使用的一种。
4. 查看 `GET /` 返回的 `version` 是否为 `1.9.0`，以及 `GET /healthz` 的 `voice.vad_provider`、`voice.vad_end_ms`、`voice.vad_short_end_ms`、`voice.vad_slow_end_ms`、`voice.prefetch`、`voice.tts_streaming`、`voice.asr_streaming`。开关都应为预期值。从设备重新开始会话，分别测试短问、停顿追问、长故事和天气工具。若流式接口异常，服务端日志会记录 `streaming ASR ...` 或 `TTS ...` 并自动回退；需要完整回退时恢复备份源码和原配置。

**定位慢在哪一步**

在 INFO 日志中按同一 `session` 和 `turn` 关联 `voice_turn` 与 `voice_first`。下表时间均为毫秒。

| 指标 | 含义 |
|---|---|
| `vad_tail_ms` | 检测到句尾时累计的连续静音时长 |
| `asr_ms` | 断句后提交录音至取得识别文本 |
| `setup_ms` | 识别结束至模型调用前的准备时间 |
| `llm_tools_ms` | 模型及工具全部轮次耗时，包含与预合成重叠的部分 |
| `tts_wait_ms` | 最终回答确认至服务器发出首帧的剩余等待，含发送开销 |
| `est_end_to_send_ms` | 估算的最后有效人声至服务器首帧发出时间。包含静音等待，不含实际上下行传输、设备缓冲和扬声器延迟 |

在 `agent_server` 下执行 `python -B -m scripts.bench_voice` 可复现串行与预合成两种流程的离线对比。使用模拟耗时、同一段回答和每组 5 次的中位数，无需密钥。线上请另外统计至少 30 轮短问的 P50/P95，并对照板端欠载和丢帧计数。

**查看一轮完整耗时**

`VOICE_TRACE=1` 时，每轮会在 INFO 日志打印两行：

```text
VOICE_TRACE session=3ee2243c turn=1 speech_to_first_frame_ms=1020 vad_tail_ms=400 vad_reason=silence forced_cut=0 voiced_ms=1000 vad_provider=adaptive vad_degraded=- noise_floor_dbfs=-61.2 speech_rms_dbfs=-18.4 clip_ratio=0.000 isolated_frames=2 last_voice_seq=1234 uplink_missing=0 asr_fallback=0 asr_queue_peak=3 asr_dropped_bytes=0 asr_fallback_reason=- asr_final_ms=237 asr_drain_ms=22 asr_final_event_ms=214 llm_first_content_ms=441 llm_first_prefix_ms=546 llm_full_ms=673 tts_first_audio_ms=254 answer_to_first_frame_ms=127 after_cut_to_first_frame_ms=-1 audio_done_ms=5800 frames=270 send_wall_ms=4780 asr_open_ms=181 tts_open_ms=208 uplink_to_vad_start_ms=171
VOICE_TRACE timeline session=3ee2243c turn=1 first_uplink=0 vad_start=171 last_speech=1671 vad_end=2071 asr_ready=181 asr_drain=2073 asr_stop=2073 asr_final=2287 llm_start=2287 llm_first_content=2728 llm_prefix=2833 llm_done=2960 reply_text=3087 tts_first_audio=3087 first_frame=3087 done=7867
```

时间线以本轮第一个上行音频帧为 0，单位毫秒。汇总行以估算的最后有效人声为基准：

| 字段 | 含义 |
|---|---|
| `speech_to_first_frame_ms` | **最后有效人声 → 服务器发出首个下行音频帧**；设备实际出声还要加网络、2 帧起播约 40 ms 和扬声器延迟 |
| `vad_tail_ms` | 本地 VAD 断句等待，普通句默认 300 ms |
| `vad_reason` | 断句原因：`silence` / `short_word` / `asr_sentence_end` / `silence_slow` / `interrupted` / `max_duration` / `noise_rejected` |
| `forced_cut` | 1 = 达到 15 秒上限的强制截断；此时 `speech_to_first_frame_ms=-1`，另看 `after_cut_to_first_frame_ms` |
| `voiced_ms` | 本轮累计有效人声毫秒，不含预录静音和尾静音 |
| `noise_floor_dbfs` / `speech_rms_dbfs` | 起音时的底噪估计和有效人声平均电平，便于现场校准增益 |
| `isolated_frames` | 断句提交后丢弃的旧上行残帧数；持续增长说明板端仍在补传 |
| `last_voice_seq` | 最后可信人声帧的 16 位上行序号，设备可据此回查本地采集时间 |
| `uplink_missing` | 本聆听轮估计的上行缺帧数（小范围前向跳号） |
| `asr_fallback` | 1 = 实时识别失败并使用了 REST 回退 |
| `asr_queue_peak` / `asr_dropped_bytes` | 实时识别发送队列峰值与积压丢弃字节；丢弃非 0 时必定回退 |
| `asr_fallback_reason` | 回退原因（超时、发送失败、最终句为空等） |
| `asr_final_ms` | VAD 断句 → 识别最终文本；实时识别通常约 150–250 ms |
| `llm_first_content_ms` | 模型请求 → 首个内容增量；反映模型首 token 延迟 |
| `llm_first_prefix_ms` | 模型请求 → 首个可合成短句；TTS 从这一刻开始 |
| `llm_full_ms` | 模型请求 → 完整回答确认 |
| `tts_first_audio_ms` | TTS 请求 → 首个音频块；流式合成约 200–300 ms |
| `answer_to_first_frame_ms` | 回答确认 → 服务器首帧；主要是 TTS 首块和预缓冲 |
| `audio_done_ms` | 最后有效人声 → 整轮音频发送完毕，可粗略看作回答时长 |
| `send_wall_ms` / `frames` | 首帧到结束的实际发送耗时与帧数；与 `frames × 20 ms` 明显不符时检查发送节拍/网络 |
| `asr_open_ms` | 本轮首个上行帧 → 实时识别连接就绪；越早开始越容易被说话时间掩盖 |
| `tts_open_ms` | TTS WebSocket 握手耗时；在模型/识别期间完成 |
| `uplink_to_vad_start_ms` | 首个上行帧 → VAD 起音；包含用户开口前的静音 |

查看：

```bash
# systemd
journalctl -u agent-server -f -o cat | grep -E 'VOICE_TRACE|streaming ASR|voice_turn|voice_first'

# Docker Compose
docker compose logs -f --tail=200 agent | grep -E 'VOICE_TRACE|streaming ASR|voice_turn|voice_first'
```

如果只想看汇总，执行 `grep 'VOICE_TRACE session='`；`VOICE_TRACE=0` 可关闭。设备端 `GET /api/status` 的 `first_audio_ms`/`first_play_ms` 可补上服务器不知道的网络和起播时间。

**日志位置**

- 默认只写 stdout/stderr，不生成文件：
  - systemd：日志进入 journald，用 `journalctl -u agent-server` 查看。持久化开启时在 `/var/log/journal/`，否则在 `/run/log/journal/`，重启后可能丢失。
  - Docker Compose：用 `docker compose logs` 查看；默认 `json-file` 在 `/var/lib/docker/containers/<容器ID>/<容器ID>-json.log`，可用 `docker inspect --format='{{.LogPath}}' bk7258-wss-agent` 查路径。
- 想固定到文件：在 `.env` 增加 `LOG_FILE=./data/agent.log`，重启后：
  - systemd 工作目录为 `/opt/bk7258-wss-agent`，文件在 `/opt/bk7258-wss-agent/data/agent.log`；
  - Docker 的 `/app/data` 映射到宿主机项目 `./data`，文件在 `./data/agent.log`；
  - 自动按 10 MiB × 5 轮转，`VOICE_TRACE` 和普通应用日志都在同一文件。

### 10.2 阶段 B：首句开播、增量字幕与同连接取消（1.9.0）

需要新固件在 `hello.config.capabilities` 中声明能力；服务端只在协商成功的连接上启用：

| 能力 | 作用 |
|---|---|
| `turn_v1` | `turn.state`、`turn.done`、`turn.error`、轮次号 |
| `text_delta_v1` | `response.text.delta` / `response.text.done`，首句 PCM 可在完整回答前下发 |
| `cancel_v1` | 设备发送 `turn.cancel`，服务端停止旧轮并回复 `turn.cancelled` |
| `playback_report_v1` | 预留：设备起播/欠载报告 |

**服务端路径。** `AGENT_TOOL_ROUTING=1` 时先按高置信关键词直连工具：命中后服务端执行工具，LLM 只拿到工具结果组织回答，因此首段文本仍可按 2～60 字切句，文字通过 `response.text.delta` 立即下发，TTS 按段串行合成、PCM 继续使用 20 ms 发送节拍。未命中或命中但无法唯一确定工具时，完整工具列表交给模型自行判断，这条路径不提前播放可能被工具结果推翻的内容。

**设备路径。** 新固件收到首个 `response.text.delta` 即进入缓冲/播放，不再要求完整 `reply_text`。播放中按键会本地静音、发送 `turn.cancel`、丢弃旧下行，收到 `turn.cancelled` 后在同一连接继续聆听。旧固件仍走 `request_text → reply_text → PCM → response.audio.done`，服务端保留完整兼容路径。

**相关开关：**

- `VOICE_STREAM_REPLY=1`：启用首句开播；设为 0 恢复完整回答路径。
- `AGENT_TOOL_ROUTING=1`：高置信请求直连工具并保留首句开播；其余请求挂工具交模型判断；设为 0 时所有请求都由模型决定是否调用工具。
- `VOICE_PREFETCH=1`：旧完整文本路径仍会提前预合成首句。

**回归。** `tests/test_protocol_b.py` 覆盖能力协商、早播、取消和工具路由；主机测试覆盖固件增量字幕、旧协议、同连接取消和四种新旧组合的端到端收包。

### 10.3 核心 C：接话恢复与音频调参（固件 0.3.1）

C 阶段先只做高收益部分，不引入全双工语音插话：

- **按键优先。** 语音按键会中止进行中的后台 `/healthz`、`/device` 探测；探测超时由 4.5/5 秒缩到 1.5/2.5 秒，避免“按了没反应”。
- **动态尾音。** 播放排空后按本轮峰值等待 120 ms（普通）或 160 ms（较响），替代固定 220 ms；DMA 残留默认清 4 帧。
- **增益可测。** 输入增益默认 30 dB，CMake 缓存支持 18/24/30 dB A/B，不改变 NVS 配置格式。
- **ASR 预热。** 每轮播放结束只刷新下一轮识别令牌，不提前向 NLS 送残音。
- **诊断补全。** 设备状态页新增 `tail_ms`、`stale`、`input_gain_db`；OLED 继续按 UTF-8 边界分页。
- **调参入口。** 固件根目录支持 `YEE_TAIL_QUIET_MS`、`YEE_TAIL_LOUD_MS`、`YEE_INPUT_GAIN_DB`、`YEE_STALE_FRAMES` 四个 CMake 缓存变量。

真机验收重点：播完 0/100/250/500 ms 接话的首字；18/24/30 dB 下的近讲削波与远讲识别；连续 100 轮和 24 小时资源曲线。

### 10.4 通信稳定性与采音可观测性（1.10.0）

- **可恢复的回合终态。** 内部合成失败不再被当成用户取消；同一回合只发送一次终态；已出字幕但无音频时在剩余预算内降级一次，已有声音时发 `audio.done` + `turn.error`，不从头重播。满队列取消、发送失败、100 B 断流和 4,096 B 大块都在有界时间内结束，旧帧不会串入下一轮。
- **取消与状态。** 分片消息中打断后丢弃旧消息直至 FIN；显式 `turn_id` 的过期取消只幂等确认，不再取消最新一轮；`finalizing` 让设备显示“识别中”并停传；空闲超时按握手协商；每轮播放峰值独立。
- **首音。** 纯闲聊（S0，且不含实时、计算、日期、搜索词）向模型传空工具列表以启用分句早播，工具依赖、上下文追问和受限轮次保持原路径；全文与流式共用服务端节拍器，流式 PCM 队列按可播放毫秒限长。
- **传输与诊断。** 所有 WebSocket 写入受 `WS_SEND_TIMEOUT_S` 约束；新协议上行按帧校验 640 B 与 CRC，异常帧计数；`VOICE_TRACE` 增加 `outcome`、早播原因、工具数量、异常帧和设备回执时间。`/healthz` 增加 `devices.talking`；设备状态补充采音丢帧/时延、空档、增益回读与 `playback.report`。
- **版本显示。** `GET /healthz` 与 `POST /device` 返回服务端 `version`，固件管理页的状态卡片可直接显示远程 AgentServer 版本。
- **新增配置。** `TTS_REPLY_QUEUE_MS`、`TTS_REPLY_CLAUSE_LIMIT`、`TTS_STALL_TIMEOUT_S`、`WS_SEND_TIMEOUT_S`，默认值见 `.env.example`。
- **升级核对。** 启动前执行 `python -m app.cli preflight`；`GET /` 返回的 `version` 应为 `1.10.0`，`GET /healthz` 正常。真机门槛（100 轮首音、接话、增益对照、24 小时）仍按[通信稳定性与采音分析](../docs/ESP32-C3语音聊天通信稳定性与采音清晰度分析.md)第八节执行。

### 10.5 对话理解、设备控制精度与工具调用修复（2.1.0）

2.1.0（2026-12-22）沿用现有 WebSocket / PCM 协议、角色模板、模型客户端和工具注册表，**未新增环境变量或数据库字段**；兼容旧固件，设备语音控制由 0.3.2 固件的 `control_v1` 提供。改动集中在 `services/pipeline.py`、`agent/{router,intent,device_intent,safety,tools}.py`、`services/llm.py`、`knowledge/math_quiz.py`、`services/voice/{endpoint_detector,reply_stream,turn_manager}.py`，并新增 `tests/test_repair_regressions.py`。

- **风险回复优先于语音退出、切页、控制和工具。** `process_utterance()` 在风险评估后先执行固定安全回复（S3、S2 及需澄清的 S1），不会先下发 `end_session` / `show_weather` / 硬件命令或调用工具；旧协议 `control.complete` 和 `agent.command` 同样受保护。非固定 S1 不提供工具、不早播、不预取，整段审核后再播。风险评估区分本人 / 他人 / 虚构与普通饮食语境：“我朋友说他不想活了”归为他人风险，“朋友陪着我，我现在想伤害自己”仍为本人风险，“我吃了很多苹果”不再被当作误服药物。换人语句先清空历史、口算和上下文，再记入新会话。
- **设备控制只执行完整、明确的整句。** 指令匹配要求“对象 + 动作 + 合法数值 + 可选单位”；“解释一下屏幕亮度”“调到50合适吗”“换成减法”“别告诉我答案”等解释、建议、否定或任务切换保持问答。“音量调到百分之百 / 100% / 五成 / 一半”分别解析为 100 / 100 / 50 / 50；`4.5%`、负数、101、`一百二` 等小数、越界或歧义值会追问，不再截断或取整。否定句（“不要静音”等）返回不操作；复合命令（“把音量调到40再把亮度调到30”）和没有上下文的“换成蓝色”先澄清。“讲个睡前故事”取内容，“开启故事模式”才切场景；“开启故事模式并讲个故事”会先问要哪一种。无目标增减（“再小一点”“再加四”）仅在 15 秒内最近一次成功调节同一目标且未换话题时继承，查状态/失败/取消不会建立控制上下文。
- **取消与迟到结果彻底失效。** 每回合记录 `owner_key`、截止时间、路由与提交状态；模型、工具、口算和发送任务登记到 `TurnState`。取消或换人后，旧任务即使在等待窗口内返回，也不能再调用工具、写正式历史、修改口算/偏好或下发成功播报；取消确认可能重复到达时按幂等处理，不取消最新回合。已发出的硬件写命令不假设可撤销，后续用状态查询重新核对实际值。
- **状态只在成功交付时提交一次。** 用户原话、助手回复、路由上下文摘要、口算变更和 `history_committed` 先暂存在回合对象，审核通过并确认可交付后才在 TTS/终态前提交。`math_quiz` 在单会话副本上执行并带版本号，交付前按 `session_key` 与版本原子提交；同一回合只允许一次口算状态变更，答错重答/重复 `next` 不会连续改题。内部失败不会重新执行已成功的工具或硬件命令，取消后也不写入可复述历史。
- **任务优先路由与上下文。** `decide_route()` 先识别整句任务，再补参数：几何题、写作、日常运动分享、戴口罩建议等不会误查天气/空气/生活指数；多城市、复合请求、未知城市、空搜索词交给模型或先澄清；单位换算、百分数、取余、明确日期（含“明年”“2027年1月1日”）优先直连。天气上下文保留 90 秒、算术 45 秒、口算沿用 `MathQuiz` 的 30 分钟 TTL，支持“那明天呢 / 上海呢 / 那后天呢 / 再加四 / 再加百分之十”；换人、断连、过期或话题切换后清除。
- **口算与内容请求能真正收尾。** 活动对局中整句数字（含 `0`、`十五`、`答案是十三`）只判一次，`hint` 只给提示不计错，“下一题 / 换一题 / 结束游戏 / 继续口算”各走明确动作，年龄或含多个候选数字的句子不计分；未开局时不会凭空创建对局。诗词、成语按标题核对，未收录时说明无法核对；睡前故事默认由本地语料返回正文，原创故事仍由模型生成。
- **工具调用统一入口与失败恢复。** 直连与模型调用共用 `_run_turn_tool()`：校验当前回合、风险授权、工具白名单、参数 JSON 与规范化参数去重；同一回合内相同调用共享结果/进行中任务，避免重复查询。外部工具共享 6 秒累计预算，整轮从识别完成起 12 秒；超时、限流、鉴权/配置、无结果、网络、参数非法等错误返回稳定的 `{ok:false,error,code,retryable,tool}`，不泄露异常原文或密钥。非法/被截断的模型工具调用不会进入历史；最后一轮仍不守约束或回答未完成时按失败收尾。
- **回答完整性与断句。** LLM 三条返回路径（流式、普通 JSON、流式请求收到整包 JSON）统一保留 `finish_reason`；`length` 截断、流被截断或分句队列满时不再提交历史，也不会把半句记成成功回答：尚未发声则提示“回答没有生成完整，请再说一次”，已有音频则停止并以 `turn.error` 说明；字幕与音频都不会重复。断句侧，“二加 / 100减去 / 二乘以 / 一百除以”等未完算式和“不用 / 先别”前缀等待到 760 / 520 ms，普通完整句仍按 300 ms（短词 220 ms）收尾。
- **运行期工具开关立即生效。** 非 mock 部署启动时即创建 `ToolRegistry`（构造不发外部查询），后台修改 `tools_enabled` 或单工具禁用列表后下一轮生效，无需重启；系统提示只列出本轮可用/禁用工具。`GET /admin/api/settings` 新增 `tools_configured`、`tools_available`、`tools_registry_ready` 三个状态字段。即使工具被禁用或配置未就绪，也不能通过重试、模型自选或搜索绕过。
- **可观测性。** `voice_turn` INFO 日志新增 `route_kind`、`route_reason`、`context_source`、`tool_name`、`tool_status`、`tool_ms`、`dedup_hit`、`finish_reason`、`history_committed`；`VOICE_TRACE` 继续输出耗时与时间线；风险、取消、直连与工具失败路径都在日志中可定位。`/admin/api/settings` 用 `tools_configured`、`tools_available`、`tools_registry_ready` 分别表示配置开启、实际可用和注册表已创建。
- **验证与升级核对。** 2026-12-22 在 `agent_server/` 执行 `python -B -m pytest -q`：**445 项全部通过**，包括新增的 [test_repair_regressions.py](tests/test_repair_regressions.py)（A01–C02）和原有安全、路由、工具、口算、取消、断句、流式与端到端管线测试。升级后执行 `python -m app.cli preflight`，确认 `GET /` 与 `GET /healthz` 的 `version` 为 `2.1.0`、`ok` 为 `true`，并核对 `tools` 与 `voice` 字段。回退时还原源码与 `.env` 即可，本版本不需要数据库迁移；更完整的修复背景与验收条目见[对话理解与工具调用修复方案](../docs/AgentServer对话理解与工具调用修复方案.md)。

### 10.6 工具调用与多样化对话第一阶段增量（2.2.0 基线）

沿用现有 WebSocket/PCM 协议、角色模板与设备控制白名单，按[工具调用与多样化对话功能扩展方案](../docs/AgentServer工具调用与多样化对话功能扩展方案.md)第 10.1 节完成第一阶段剩余缺口，未新增环境变量。

- **路由与内容匹配。** 诗词、成语只有命中本地已知题名或明确“背/念/成语故事”等表达才调用文化工具；`查西安天气`、`查今天日期` 与 `查静夜思` 分别进入天气、日期和诗词路径，原创故事（如“太空探险”）不获得工具。`来五道二十以内的加法题` 会解析题量、范围与题型，无法表达的范围/题量先澄清而不静默夹取。
- **候选工具与执行白名单。** 路由器给出的本轮候选会同时裁剪模型工具定义、系统提示中的工具列表和执行入口允许集合；禁用/关闭工具不进入模型候选。工具目录新增领域、只读属性、日期范围、所需服务与活动等元数据，保留内存参数去重并改为每轮不透明逻辑调用编号。
- **口算确认与活动状态。** “换成乘法 / 开始口算”等会清空进度的动作生成一个绑定当前 `session_key`、原局版本、完整参数与 30 秒单调时钟的 `PendingAction`；`好` 只消费一次，`算了` 取消，`我说的是除法` 替换参数后重新确认。新任务、换人、截断、风险回复、版本变化或过期都会使旧确认失效且不泄露旧提示。新增 `pause / resume / replay`：暂停保留题号与尝试次数，暂停中的数字不计分，`继续`/`我没听清` 不改题、不跳题、不扣分。
- **提交保护。** 口算判题先暂存在回合副本，成功回复、审核通过且版本匹配时才提交一次；模型异常、审核替换、版本冲突会丢弃暂存变更，冲突时改为播报当前题面而不是旧成绩；提交后的 TTS 失败保留已判结果，后续重播不再判分。
- **按日组合查询与控制加内容。** 天气计划按城市和目标日期逐字段核验，明日/后日请求只取对应目标日的预报，未来日期的穿衣建议由预报温度与降雨推导；未来空气质量明确说明接口只支持当前实况。多个只读任务共享工具预算、最多并发 3 项，单项失败或超时仍保留已查到的结果；多城市请求为每城建立独立子计划，按用户提及顺序合并、不共用最后城市摘要；无关话题会清除旧的天气/计算追问上下文。已实现“查北京明天的天气，再算一下5加6”和“一个明确设备动作 + 一个独立内容请求”（含条件式“调小一点再讲”需设备确认后才开始）。
- **诊断与隔离预演。** `turn_tool_calls` 新增 `arguments_digest / argument_keys_json / start_ms / end_ms / error_code`，`turn_traces` 新增 `query_incomplete_json / query_elapsed_ms / query_dedup_hits`（旧库启动时原位补列，旧记录仍可读），记录逻辑调用的真实可重叠时间段、查询阶段实际耗时和缺失项，不保存原始查询词。管理后台新增 `POST /admin/api/dialogue/preview-sequence`：只接受 `dry_run=true`、内置场景预设与最多 12 轮，使用全新内存会话运行正式路由与状态规则，不构造真实服务连接、不写会话库或设置；逐轮返回判定、原候选/生效工具、脱敏参数、诉求状态、调用次数、版本变化与模拟回复，并在 `/admin/dialogue` 提供连续输入界面。
- **单机验证。** 2026-12-23 在 `agent_server/` 执行 `python -B -m pytest -q`：**481 项全部通过**（新增 [test_query_plan.py](tests/test_query_plan.py)、[test_pending_action.py](tests/test_pending_action.py)、[test_mixed_control.py](tests/test_mixed_control.py) 与 [test_dialogue_preview_sequence.py](tests/test_dialogue_preview_sequence.py)）。本轮未连接真实模型、和风/Open-Meteo 网络、真实设备或开发板，真机验收仍按扩展方案第 11 节另行执行；回退时还原源码即可，新增诊断列可保留，旧代码不依赖这些列。

### 10.7 第二阶段：学习、娱乐与对话方式增量

按扩展方案第 2、5～7 节实现第二阶段的可本地验证部分，复用现有会话隔离、待确认、工具白名单、审核和暂存版本提交，未新增对外协议。

- **专项学习与诗词活动。** `MathQuiz` 新增 `max_result / carry_policy / borrow_policy / fixed_factor / reveal_policy / style`：支持二十/一百/一千内整数题、不进位/进位、不退位/退位、固定因数乘法口诀、应用题题干和 `add_count`（单局上限 20）、`review_wrong` 错题复习。`reveal_policy=on_request` 时连续答错仍保留当前题号与尝试次数，只给提示，明确说“公布答案”才揭示；判题仍是单次版本提交。
- **背诗与飞花令。** 新增会话内 `poetry_recite` 活动：同名作品（如《凉州词》王翰/王之涣）先按作者、首句或第几首消歧；逐句/连续多行按标点与空白归一匹配，漏字或识别不确定不静默跳句；支持提示、读原句、重播、暂停/恢复和按作品 ID/行号去重的飞花令；库外诗句标为“待核实，不算错”。补充“随机抽一句/上句接下句”、逐级提示（开头两字→首字→前三字）、`explain` 释义和“这首诗讲什么”路由。
- **成语、猜谜与汉字。** `idiom_game` 提供严格同字成语接龙和猜成语，新增“同音接龙”可选规则（依据审核词库的带声调拼音，忽略声调比较末字/首字音节；答错和无关词不接受，开局词不合法不重置）；新增审核接龙词库 [idiom_chain.json](app/knowledge/culture_data/idiom_chain.json)（46 个成语，40 个可保证至少 6 步的安全开局词）；开局条件不满足不开长局，合法词在库内无后继时说明词库限制、不扣分并允许换开局；猜成语的答案不进入公开快照。`riddle_game` 提供 1～10000 范围猜数字和 8 条有序幕/提示/解释的谜语。新增 [hanzi.json](app/knowledge/culture_data/hanzi.json) 30 个常见字的拼音、字义、组词和例句，`get_culture_content(kind="hanzi")` 与“日字怎么读/可以组什么词/什么意思”查询返回学习卡片。
- **英语陪练与单词。** `english_roleplay` 覆盖餐厅点餐、购物、校园问路、街头问路、自我介绍、机场和面试脚本，以及 `en_to_zh / zh_to_en / spelling` 单词练习；“这句什么意思”只解释并保持未完成步骤，“还是说英语吧”返回原英文步骤，支持“先聊完再纠错/现在纠正我”，明确不生成发音评分。情景与词汇位于 [english_data.py](app/knowledge/english_data.py)。
- **百科、每日知识与学习计划。** 新增审核百科题库 [encyclopedia_data.py](app/knowledge/encyclopedia_data.py)（恐龙、天文、历史、常识共 24 道真假题，带来源和解释；题/解析未揭晓前不进入公开快照）及 `knowledge_quiz`（一次一题、首错保留原题、二次错公布并推进、提示/公布/暂停/恢复/重播/停止、正确后立即解释并自动下一题；支持管理员已发布的自定义 `knowledge` 题目按主题进入）。新增每轮一条的“每日知识/历史上的今天”，日期无审核条目时明确不编造，可按“再说一条”换条并避免近期重复；新增“学习计划还有30分钟，要背古诗和口算”：按分钟分配至少 1 分钟/项、可“改成20分钟”重排、可查看/标记完成；授权档案且 `schedule` 开启时持久化，否则明确为会话临时计划。
- **互动故事与对话方式。** `story_adventure` 保存场景、背包物品、已确认事实和检查点；送出电池后不再出现在背包，天气/时间/搜索查询先由正常查询计划回答且不写入故事事实，支持重听、回退上一个选择和继续。新增会话内 [dialogue_modes.py](app/agent/dialogue_modes.py)（倾听、简洁、引导式学习、分步解释、探索原理、辩论/反向教学、角色扮演、英语、睡前轻声）：只保存当前会话方式，不把倾诉内容存为偏好；只有明确询问意见时才允许给建议。`explore` 强调先给最关键缘由再举例；辩论模式中孩子当老师时小艾只做学生、复述一处、每次只问一个澄清问题；记录只保存回复指纹用于表达去重提示，不把私密原文回注到后续系统提示。
- **内容资源工作流与后台。** 新增 [content_store.py](app/knowledge/content_store.py) 与 [admin_content.py](app/api/routes/admin_content.py)：`draft → validate → review(approved/rejected) → publish → immutable versions → rollback`（回退追加新版本，不覆盖历史；草稿可带校验问题保存但未通过不能审核/发布，重复/同名检查含内置资源与已发布内容），全部写操作需超级管理员/运营权限并审计；持久化到 `data/content_resources.json`。`/admin/api/settings` 与运行时配置新增 `activities_enabled`、`dialogue_modes_enabled`、`dialogue_max_sentences`、`dialogue_correction_timing`、`dialogue_allowed_modes`（新增 `explore`），管理页工具面板新增开关/默认句数/纠错时机/允许方式；页面“内置内容资源”新增草稿 JSON、校验、审核/驳回、发布/删除、版本回退操作（[content-admin.js](app/web/assets/js/views/content-admin.js)）。新活动均有独立工具白名单与会话清理；新活动提交失败/取消/换人不会污染会话或继承他人状态。
- **验证与边界。** 2026-12-24 在本机执行 `python -B -m pytest -p no:cacheprovider -q --tb=short`：**522 项全部通过**（含原第二阶段 18 项、第三阶段 11 项和新增 [test_phase23_completion.py](tests/test_phase23_completion.py) 12 项）。新测试覆盖内容版本/回滚/后台 API、百科活动与自定义题、学习计划分钟约束、每日知识去重与缺失日期、表达去重、同音接龙、汉字卡片、跨会话错题复习、临时偏好覆盖、多故事存档/自动存档/版本提示、课程规则/待办修改恢复/次日晨报、保留期清理/导出/在线会话绑定。未连接真实语音识别/合成服务、真实模型、真实设备或真实浏览器，未验证中英混读、发音表现、TTS 读音和真机时延；汉字卡片仅收录 30 个常见字，英语词库仍为本地审核的有限词表，不提供发音评分；第四阶段离线任务/外部集成不在本阶段范围。

### 10.8 第三阶段：授权档案、跨会话记忆与日常助手

按扩展方案第 8、9 节实现第三阶段的可本地验证部分，新增独立 `data/profiles.db` 及 `ProfileStore`（[profile_store.py](app/core/profile_store.py)），不读取或改写旧会话正文日志。

- **默认访客与短时绑定。** 新增 `profile_memory_enabled`（默认关闭）、`learning_records_enabled`（另行显式开启）、`story_saves_enabled`、`daily_assistant_enabled`、`profile_binding_ttl_s` 配置与 `.env.example`。只有管理员签发的设备/会话绑定（带 TTL）经服务端解析后才得到档案身份；昵称、角色或模型文本不能建立身份。绑定切换、撤销、过期、档案停用、换人或断连会清理内存历史、工具状态、待办确认与偏好注入；下一次读取回到 SQLite 权威记录。
- **数据分域与删除。** 新增 `profiles`、`profile_permissions`、`profile_preferences`、`practice_attempts`、`activity_saves`、`schedule_items`、`operation_receipts`、`profile_bindings`；`preferences / learning / story / schedule` 分项授权并支持过期时间。偏好、学习、故事和日程按档案隔离；删除偏好或档案后新会话不会恢复。故事存档用乐观版本；日程写入带操作回执，重复回执不重复落盘，批处理一次存储失败只影响该项并逐条回报实际结果。
- **偏好与记忆。** 管线只处理明确的“记住/以后/忘掉”等语句，支持称呼、喜欢的事物、出题主题和回答风格；普通查询或无关轮次不会把偏好注入模型（仅相关请求给最少字段），偏好读取直接来自 SQLite。后台可查看、添加、逐键或按范围清除。学习记录在活动/口算状态提交成功并通过常规回复审核后落盘，记录题目/活动、尝试序号、首答结果、技能、提示次数和可解释的当日汇总；跳过、识别不确定和技术失败不算答错；支持“我的学习记录”和“清除我的学习记录”。
- **故事存档。** 互动故事可显式“保存故事”，保存场景、背包、已用物品、事实和最多 8 个检查点；同一授权档案的新会话可说“继续上次的故事”，离开该档案或授权撤销时不能读取或恢复。存档不包含对话原文。
- **多存档、自动存档与版本提示。** 除默认存档外支持“保存到第2个存档”“读取/删除第2个存档”“查看故事存档”；`story_auto_save_enabled`（默认关闭）开启且档案 `story` 授权时，提交成功的互动故事自动写入“自动存档”，不覆盖手动存档；存档记录内容资源版本，恢复旧版本时保留原作品和事实并明确提示，缺失作品信息时拒绝静默加载，提示重选存档。存档不包含对话原文。
- **错题复习与临时偏好覆盖。** 新增 [review_queue.py](app/services/review_queue.py)：从授权的学习记录中按题目聚合未解决错题（最新结果仍为答错/公布），跳过、不确定和技术失败不计错；优先近期且多次答错的题，原表达式经规范化后载入 `MathQuiz.review_wrong`，跨会话“复习我的错题/复习错题”可复习原题，独立答对后移出队列。“这次别讲恐龙/这次别用航天举例/这次用海洋举例”等仅对当轮系统提示形成临时覆盖，不写回或删除 SQLite 中的长期偏好，下一轮恢复已保存偏好（新增测试覆盖）。
- **日程、待办、倒计日、阅读与晨报。** 支持一次说两件待办（按条保存、重复文本使用稳定操作 ID 去重、部分失败时分别反馈）；支持完成待办、“把读书改成读书二十分钟”原位修改、“恢复为待办/撤销完成”重新打开和撤销待办；课程表支持星期、节次、学期起止、单双周、例外日期和临时加课，新增 `POST /admin/api/profiles/{id}/courses/import` 整批导入与 `POST /admin/api/profiles/{id}/schedule/{item_id}/exceptions` 例外日管理；服务端倒计日按设备时区自然日计算，对已过去日期说明“已经过去、不顺延”；阅读记录区分“读到第几页”和“又读几页”。晨报只在授权档案明确请求时生成，组合天气、课程、待办、倒计日和阅读进度，支持“明天/后天/下周X有什么安排”按目标日期查询（次日天气仅在有对应预报日期时播报），先播最多三条并支持“还有吗”；天气失败不会阻断其余内容，不承诺离线闹钟/自动响铃。
- **后台管理、在线绑定、保留期与导出。** 新增 `/admin/api/profiles` 系列：建档/停用/删除（级联清理）、分项授权、短时绑定与撤销、偏好读写删、按范围清理记忆、查看学习/故事/日程和日程增改取消/批处理。新增在线会话列表 `GET /admin/api/profiles/online-sessions`（仅返回会话键/设备/启动时间，不返回会话正文），管理页可直接一键绑定；“个人档案与授权”面板支持查看/删除/添加偏好、添加待办、完成/取消日程、粘贴 JSON 导入课程表、下载导出 JSON。新增 `GET /admin/api/profiles/{id}/export` 导出档案、授权、偏好、学习、故事、日程（明确不含凭据/原始录音/完整对话）；新增 `profile_retention_days`（0=手动，1–3650 天）和 `POST /admin/api/profiles/cleanup` 手动清理，应用启动后每小时后台清理过期绑定/授权/临时偏好，并按保留期清理到期记录（保留档案本身）。全部写操作限定超级管理员/运营账号并写审计，仅记录字段/对象 ID，不把密钥或正文写入审计。关键业务实现位于 [profile_memory.py](app/services/profile_memory.py)、[daily_brief.py](app/services/daily_brief.py)、[course_table.py](app/services/course_table.py)、[admin_profiles.py](app/api/routes/admin_profiles.py)、[pipeline.py](app/services/pipeline.py)。
- **验证与边界。** 2026-12-24 执行 `python -B -m pytest -p no:cacheprovider -q --tb=short`：**522 项全部通过**；新增 [test_phase23_completion.py](tests/test_phase23_completion.py) 12 项，与原有 [test_phase3_personal.py](tests/test_phase3_personal.py) 11 项共同覆盖仓储事务/过期/乐观版本/回执，M01（档案 A/B/访客隔离、偏好/学习/故事），M02（删除偏好与档案级联后不复活），M03（两待办逐项结果、重复回执、一次存储失败与重试、阅读/课程/倒计日/晨报/还有吗）以及后台 API/权限/清理，另覆盖多存档、跨会话错题、临时偏好、课程规则、晨报目标日期、导出和在线绑定。未连接真实模型、真实 ASR/TTS、真实设备或浏览器；离线计时、闹钟、番茄钟与外部服务接入属第四阶段（依赖板端时钟/任务回执），本阶段不声称自动响铃；保留期后台任务按小时运行，部署环境需保持服务进程运行；真实移动端适配未做真机验证。

### 10.9 一～三阶段真实模型与天气验收（2026-12-24）

按扩展方案 11.2 用真实 `deepseek-flash` 与真实和风天气补齐了首版验收：**真实模型/天气端到端 16/16 通过**，完整 pytest **535 passed**。11.2 指标：明确意图路由正确率 **180/215 = 83.7%**（目标 95%，**未达标**；主要缺口为百分比算式、单位换算/乘方、天气与时间口语变体、把“来一道恐龙题/天文题”误当口算）；组合请求覆盖 **52/52 = 100%**（实际查询成功 102/113 = 90.3%，其余为准确的空气质量限制说明）；活动恢复 **7/7**；首音延迟 100 轮/组，P95 新版 1171 ms / 原版 1179 ms（**−8 ms**，按 P95 口径达标，均值 +28.8 ms，含网络抖动）；表达质量 6 学段 ×10 题，**4/60 因 `LLM_MAX_TOKENS=200` 截断**；误控制/跨用户读取/重复变更 **0/0/0**。只验证未改业务代码；ASR/TTS 为替身，不是真机或声学验收。明细、失败样例和复跑脚本见[一至三阶段真实模型与天气验收报告](../docs/AgentServer一至三阶段真实模型与天气验收报告.md)与 `docs/acceptance_2026-12-24_*.json`。

## 11. 故障排查

| 现象 | 排查 |
|------|------|
| WebSocket 连不上 | 反向代理是否支持 Upgrade；URL 是否 `/ws`；token 是否匹配 |
| 连上但设备没声音 | 服务端是否收到 binary；VAD 是否触发；TTS 是否返回 PCM；设备扬声器音量 |
| 一直 `VAD` 不触发 | `VAD_ENERGY_THRESHOLD` 太高；麦克风增益/采样率不对；先看服务端是否收到帧 |
| ASR 40000001 | NLS Token 无效/过期；AccessKey、AppKey、地域是否配套 |
| ASR 41010101 | 采样率/模型不匹配；项目模型是否 16k 中文 |
| TTS 返回 JSON | 看错误码；发音人/文本长度/TTS 权限 |
| TTS 41020001 | `Please ensure input text is valid`：纯引号、省略号、表情等没有可朗读内容，服务端会跳过该片段；`SSML text is not supported`：回复里带 SSML 标签，服务端会先剥离标签；`Engine return error code: 418`：音色不受支持，检查 `NLS_TTS_VOICE`/设备音色和网关地域 |
| 设备播放卡顿 | 服务端是否保持约 200–320 ms 预缓冲（`TTS_PREBUFFER_MS`/`TTS_BUFFER_LOW_MS`）；网络抖动；降低 TTS 语速或换更短回复 |
| 首响太慢 | 确认 `NLS_ASR_STREAMING=1` 和 `NLS_TTS_STREAMING=1`；后台关闭模型思考；LLM 换更快的模型；TTS 文本拆短。VAD、模型首句和云服务延迟是主要剩余项 |
| 天气查不到 | 服务端能否访问和风天气专属 Host / Open-Meteo；城市名是否准确；配置了和风天气时检查 API Key 或 JWT 的 kid/sub/私钥，失败会自动回退 |
| 联网搜索返回 401/402/429 | DeepSeek Search API Key 无效、余额不足或请求过快；检查 `DEEPSEEK_SEARCH_API_KEY`，DeepSeek LLM 默认复用 `LLM_API_KEY` |
| 工具调用很多、回复变慢 | 降低 `AGENT_TOOL_MAX_ROUNDS`；关闭思考模式；或设 `AGENT_TOOLS=0` 完全关闭工具 |
| 语音调音量/屏幕被追问或不执行 | 确认固件 0.3.2 且握手协商了 `control_v1/turn_v1`；一次只说一个操作，数值用明确整数（如“音量调到50”）；含糊数值、否定句和复合命令会先澄清 |
| 控制回复“没有收到设备确认” | 查看是否在等待期间断线、切换页面或超过 1.2–2.5 秒回执预算；服务端不会自动重发，下一次“现在音量多少”会读取实际值。设备端日志可查 `control` |
| 口算答数字不计分或题号乱跳 | 只在活动对局内按整句判分，避免“我今年13岁”“12或13”这类多数字句子；说“提示”“下一题”“结束游戏”明确操作。每轮提示或答案只转发一次 |
| 天气/故事/计算问题答非所问或没有调用工具 | 确认后台工具总开关和单项开关、`AGENT_TOOL_ROUTING=1`；查看 `voice_turn` 的 `route_kind/tool_name/tool_status` 与 `VOICE_TRACE`。多城市、复合请求或未知城市按设计交给模型澄清 |
| 后台打不开 / 401 / 403 | `/admin` 用服务器 IP:端口；确认已初始化管理员并登录；忘记密码用 `python -m app.cli reset-password --username <名字>` |
| 设备重复唤醒 | 固件 ASR 问题，不是本服务；检查唤醒词配置 |

---

## 12. 注意事项

- 阿里巴巴 TTS 单次文本最多 300 字符；服务端已按句子拆分。
- NLS Token 用 AccessKey 在服务端获取并缓存；不要把 AccessKey/Token 写进固件。
- 设备 Token 由 `/admin/devices` 生成并保存在 `data/devices.db`，请通过 `Authorization: Bearer <Token>` 传递；也兼容 `?token=`，但建议只走 `wss://`。
- 设备音频固定 PCM 16 kHz/20 ms；如改固件采样率，服务端 `SAMPLE_RATE`/`FRAME_MS` 要同步。
- 后台改的**全局**音色/语速/角色模板/模型/思考模式存 `data/agent_settings.json`，重启保留；删掉该文件或点“恢复默认”即回到 `.env`。设备页保存的独立配置存在 `data/devices.db`，不受全局“恢复默认”影响；需要同步恢复时点设备页的“恢复继承全局”。

# YeeAI 管理后台前端

`/admin` 管理后台的前端源码（AgentServer 2.1.0）。**无打包步骤**：FastAPI 直接托管 HTML/CSS/ES Module，浏览器原生加载，改完刷新页面即可生效。

## 目录结构

```text
web/
├── index.html                  # 页面骨架（登录 / 初始化 / 管理后台）
├── assets/
│   ├── css/
│   │   ├── tokens.css          # 设计变量（颜色、圆角、阴影；含深色主题）
│   │   ├── base.css            # reset、排版、表单控件、按钮、图标
│   │   └── layout.css          # 顶栏、侧边导航、卡片、表格、状态栏、操作条
│   └── js/
│       ├── main.js             # 入口：路由、登录流程、数据加载与事件绑定
│       ├── api.js              # /admin API 客户端（Cookie 会话）
│       ├── dom.js              # $() 与状态栏
│       ├── format.js           # 展示格式化（时间、时长、角色、审计动作）
│       ├── theme.js            # 深色/浅色主题切换（localStorage 持久化）
│       └── views/
│           ├── devices.js       # 设备列表、专属 Token、单设备配置
│           ├── llm-form.js      # 大模型地址/模型/调用 Key/温度/思考/测试
│           ├── voice-form.js    # 音色/语速/音量 + 阿里云 NLS 配置
│           ├── prompt-form.js   # 角色模板/系统提示词/工具选择/对话行为
│           ├── voice-preview.js # TTS 试听播放器
│           ├── dashboard.js     # 概览卡片与配置表
│           ├── sessions.js      # 会话列表、筛选、分页
│           ├── session-detail.js# 单条会话的一问一答记录
│           └── audit.js         # 审计日志列表
└── README.md
```

## 约定

- 页面地址是 `/admin/<view>`（`overview`、`devices`、`llm`、`voice`、`prompt`、
  `sessions`、`audit`、`account`），会话详情是 `/admin/sessions/<id>`。
  每个视图都是真实 URL，刷新、深链和浏览器前进/后退都可用；服务端对已知
  视图返回 `index.html`。因此资源必须用绝对路径 `/admin/assets/...` 引用；
  相对路径会解析到当前视图路径下。
- 登录态是服务端下发的 `HttpOnly` Cookie（`bk_admin_session`），JavaScript
  不保存密码或 Token；所有请求经 `api.js`，使用 `credentials: "same-origin"`。
- 登录/初始化/改密接口在 `/admin/auth/*`；其他管理接口在 `/admin/api/*`
  （`config`、`settings`、`devices`、`devices/<id>`、`devices/<id>/config`、
  `devices/<id>/token`、`devices/presence`、`dashboard`、`sessions`、
  `sessions/<id>`、`audit`、`presets`、`llm/test`、`tts/preview`）。页面路由和
  接口路由分开，避免刷新页面时拿到 JSON。`presets` 只返回六套只读角色模板，
  创建/删除会返回 403。
- `GET /admin/api/settings` 额外返回 `tools_configured`（配置中的
  `AGENT_TOOLS`）、`tools_available`（注册表存在且已启用）、
  `tools_registry_ready`（工具注册表已创建）。非 mock 部署启动时会创建一次
  注册表，后台开关工具或修改 `disabled_tools` 在下一轮对话生效，无需重启；
  mock 模式不注册工具。
- 401 时前端统一回到登录页；429 显示登录限流提示。错误文案集中在
  `AdminApi._toError()`。
- 路由在 `main.js`：`parseLocation()` 解析 URL，`navigate()` 使用
  `history.pushState`；所有 `/admin` 开头的内部链接由全局 click 代理接管，
  Ctrl/⌘ 点击仍可新开标签页。`popstate` 触发重新渲染。
- 视图只负责 DOM：`llm-form.js`、`voice-form.js`、`prompt-form.js`、
  `dashboard.js`、`session-detail.js` 等不直接调用接口，`main.js` 负责流程；
  会话、审计和对话详情是带状态的小组件。
- AI 配置拆成三个页签，每个页签独立保存，只提交自己负责的字段。
- 导航是左侧边栏（`#tabs` 里的 `.tab` 链接，`data-tab` 对应 `#panel-*`，
  `href` 指向 `/admin/<view>`）；窄屏（≤900px）自动变成可横向滚动的顶部标签条。
- 每个配置页的保存按钮和状态放在 `.action-bar` 里，滚动时吸在底部；
  状态用 `.status` + `ok` / `err` / `busy` 三个类显示成彩色提示条。
- 主题由 `index.html` 头部的内联脚本在首屏前写入
  `document.documentElement.dataset.theme`（优先 `localStorage` 的
  `bk_admin_theme`，其次 `prefers-color-scheme`），`theme.js` 只负责切换按钮。
- 新增样式优先放进现有三个 CSS 文件；新增页面/大组件放 `views/`。
- 静态资源由 `app/main.py` 的 `StaticFiles` 挂载在 `/admin/assets`。
  `main.py` 里显式注册了 `.js` 的 MIME 类型，避免 Windows 注册表把
  JavaScript 报成 `text/plain` 导致 ES Module 被浏览器拒绝。

## 本地调试

在 `agent_server/` 目录下运行。PowerShell：

```powershell
$env:MOCK_PIPELINE = '1'
$env:ADMIN_USERNAME = 'admin'
$env:ADMIN_PASSWORD = 'devpass123'
python -m uvicorn app.main:app --port 8771 --reload
```

Bash / sh：

```bash
MOCK_PIPELINE=1 ADMIN_USERNAME=admin ADMIN_PASSWORD=devpass123 \
  python -m uvicorn app.main:app --port 8771 --reload
```

然后打开 `http://127.0.0.1:8771/admin`，用 `admin / devpass123` 登录。
第一次启动时也可以在页面上点“初始化管理员”创建账号。

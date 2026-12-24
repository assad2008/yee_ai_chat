# Yee Agent Server 管理后台前端

`/admin` 管理后台的前端源码（Yee Agent Server 2.3.0）。**无打包步骤**：FastAPI 直接托管 HTML/CSS/ES Module，浏览器原生加载，改完刷新页面即可生效。

## 目录结构

```text
web/
├── index.html                  # 页面骨架（登录 / 初始化 / 侧栏与顶栏 / 抽屉 / 确认框）
├── assets/
│   ├── css/
│   │   ├── tokens.css          # 设计变量（浅色/深色主题、间距、圆角、断点变量）
│   │   ├── base.css            # reset、排版、表单控件、开关、按钮、图标
│   │   └── layout.css          # 侧栏、顶栏、指标带、面板、表格、抽屉、响应式规则
│   └── js/
│       ├── main.js             # 入口：view+section 路由、脏表单保护、轮询退避、鉴权流程
│       ├── api.js              # /admin API 客户端（Cookie 会话、AbortSignal、错误归一）
│       ├── dom.js              # $()、安全 DOM 辅助、toast、确认对话框、角色判断
│       ├── format.js           # 格式化、工具分组映射、审计动作名、devicePatch 差异计算
│       ├── theme.js            # 深色/浅色主题切换（bk_admin_theme）
│       └── views/
│           ├── dashboard.js    # 运行总览指标带、最近会话、当前 AI 参数、运行配置
│           ├── devices.js      # 设备搜索筛选分页、右侧抽屉、逐项继承与差异提交、受控 Token 查看
│           ├── llm-form.js     # 大模型接口/模型/Key/温度/思考/连通性测试
│           ├── voice-form.js   # 音色/语速/音量/音调/阿里云 NLS 凭据与试听参数
│           ├── voice-preview.js# TTS 试听播放器（切换音色停止并释放 ObjectURL）
│           ├── prompt-form.js  # 角色模板、安全策略只读、工具管理、对话行为、断句与播放
│           ├── content-admin.js # 内置内容资源总览、草稿校验、审核发布与版本回退
│           ├── sessions.js     # 会话列表与 URL 同步筛选分页
│           ├── session-detail.js# 会话详情（兼容旧版 last_text，防竞态覆盖）
│           └── audit.js        # 审计日志与 URL 同步筛选分页、长摘要折叠
└── README.md
```

## 路由与视图约定

保持 `/admin`、既有全部一级路径及数字会话详情地址兼容，并新增内置内容资源的独立入口：

- 工作台：`/admin/overview`、`/admin/devices`（支持 `?id=<pk>`）、`/admin/sessions`、`/admin/sessions/<id>`
- 智能体：
  - 角色模板：`/admin/prompt`（默认 `roles`）
  - 模型与语音：`/admin/llm`、`/admin/voice`、`/admin/prompt?section=behavior`、`/admin/prompt?section=vad`
  - 工具管理：`/admin/prompt?section=tools`
  - 内置内容资源：`/admin/content`
  - 安全策略（只读）：`/admin/prompt?section=safety`
- 运维：`/admin/audit`、`/admin/account`（支持 `?section=runtime`、`?section=reset`）

## 安全与权限

- 列表与常规详情接口默认不返回设备明文 Token，仅返回 `token_masked`；新增和轮换时返回一次，受控查看走 `POST /admin/api/devices/{id}/token/reveal` 并记录审计。
- 后端按角色校验敏感操作：`viewer` 只读；`operator` 可管理设备和日常业务配置；全局凭据修改与恢复全部默认仅限 `superadmin`。
- 禁止使用 `innerHTML` 拼接接口返回内容；所有动态文本使用 `textContent` 安全渲染。
- 第二期能力（单轮详情、首响耗时分解、工具成功率、隔离对话调试）待服务端采集与预演接口上线后按 `capabilities` 开关启用。

## 本地调试

在 `agent_server/` 目录下运行。PowerShell：

```powershell
$env:MOCK_PIPELINE = '1'
$env:ADMIN_USERNAME = 'admin'
$env:ADMIN_PASSWORD = 'devpass123'
python -m uvicorn app.main:app --port 8771 --reload
```

然后打开 `http://127.0.0.1:8771/admin`，用 `admin / devpass123` 登录。

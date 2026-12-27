# MobiRail

<p align="center">
  <img src="frontend/app_icon.png" alt="MobiRail Logo" width="84" height="84" />
</p>

<p align="center">
  <strong>面向 Windows 的本地多智能体（Multi-Agent）对话与流水线协同桌面工作台</strong>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-blue.svg" alt="MIT License" /></a>
  <img src="https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D6.svg" alt="Windows" />
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB.svg" alt="Python" />
  <img src="https://img.shields.io/badge/Frontend-Vanilla%20HTML%2FCSS%2FJS-F7DF1E.svg" alt="Vanilla WebView" />
</p>

---

## 核心特性

- **默认单模型直出，工作流按需开启**：打开即进入极简对话栏，默认选定可用单模型直接对话；需要多智能体分工协作时，一键开启多步工作流与并行成员接力，支持单任务独立模型选择与步骤覆盖。
- **多通道本地与云端执行器**：支持本地免密钥 CLI（Gemini CLI / Codex CLI / Antigravity 等）、ACP v1 协议、Codex 原生 App Server、本地 HTTP 服务（Ollama / LM Studio / 桥接服务）、云端 OpenAI 兼容 API 及网页自动化接入。
- **多任务实时监视（含外部官方客户端只读观测）**：右侧按需展开「工作流 / 多任务 / 成果 / 日志」面板，除监视 MobiRail 内部多步任务外，还支持只读监视本机官方 AI 客户端（Antigravity / Codex / Claude）的活跃会话与实时步骤时间线（脱敏展示，不读取隐藏思考与凭据）。
- **成果右侧预览与本机直开**：任务产出的 Markdown 成果在对话流中以成果卡片呈现，点击即可在右侧面板预览完整排版，或一键在电脑默认应用中打开 `.md` 文件。
- **桌面级交互与可定制外观**：
  - 支持浅色 / 深色双主题、自定义界面字体（微软雅黑、黑体、宋体、楷体、等宽体或任意本机字体）与 12–22 px 字号自由调节；
  - 对齐现代桌面习惯的快捷键：`Ctrl+B` 左侧栏、`Ctrl+J` / `Ctrl+.` 右侧栏、`Ctrl+,` 设置、`Ctrl+N` 新建任务、`Ctrl+K` 搜索与筛选、`Esc` 收起弹层；
  - 左侧任务列表支持右键菜单与三点菜单快速置顶、整理、导出与删除；
  - 支持原生 `pywebview` 无黑框窗口、系统托盘后台常驻与非阻塞文件拖拽附件。

## 隐私与本地安全

- **本机优先**：任务记录、工作流配置与本地设置默认保存在当前用户的 `%LOCALAPPDATA%\LocalAgentOrchestrator\data\` 目录，不上传云端。
- **凭据保护**：API Key 通过 Windows 系统凭据库（DPAPI / Keyring）加密存储，不写入 SQLite 明文或前端 `localStorage`。
- **只读与脱敏**：外部客户端监视严格只读，且对潜在密钥自动脱敏、不返回隐藏推理字段。

## 项目结构

```text
.
├── run.py                  # 原生桌面窗口（pywebview）与系统托盘入口
├── requirements.txt        # Python 依赖清单
├── app/                    # FastAPI 后端、调度引擎、执行器适配器与外部监视器
│   ├── adapters/           # CLI / ACP / Codex 原生 / 本地 HTTP / 云端 API / 网页适配
│   ├── routers/            # REST API 与 SSE 事件流路由
│   ├── orchestrator.py     # 多步骤与并行工作流调度核心
│   ├── timeline.py         # 追加式事件记录与分页游标
│   └── external_monitor.py # 本机官方客户端只读会话监视器
├── frontend/               # 零构建依赖的原生桌面前端（HTML / CSS / JS）
├── skills_builtin/         # 内置岗位说明书模板
├── assets/                 # 应用图标资源
├── build/                  # Windows PyInstaller --onedir 打包脚本
└── tests/                  # 单元测试与 UI 回归测试
```

## 从源码运行

环境要求：Windows 10 / 11，Python 3.11+。

```powershell
python -m pip install -r requirements.txt
python run.py
```

如需使用网页端自动化适配器，请额外安装 Playwright 浏览器内核：

```powershell
python -m playwright install chromium
```

## 构建 Windows 独立桌面版

```powershell
python build/build_windows.py
```

构建产物默认输出至 `dist/mobirail/`（采用 `--onedir --noconsole` 打包，避免单文件自解压误报）。

## 快捷键一览

| 快捷键 | 功能 |
| --- | --- |
| `Ctrl + N` | 新建任务 |
| `Ctrl + K` | 搜索任务与筛选 |
| `Ctrl + B` / `Ctrl + Shift + S` | 展开 / 收起左侧栏 |
| `Ctrl + J` / `Ctrl + .` | 展开 / 收起右侧栏（工作流 / 多任务监视） |
| `Ctrl + ,` | 打开 / 返回设置 |
| `Ctrl + Shift + D` | 切换任务视图与工作流编排视图 |
| `Enter` / `Shift + Enter` | 发送任务 / 换行（兼容中文输入法组词） |
| `Esc` | 关闭当前抽屉或弹层 |

## 开源许可

本项目采用 [MIT License](LICENSE) 开源。

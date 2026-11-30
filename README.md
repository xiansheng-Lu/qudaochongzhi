# 渠道充值自动化系统

企业微信 AI 机器人，自动识别群聊/单聊中的充值需求并登记入 SQLite 表，后续人工或自动执行充值。

> 完整功能说明、数据库设计、状态机、已知限制见 [docs/功能说明.md](docs/功能说明.md)。

## 登记入口

| 入口 | 操作方式 | 说明 |
|---|---|---|
| 群聊自然语言 | 群里**点选真 @** 机器人后发文字，如 `客户XX 账户1234567 千川 加款 5000` | 关键词 + 正则抽取 → 发确认卡 → 确认后入表 |
| 群聊截图 OCR | 群里 @机器人 发图片（图文混排） | 拆图 → 腾讯云 OCR → 识别 → 发确认卡 → 确认后入表 |
| 单聊截图 OCR | 打开机器人单聊窗口直接发截图 | OCR → 识别 → 发确认卡 → 确认后入表 |
| 命令式 | `@机器人 #充值 平台=千川 客户=XX 账户=123 金额=5000` | 快进模式，走完整卡片确认流程，优先级最高 |

**硬限制**：企微 aibot 长连接模式下，群聊消息只有 @ 机器人才会推送；群聊图片需带 @文字 才会以 mixed 帧下发（纯图片不推送）。

## 目录结构

```
qudaochongzhi/
│
├── main.py                      # 入口：启动长连接、事件路由、入表逻辑
├── config.py                    # 凭证与系统参数（企微机器人 + 腾讯云 OCR）
├── database.py                  # SQLite 表结构 + CRUD + 状态机流转
├── cards.py                     # 企微模板卡片构造（确认卡/执行卡/通知卡）
├── qianchuan.py                 # 千川 API mock（V1 用模拟数据）
├── recharge_detector.py         # 自然语言充值意图识别（关键词词典 + 正则抽取 + 置信度）
├── ocr_tencent.py               # 腾讯云通用文字识别封装（图片 → 文本）
│
├── requirements.txt             # Python 依赖清单
├── .gitignore                   # 运行时产物忽略规则
│
├── docs/
│   ├── 功能说明.md             # 已实现功能全集、数据库设计、状态机、已知限制
│   ├── prd/                     # 产品需求文档
│   └── research/                # 调研报告（企微接口能力、自建应用权限）
│
├── scripts/
│   ├── mock_flow.py             # Mock 全流程验证脚本（隔离 mock_run/ 目录）
│   └── diag_ws.py               # WebSocket 抓包/诊断工具
│
├── evidence/                    # 运行时：充值凭证截图归档（按 order_id 分子目录）
├── recharge_orders.db           # 运行时：充值登记表（SQLite）
└── bot_run.log                  # 运行时：运行日志（覆盖写入，每次启动清空）
```

## 快速开始

### 1. 安装依赖

```powershell
pip install -r requirements.txt
```

依赖清单：

| 包 | 版本 | 用途 |
|---|---|---|
| wecom-aibot-sdk | >=1.0.8 | 企微 AI 机器人长连接 SDK |
| tencentcloud-sdk-python-ocr | >=3.1.213 | 腾讯云通用文字识别 |
| requests | >=2.34.2 | HTTP 基础能力（SDK 依赖） |

### 2. 检查配置

编辑 `config.py`，确认以下凭证正确：

| 配置项 | 说明 |
|---|---|
| `BOT_ID` / `BOT_SECRET` | 企微 AI 智能机器人凭证（API 模式 + 长连接） |
| `TENCENT_OCR_SECRET_ID` / `TENCENT_OCR_SECRET_KEY` | 腾讯云 OCR 凭证（通用文字识别，ap-shanghai） |
| `DB_PATH` | SQLite 数据库路径，默认 `recharge_orders.db` |
| `EVIDENCE_DIR` | 凭证截图归档目录，默认 `evidence/` |

### 3. 启动机器人

```powershell
python -u main.py
```

启动后看到以下日志即表示就绪：

```
认证成功，机器人就绪 bot_id=xxxx
```

`-u` 参数让日志实时输出不缓冲。进程需常驻（WebSocket 长连接），关闭终端即断连。

### 4. 验证

去企微群里 **点选真 @机器人** 后发送：

```
XX广告 千川 充 5000
```

预期机器人先发一张识别确认卡，点「确认登记」后回登记回执，数据库新增一条 `parse_method='natural'` 的充值单。

## 运行时管理

```powershell
# 查进程
Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -match 'main.py' } | Select-Object ProcessId, CommandLine

# 停进程
Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -match 'main.py' } | Stop-Process -Force

# 清空数据库重置
Remove-Item recharge_orders.db -ErrorAction SilentlyContinue

# 查看最近日志
Get-Content bot_run.log -Tail 30 -Encoding UTF8
```

## 充值单状态机

```
pending → confirmed → executing → completed
                                ↘ failed
                                ↘ cancelled
```

初始登记（自然语言/OCR）状态为 `pending`，后续人工或卡片交互推进状态。

## Mock 全流程验证

不连接企微服务器，本地跑完整闭环验证：

```powershell
python scripts/mock_flow.py
```

数据与凭证隔离在 `scripts/mock_run/` 目录，不污染正式数据库。

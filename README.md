# 渠道充值自动化系统

企业微信 AI 机器人，识别来源群中的充值需求 → 自动生成充值工单入表 → 渲染 Excel → 推送到目标运营群。

> 完整产品文档见 [docs/prd/channel-recharge-prd-v2.html](docs/prd/channel-recharge-prd-v2.html)，接口调研报告见 [docs/research/](docs/research/)。

## 核心链路（已实现）

```
来源群（业务/销售）            bot 后端                 目标群（运营）
     │  @bot 发需求                │                        ▲
     ├──────────────────────────►│                        │
     │                           │  识别 → 入表 → 渲染 xlsx │
     │                           │                        │
     │  ◄───── 回执 ─────────────┤──────── upload+send ────┘
     │  "工单 RC-xxx 已推送"       │  (errcode=0)            │
```

**两个群的角色**：
- **来源群**：充值 BOT 在此接收需求。群里必须**真 @机器人**才会推送消息给 bot（企微硬限制）。
- **目标群**：充值 BOT 在此推送 Excel 工单。bot 必须已加入该群才能推文件（企微硬限制，已实测验证可行）。

## 识别入口（已实现）

| 入口 | 触发方式 | 识别引擎 |
|---|---|---|
| 群聊自然语言 | 来源群里点选真 @机器人 发文字 | 关键词词典 + 正则抽取（平台/账户/金额/客户） |
| 群聊图文 | 来源群 @机器人 + 图片 + 文字（纯图不推送） | 腾讯云 OCR + 同上正则 |
| 单聊截图 | 直接和 bot 单聊发截图 | 腾讯云 OCR + 同上正则 |
| `#充值` 快进 | `#充值 平台=千川 客户=XX 账户=123 金额=5000` | 参数解析，优先级最高 |

识别命中（`matched=True`）后：
1. 调用 `database.create_order()` 生成工单，单号 `RC-YYYYMMDD-NNN`
2. 调 `excel_exporter.render_workorder_xlsx()` 内存渲染 xlsx（**不落盘**）
3. `client.upload_media()` 上传到企微媒体服务器，换 `media_id`
4. `client.send_media_message(target_chatid, "file", media_id)` 推送到目标群
5. 回复发起人回执（markdown 文本）

## 充值工单字段（Excel 7 列）

| 列 | 来源 | 说明 |
|---|---|---|
| 订单号 | 系统生成 | `RC-YYYYMMDD-NNN`，当天自增 |
| 客户名称 | 识别抽取 | 无标签时可能抽偏，原文存 `source_text` 备查 |
| 充值平台 | 识别抽取 | `dy_qianchuan`（抖音千川）/ `xhs_ads`（小红书聚光）/ 空 |
| 账户ID | 识别抽取 | 6-12 位纯数字串 |
| 充值金额 | 识别抽取 | 元单位，支持 `3千` / `2万` / `5k` 等写法归一化 |
| 发起人 | 消息帧 | 企微 userid |
| 创建时间 | 系统生成 | `YYYY-MM-DD HH:MM:SS` |

## 目录结构

```
qudaochongzhi/
│
├── main.py                # 入口：启动长连接、消息路由、_dispatch_workorder 工单推送主链路
├── config.py              # 凭证与系统参数（企微 + 腾讯云 OCR + 目标群 chatid）
├── database.py            # SQLite 表结构 + CRUD + 订单号生成
├── recharge_detector.py   # 充值意图识别（关键词词典 + 正则抽取 + 金额单位归一化）
├── excel_exporter.py      # 充值工单 Excel 渲染（openpyxl，内存生成 bytes）
├── cards.py               # 企微模板卡片构造（V1 遗留，入口已不走卡片）
├── ocr_tencent.py         # 腾讯云通用文字识别封装（图片 → 文本）
├── qianchuan.py           # 千川 API mock（当前不对接真实千川）
│
├── requirements.txt       # Python 依赖清单
├── .gitignore             # 运行时产物忽略规则
│
├── docs/
│   ├── 功能说明.md         # 旧版 V1 功能说明（保留参考）
│   ├── prd/
│   │   ├── channel-recharge-prd-v2.html   # V2 产品需求文档（最新）
│   │   └── channel-recharge-prd.html       # V1 旧版（保留参考）
│   └── research/          # 企微接口能力、自建应用权限调研报告
│
├── scripts/
│   ├── mock_flow.py       # Mock 全流程验证脚本
│   └── diag_ws.py         # WebSocket 抓包/诊断工具
│
├── evidence/              # 运行时：V1 遗留的凭证归档目录
├── recharge_orders.db     # 运行时：SQLite 工单表
└── bot_run.log            # 运行时：运行日志
```

## 快速开始

### 1. 安装依赖

```powershell
pip install -r requirements.txt
```

### 2. 检查配置

编辑 `config.py`，确认：

| 配置项 | 说明 |
|---|---|
| `BOT_ID` / `BOT_SECRET` | 企微 AI 智能机器人凭证（API 模式 + 长连接） |
| `TENCENT_OCR_SECRET_ID` / `TENCENT_OCR_SECRET_KEY` | 腾讯云 OCR 凭证（通用文字识别，ap-shanghai） |
| `WORKORDER_DISPATCH_CHATID` | **目标运营群 chatid**（bot 必须已加入该群） |
| `DB_PATH` | SQLite 路径，默认 `recharge_orders.db` |
| `EVIDENCE_DIR` | V1 遗留，默认 `evidence/` |

### 3. 启动机器人

```powershell
python -u main.py
```

启动后看到以下日志即表示就绪：

```
认证成功，机器人就绪 bot_id=xxxx
```

### 4. 验证全链路

在**来源群**里点选真 @机器人，发：

```
给测试客户8888001充3千
```

预期：
- 来源群：机器人回执「充值工单已生成并推送到运营群：RC-YYYYMMDD-NNN」
- 目标群：收到 Excel 文件 `RC-YYYYMMDD-NNN.xlsx`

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

## 已知限制

| 项 | 说明 |
|---|---|
| 群聊消息必须真 @ | 手打 @ 不触发推送，必须点选机器人成员 |
| 群聊图片必须带文字 | 纯图片帧不下发，必须 @机器人 + 文字才以 mixed 帧推送 |
| 千川不对接真实 API | 充值由人工去千川操作，系统只负责识别需求并出工单 |
| 客户名识别依赖标签 | 无"客户"/"给"等标签时可能抽偏（如"充2万"把"2万"当客户名） |

## V1 → V2 变更摘要

V1 走"识别 → 预登记确认卡 → 核对卡 → 充值中卡 → 上传回执归档"的全流程卡片状态机。

V2 收敛为"识别 → 入表 → Excel → 推送"的极简链路，不再需要卡片交互。原 V1 代码（cards.py 全部内容、main.py 中的确认卡处理、状态机流转）仍保留在仓库中但不再被入口触发，便于回退。

完整变更记录见 git log。

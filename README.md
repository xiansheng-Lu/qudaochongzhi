# 渠道充值自动化系统

企业微信 AI 机器人：识别来源群中的充值需求 → 生成 Excel 工单 → 推送到目标运营群。

> 完整产品文档见 [docs/prd/channel-recharge-prd-v2.html](docs/prd/channel-recharge-prd-v2.html)。

## 核心链路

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

## 识别入口

| 入口 | 触发方式 | 识别引擎 |
|---|---|---|
| 群聊自然语言 | 来源群里点选真 @机器人 发文字 | 关键词词典 + 正则抽取（平台/账户/金额/客户） |
| 群聊图文 | 来源群 @机器人 + 图片 + 文字（纯图不推送） | 腾讯云 OCR + 同上正则 |
| 单聊截图 | 直接和 bot 单聊发截图 | 腾讯云 OCR + 同上正则 |

识别命中（有金额 + 平台或账户）后：
1. 调用 `database.create_order()` 生成工单，单号 `RC-YYYYMMDD-NNN`
2. 调 `excel_exporter.render_workorder_xlsx()` 内存渲染 xlsx（**不落盘**）
3. `client.upload_media()` 上传到企微媒体服务器，换 `media_id`
4. `client.send_media_message(target_chatid, "file", media_id)` 推送到目标群
5. 回复发起人回执（markdown 文本）

未命中充值语义则静默，不在群里随意插话。

## 充值工单字段（Excel 7 列）

| 列 | 来源 | 说明 |
|---|---|---|
| 订单号 | 系统生成 | `RC-YYYYMMDD-NNN`，当天自增 |
| 客户 | 识别抽取 | 无标签时可能抽偏，原文存 `source_text` 备查 |
| 平台 | 识别抽取 | `dy_qianchuan`（抖音千川）/ `xhs_ads`（小红书聚光）/ 空 |
| 账户ID | 识别抽取 | 6-12 位纯数字串 |
| 充值金额 | 识别抽取 | 元单位，支持 `3千` / `2万` / `5k` 等写法归一化 |
| 发起人 | 消息帧 | 企微 userid |
| 创建时间 | 系统生成 | `YYYY-MM-DD HH:MM:SS` |

## 目录结构

```
qudaochongzhi/
│
├── main.py                # 入口：启动长连接、消息路由、_dispatch_workorder 工单推送主链路
├── config.py              # 从 .env 读取凭证与系统参数（不含明文密钥）
├── database.py            # SQLite 工单表 + 单号生成 + 入表 / 查单
├── recharge_detector.py   # 充值意图识别（关键词词典 + 正则抽取 + 金额单位归一化）
├── excel_exporter.py      # 充值工单 Excel 渲染（openpyxl，内存生成 bytes）
├── ocr_tencent.py         # 腾讯云通用文字识别封装（图片 → 文本）
│
├── requirements.txt       # Python 依赖清单
├── .env.example           # 配置模板（可提交）
├── .env                   # 本地凭证（不提交）
├── .gitignore             # 运行时产物与 .env 忽略规则
├── Dockerfile             # 容器镜像（python:3.13-slim + 时区）
├── docker-compose.yml     # 容器编排（重启策略 + 数据卷 + 日志）
├── .dockerignore          # 构建上下文排除规则（.env 不进镜像）
│
├── docs/
│   └── prd/               # 产品需求文档（channel-recharge-prd-v2.html）
│
├── recharge_orders.db     # 运行时：SQLite 工单表
└── bot_run.log            # 运行时：运行日志
```

## 快速开始

### 1. 安装依赖

```powershell
pip install -r requirements.txt
```

### 2. 配置凭证

所有凭证放在项目根目录的 `.env` 文件中，该文件已加入 `.gitignore`，不会进入版本控制。仓库里只保留占位模板 `.env.example`：

```powershell
Copy-Item .env.example .env
```

然后编辑 `.env`，填入真实值：

| 配置项 | 说明 |
|---|---|
| `BOT_ID` / `BOT_SECRET` | 企微 AI 智能机器人凭证（API 模式 + 长连接） |
| `TENCENT_OCR_SECRET_ID` / `TENCENT_OCR_SECRET_KEY` | 腾讯云 OCR 凭证（通用文字识别，ap-shanghai） |
| `TENCENT_OCR_ENABLED` | 是否启用 OCR，关闭时设为 `false` |
| `WORKORDER_DISPATCH_CHATID` | **目标运营群 chatid**（bot 必须已加入该群） |
| `WORKORDER_DISPATCH_ENABLED` | 是否推送工单到运营群 |
| `DB_PATH` | SQLite 路径，默认 `recharge_orders.db` |

启动时会校验必需项；缺失会在日志中提示具体配置项名称。`config.py` 只负责从环境变量读取，不含任何明文密钥。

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

## 容器部署（WSL Docker）

推荐把仓库放在 WSL 的 ext4 文件系统中（如 `~/projects/qudaochongzhi`），不要放 `/mnt/c`。`.env` 不会被带进镜像，由 compose 的 `env_file` 在运行时注入。

```bash
docker compose up -d --build
docker compose logs -f          # 机器人日志走 stdout
docker compose ps
docker compose down             # 数据表在 bot-data 卷中，不会丢失
```

关键配置：
- `TZ=Asia/Shanghai`：保证订单号日期与 `created_at` 是北京时间。
- `DB_PATH=/app/data/recharge_orders.db`：SQLite 落在 `bot-data` 卷中持久化。
- `LOG_TO_FILE=false`：容器内不写 `bot_run.log`，统一交给 `docker logs`。
- `restart: unless-stopped`：进程退出后自动拉起；SDK 自身还有无限重连。

注意：`.env` 是 git 忽略文件，clone 后需要单独复制一份到新机器。若希望开机自动运行，还需让 Docker 守护进程随系统启动。

## 已知限制

| 项 | 说明 |
|---|---|
| 群聊消息必须真 @ | 手打 @ 不触发推送，必须点选机器人成员 |
| 群聊图片必须带文字 | 纯图片帧不下发，必须 @机器人 + 文字才以 mixed 帧推送 |
| 不对接充值平台 API | 充值由运营在第三方平台人工操作，系统只负责识别需求并出工单 |
| 客户名识别依赖上下文 | 无"客户 / 给"等标签时可能抽偏，原文已存档备查 |
| 无状态流转与归档 | 当前最简版不做订单状态跟踪、凭证归档、超时提醒，后续按需补充 |

## 版本说明

本仓库当前为**最简版**：链路收敛为「识别 → 入表 → Excel → 推送」，充值由运营在第三方平台人工完成。此前版本中的卡片状态机、凭证归档、千川 API mock 等已移除，后续规划见 PRD 第 8 节。

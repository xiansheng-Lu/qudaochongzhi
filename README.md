# 渠道充值台账机器人

自研 IM 通道驱动的渠道充值台账机器人：在已登记的外部充值需求群识别充值需求，解析客户打款截图，登记完整渠道充值台账；在内部充值发布群响应「核算并发布」指令把结构化充值单发送到充值群，并核验回执截图。台账与客户映射都在同一个 Excel 工作簿中维护，并增量推送到企微在线智能表格。

> 接入层方案见 `C:\Users\EDY\WorkBuddy\GITHUB项目调研\渠道充值SOP与自研IM机器人实现方案.md`。原企微官方智能机器人 SDK 通道已移除（官方机器人无法进入外部群），业务模块未改动。旧版工单功能与 SQLite 数据库结构仅作为历史技术资产保留在 git 历史中。

## 当前能力

1. 外部充值需求群 @机器人发送充值需求文字，机器人识别并写入 Excel 台账（`recharge_ledger.xlsx`）。
2. 支持文字 + 打款截图一起发送：图片 OCR 后，只把打款金额、到款时间、打款人、到款主体写入台账到款字段；整单共用一笔打款时，多行的到款金额、到款时间自动合并单元格。
3. 内部充值发布群 @机器人发送「核算并发布 + 账户ID」（或「重新发布 + 账户ID」）：按固定公式核算台账行，核算通过后把 7 项结构化充值单发送到配置的充值发布群，并标记处理状态；异常阻断发布。
4. 内部充值发布群收到充值成功回执截图时核验台账记录：回执的公司名称（客户主体）、账户ID、金额三项与台账完全一致才通过，通过后群内回复「核验金额、账户无误」并逐行列出对应条目号、客户、账户ID、应充值金额，同时累计客户映射、回填台账中缺失的主体名称、标记已复核。
5. 客户关系自动累计：登记与回执核验时自动学习客户简称与主体名称，写入工作簿「客户映射」页；只补空、不覆盖已有值。运营也可直接改该页。
6. 登记后增量推送到企微在线智能表格（在线表只增不删，以 Excel 为准）。
7. 授权发送者可用姓名自助登记（存于 `user_map.json`）。

## 接入层与群权限

- `core/im_channel.py`：统一消息结构与抽象接口。所有渠道收到的群消息先归一化为同一结构（channel/group_id/group_type/sender_id/sender_name/mention_ids/msg_id/content/images/timestamp），业务处理函数只认这一份结构。
- `channels/rpa_adapter.py`：对接 RPA / 协议服务的具体实现。
  - 入站：对端把群消息 POST 到本地回调 `http://{RPA_CALLBACK_HOST}:{RPA_CALLBACK_PORT}{RPA_CALLBACK_PATH}`（默认 `127.0.0.1:18080/rpa/events`），请求头 `X-RPA-Token` 必须等于 `RPA_TOKEN`。请求体为统一结构 JSON，也兼容常见别名字段（chatid/from/at_list/text 等）。
  - 出站：本进程调用 `POST {RPA_BASE_URL}/send_text`（`group_id`/`content`/`mention_ids`）、`POST {RPA_BASE_URL}/send_image`（`group_id`/`image_base64`/`filename`）、`POST {RPA_BASE_URL}/download_image`（`url`/`aeskey`，返回图片字节或 `{"base64": "..."}`），请求头同样携带 `X-RPA-Token`。
  - 所有回复统一按纯文本发送，渠道抽象中不保留 markdown 发送路径。本地回调只监听本机回环地址，不是企微官方 Webhook。
- `ledger/group_registry.py` + `group_registry.json`：群注册表，登记群用途与发送者白名单。
  - 未登记或 `enabled=false` 的群不处理；
  - 仅 `purpose=recharge_request` 且 `group_type=external` 的群解析充值需求；
  - `purpose=publish_order` 的群处理核算发布指令与回执核验，并接收结构化充值单；
  - 发送者必须在 `allow_senders` 白名单内，否则只回复「尚未登记...未执行」提示，不执行；
  - 消息必须 @机器人（`mention_ids` 包含 `RPA_BOT_ACCOUNT_ID`）；`msg_id` 10 分钟幂等去重。
- 充值发布群：优先取 `RPA_PUBLISH_GROUP_ID`，留空时取群注册表中已启用的 `purpose=publish_order` 群。

群注册表示例（`group_registry.json`）：

```json
{
  "groups": [
    {
      "group_id": "ext_recharge_001",
      "group_type": "external",
      "enabled": true,
      "purpose": "recharge_request",
      "allow_senders": ["external_user_a", "external_user_b"]
    },
    {
      "group_id": "ops_recharge_publish",
      "group_type": "internal",
      "enabled": true,
      "purpose": "publish_order",
      "allow_senders": ["ops_user_a"]
    }
  ]
}
```

## 数据关系（Excel 是唯一正本）

`recharge_ledger.xlsx` 是台账与客户映射的唯一正本，机器人直接读写这份工作簿，不再有 SQLite 派生关系：

- 工作表「充值台账」：两行表头 + 23 个业务列（A~W）；X~AA 为隐藏辅助列「条目编号 / 登记时间 / 在线记录号 / 处理状态」，请勿手动改动或删除。第 3 行起每行一条记录。
- 工作表「客户映射」：列为 账户ID / 客户简称 / 主体名称 / 来源 / 更新时间。来源为「种子迁移」「登记」「回执」「人工」等。
- 每次写入前自动备份到 `output/backup/ledger_auto_<时间戳>.xlsx`（保留最近 50 份）。
- 写入采用临时文件 + 原子替换。如果机器人写下时文件正被 Excel/WPS 打开占用，本单会进入待写队列 `pending_ledger_entries.json` 并在群内多回一行说明，后台任务每 30 秒自动补写，文件释放后写入台账并补推在线表。

## 台账字段

三组共 23 列：

- 客户下单（运营填）：下单日期、投放平台、端口（渠道-端口）、客户名称、主体名称、账户ID、对客政策、下单金额（现金）、应充值金额（币）、对外打款金额、服务费金额（现金）
- 到款情况（财务填）：提单号、对内政策、撤资留抵金额、到款金额、到款时间、打款人、到款主体
- 退款情况（财务填）：退款金额（现金）、渠道收款账户、收款账号、开户行、备注

## 目录结构

```
qudaochongzhi/
├── main.py                # 入口：日志、配置校验、单实例锁、消息去重、路由、后台维护与启动
├── config.py              # 从 .env 读取配置
├── core/
│   └── im_channel.py      # 自研 IM 渠道统一接口与消息归一化结构
├── ledger/
│   ├── recharge_ledger.py # 台账字段定义与固定公式
│   ├── excel_store.py     # Excel 台账存储：读写、备份、查重、排队、客户映射累计
│   ├── excel_exporter.py  # 台账工作簿样式与整表渲染
│   ├── smartsheet_sync.py # 企微在线智能表格 Webhook 增量推送
│   ├── receipt_verify.py  # 回执与台账核验
│   ├── group_registry.py  # 群注册表：群用途、发送者白名单、充值发布群解析
│   └── user_store.py      # userid → 姓名 映射（user_map.json）
├── recharge/
│   ├── recharge_detector.py   # 充值意图与文本字段识别
│   ├── recharge_request.py    # 群消息解析、客户消歧、校验、生成台账记录
│   ├── image_fields.py        # 打款截图与充值回执字段解析
│   ├── charge_publish.py      # 核算与结构化充值单生成、处理状态常量
│   └── chat_target.py         # 向充值发布群发送文本的统一出口
├── ocr/
│   └── ocr_tencent.py     # 腾讯云 OCR 封装
├── channels/
│   ├── http_kit.py        # 本地 HTTP 服务公用解析/响应工具（rpa_adapter 与 im_gateway 共用）
│   ├── im_gateway.py      # 自建网关：对机器人提供收发接口，对下走 Transport（sim 模拟 / ui 本机客户端）
│   ├── rpa_adapter.py     # RPA / 协议服务适配：本地回调接收、HTTP 发送与图片下载
│   ├── wxwork_hook_transport.py  # PC Hook 通道（Transport 实现）：回调归一化与发送接口组包
│   ├── wxwork_ui.py       # 企微 Windows 客户端 UI 自动化原语：PrintWindow 截图、本地 OCR、聊天解析、键鼠输入
│   └── ui_transport.py    # 本机企微客户端 UI 通道（Transport 实现）：轮询群消息入站、搜索会话发文本
├── handlers/
│   ├── common.py          # 通道状态、群回复与图片 OCR、台账后台补写
│   ├── recharge.py        # 外部充值需求群处理：模板解析、打款截图收集、登记台账
│   └── publish.py         # 内部充值发布群处理：核算发布指令与回执截图核验
├── scripts/
│   ├── hook_capture.py    # 企微 Hook 回调抓包工具（试用与对接阶段使用）
│   ├── local_sim.py       # 本地模拟运行：模拟外部群/内部群全链路演示与常驻模拟环境
│   ├── manage_customers.py    # 客户映射命令行维护（读写工作簿「客户映射」页）
│   └── manage_user_map.py # 发起人映射命令行维护
├── tests/                 # 单元与链路测试（python -m unittest discover -p "test_*.py"）
├── group_registry.example.json  # 群注册表模板（复制为 group_registry.json 后按实际群 ID 填写）
├── group_registry.json    # 本地群注册表（不提交）
├── requirements.txt
├── .env.example
├── .env                   # 本地凭证，不提交
├── Dockerfile
├── docker-compose.yml
├── recharge_ledger.xlsx   # 运行时 Excel 台账（唯一正本）
├── pending_ledger_entries.json  # 运行时不定期出现：待写队列
└── user_map.json          # 运行时：发起人姓名映射
```

## 快速开始

```powershell
pip install -r requirements.txt
Copy-Item .env.example .env
# 编辑 .env 填入 RPA 接口、回调端口与 OCR 凭证
Copy-Item group_registry.example.json group_registry.json
# 按实际群 ID 与发送者白名单编辑 group_registry.json
python -u main.py
```

看到 `自研 IM 通道已启动` 与 `RPA 本地回调服务已启动` 即就绪。启动前会校验 `RPA_BASE_URL`、`RPA_TOKEN`、`RPA_BOT_ACCOUNT_ID`、OCR 凭证与群注册表，缺项时日志会逐条列出并退出。

## 本地模拟运行（未采购企微底层通讯时）

不需要企微底层、不需要改 `.env`、不碰真实台账，直接一键演练完整链路：

```powershell
python scripts/local_sim.py demo      # 外部群需求 → 登记台账 → 核算发布 → 回执核验，跑完自动退出
python scripts/local_sim.py serve     # 常驻模拟环境，按终端提示用 curl 模拟群消息；Ctrl+C 退出
```

- 组成：`SimulatedWecomTransport`（模拟企微底层）+ `ImGateway`（自建网关）+ `main.py`（真实业务机器人），都在本进程内运行。
- 隔离：模拟数据全部写入 `output/sim/`（台账、群注册表、user_map 等），`SMARTSHEET_WEBHOOK_URL` 强制为空，不污染真实 `recharge_ledger.xlsx` 与在线表。
- 默认端口：网关 `127.0.0.1:19000`、机器人回调 `127.0.0.1:18080/rpa/events`，可用环境变量 `SIM_GATEWAY_PORT`、`SIM_CALLBACK_PORT` 改；默认令牌 `sim-token`（`SIM_RPA_TOKEN` 可改）。
- 模拟账号：机器人 `sim-bot`；外部需求群 `ext_recharge_001`（发送者 `external_user_a`）；内部发布群 `ops_recharge_publish`（发送者 `ops_user_a`）。
- 模拟图片：截图字节用 `SIM_OCR:<文本>` 代替真实图片，本进程直接把标记还原成 OCR 文本，不调用腾讯云 OCR。
- `serve` 模式接口（均需请求头 `X-RPA-Token: sim-token`）：
  - `POST /sim/messages`：`{"group_id","sender_id","content","mention_bot":true,"images":[{"filename","content_base64"}]}`
  - `GET /sim/outbox`：查看机器人发出到各群的文本/图片记录
  - `POST /sim/reset`：清空模拟记录与媒体库

## 自建网关与底层 Transport

`channels/im_gateway.py` 是机器人 ↔ 企微底层通讯之间的网关层：

- 对机器人提供 `/send_text`、`/send_image`、`/download_image`（与 `channels/rpa_adapter.py` 契约一致，`X-RPA-Token` 校验）；
- 入站由 Transport 调用 `ImGateway.emit_inbound(统一消息结构)`，网关转发到机器人回调地址；
- 底层通讯抽象为 `Transport`：`bind_gateway` / `start` / `stop` + `send_text` / `send_image` / `download_image`；
- `GATEWAY_TRANSPORT` 选择通道：`sim`（默认，内置模拟底层）或 `ui`（本机企业微信客户端 UI 自动化）。

### UI 通道（GATEWAY_TRANSPORT=ui）

适用于没采购底层通讯、本机装有并登录了企业微信 Windows 客户端（实测 5.0.16.6016）的场景。思路借鉴开源 Wecom-UI-Automation（MIT）：

- 入站：`channels/ui_transport.py` 后台线程定时用 PrintWindow 截企微主窗口（最小化也能截，不抢焦点）→ 本地 RapidOCR（`rapidocr_onnxruntime`）→ 过滤斜向水印与低置信度行 → 读取聊天面板标题，匹配群注册表中各群的 `chat_title` → 只把「他人消息」的新增尾部上报给机器人；首次看到某会话只建基线，不重放历史消息；画面无变化时跳过 OCR。
- 出站：按群 `chat_title` 用 Ctrl+F 搜索会话 → 核对标题 → 点输入框 → 剪贴板粘贴 → 回车。`WECOM_UI_ALLOW_INPUT=false`（默认）时只写 `output/ui_dryrun.jsonl`，不碰键鼠。
- 群注册表新增字段 `chat_title`（客户端里显示的会话标题，UI 通道必填）。UI 通道拿不到成员 userid，`sender_id` 是群成员显示名，`allow_senders` 要填显示名；@机器人 靠文本中的 `@显示名` 判断，显示名配在 `WECOM_UI_BOT_NAMES`，命中后 `mention_ids` 写入 `RPA_BOT_ACCOUNT_ID`。
- 只读探针（不切会话、不发消息）：`python -m channels.wxwork_ui probe` 打印当前会话标题与解析出的消息。
- 边界：需要专门的 Windows 桌面（机器人账号登录的企微客户端，轮询与发送共用）；暂不支持图片消息（群内打款/回执截图不会下载，`download_image` 抛错），首版只覆盖文本需求、核算发布指令和机器人文本回复。
- 启动：`.env` 设 `GATEWAY_TRANSPORT=ui`、`WECOM_UI_BOT_NAMES=群里@的名字`，群注册表补 `chat_title`；先 `python -m channels.wxwork_ui probe` 核对版式，再 `python -m channels.im_gateway` 启网关、`python main.py` 启机器人；确认无误后把 `WECOM_UI_ALLOW_INPUT=true` 才能真的发消息。
- 走 UI 通道时机器人仍需 `RPA_BASE_URL` 指向本机网关（`http://127.0.0.1:19000`）、`RPA_TOKEN` 与网关一致。

## 客户映射维护

优先直接改工作簿的「客户映射」页（账户ID、客户简称、主体名称），保存关闭即可，机器人下次读取生效。也可命令行：

```powershell
python scripts/manage_customers.py list
python scripts/manage_customers.py add 86389816 翡翠王朝 云南翡翠王朝网络科技有限公司
python scripts/manage_customers.py find 翡翠王朝
python scripts/manage_customers.py import output/customer_seed.json
```

自动累计规则：登记时把消息里的客户名称、主体名称按账户ID累计进映射；回执核验通过后把回执公司名记为该账户的主体名称并回填台账缺失的主体。两处都只在原值为空时补全，已有非空值以表和人工维护为准。

## 测试

```powershell
python -m unittest discover -p "test_*.py"
```

- `tests/test_recharge_request.py`：需求解析、固定公式、台账写入、回执核验
- `tests/test_ha_acceptance.py`：走自研 IM 通道路由的完整业务链路验收
- `tests/test_charge_publish.py`：核算、发布格式、状态拦截与充值群出口
- `tests/test_im_channel.py`：群注册表、消息归一化、RPA 回调/出站接口、分发闸门（未登记群/未 @/非白名单/幂等/群用途隔离）
- `tests/test_gateway_sim.py`：自建网关契约与鉴权、模拟消息注入/出站记录，以及模拟底层 + 网关 + 真实机器人全链路（需求 → 发布 → 回执）
- `tests/test_wxwork_ui.py`：UI 通道的噪声过滤/水印剔除、行合并、标题匹配、消息聚类、尾部增量、只读发送、真实轮询管线（打桩）与网关通道选择

## 推荐模板与已知边界

外部充值需求群请按固定模板发送（字段缺失时直接回复缺少原因，不猜测）：

```
下单日期：
投放平台：
渠道合作方：
客户名称：
充值账号ID：
对客政策：
充值金额：
对内政策：
```

- 群聊必须 @机器人；只处理群注册表里已登记且启用的群。
- 非白名单发送者 @机器人 只收到登记提示，不执行任何操作。
- 纯打款截图单独发送不会并入已有台账；打款截图请与需求文字放在同一条消息。
- 回执核验只在 `publish_order` 内部群生效；外部需求群收到回执图片不会回复台账明细。
- 回执必须同时满足公司名称（主体）、账户ID、金额与台账一致且方向为支出，才回复「核验金额、账户无误」；差异时回复明细，不通过。回执不写入台账。
- 退款相关字段保留但暂不填写。
- 在线智能表格为单向增量推送，不反向回写 Excel。
- 运营手工修改台账时请同步维护「客户映射」页。

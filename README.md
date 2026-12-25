# 渠道充值台账机器人

自研 IM 通道驱动的渠道充值台账机器人：在已登记的外部充值需求群识别充值需求，解析客户打款截图，登记完整渠道充值台账；登记成功后自动核算台账并把结构化充值单发送到内部充值发布群，运营按单充值并发回执截图，核验通过后携回执截图通知外部群客户已充值成功。台账与客户映射都在同一个 Excel 工作簿中维护，并增量推送到企微在线智能表格。

> 完整文档见 [docs/README.md](docs/README.md)（业务概述与流程、业务规则与计算口径、系统架构与模块、接入通道与部署运维、测试与验收）。原企微官方智能机器人 SDK 通道已移除（官方机器人无法进入外部群）。旧版工单功能与 SQLite 数据库结构仅作为历史技术资产保留在 git 历史中。

## 当前能力

1. 外部充值需求群 @机器人发送充值需求：支持固定模板，也支持客户自然写法（首行客户名称 + `千川账户ID：xxx` / `ADQ账户ID：xxx` + `充值20,000.00币`，多平台多账户分别写金额），机器人解析字段、按固定公式换算并写入 Excel 台账（`recharge_ledger.xlsx`），回复「已登记台账」。
2. 支持文字 + 打款截图（两条独立消息）：模板声明「收款金额」时先挂起，等同一发送者在该群 30 秒内补发打款截图（收到图后静默 3 秒结束，总上限 45 秒）；自然写法使用同样的等图窗口（首图 30 秒、静默 3 秒、上限 45 秒）；OCR 提取到款金额、到款时间、打款人、到款主体写入台账到款字段（手机银行回单 `转给XXX` 识别为到款主体）。多账户多图按规则逐行回填或整单合并记首行并合并单元格。
3. 政策点位自动沿用与首次补充：登记时按账户ID从台账历史取最近有效对客/对内政策（消息里的政策冲突时以台账历史为准并提醒）；新账户无历史时对客政策记「待确认」、派生金额留空，正常登记后由运营在台账补齐政策；后续同账户需求自动沿用，自动核算时空白的下单现金/对外打款按公式自动补算并回填台账。另支持垫款/备款（到款主体记「回款」）、10 分钟重复登记拦截（加「确认新单」可放行）、客户映射消歧与缺失字段阻断。
4. 登记成功后自动核算并发布充值需求（运营无需发指令）：按涉及账户ID核算台账行，全部通过后按（渠道合作方、客户名称、对客政策）分组反推「一客户一单、多账户合并」的结构化充值单（字段对齐业务示例：渠道合作方/客户名称/收款金额/充值金额/充值账号ID 多行/对客政策/打款截图），文本与客户打款截图发送到内部充值发布群，发送成功后标记「已发布」；存在差异、缺字段或发送失败时阻断发布且不标状态，运营补齐台账后后台每 30 秒自动重试发布。
5. 内部充值发布群收到资金账户记录回执截图时核验台账：回执方向须为支出，且公司名称（客户主体）、账户ID、金额（应充值金额币）三项同时匹配才通过；多候选按「未复核 > 已发布 > 新行」优先，全部已复核时拒绝重复核验；通过后回复「核验金额、账户无误」并逐条列出条目号/客户/账户ID/应充值金额，累计客户映射、回填缺失主体、标记「已复核」。
6. 核验通过后自动通知外部群：按台账「来源群ID」分组，先发回执原图（`send_image`）再发【充值完成通知】文案（含客户、账户ID及金额、合计充值），成功后记录「通知客户时间」；发送失败写入台账同目录 `pending_customer_notifications.json`，后台每 30 秒重试。历史无来源群ID的记录只核验不通知。
7. 客户关系自动累计：登记与回执核验时自动学习客户简称与主体名称写入「客户映射」页；只补空、不覆盖已有值。运营也可直接改该页。
8. 登记后增量推送到企微在线智能表格（当前只新增镜像，以 Excel 为正本；留空 Webhook 则不启用）。
9. 外部群个人微信成员 @ 机器人时回调 `at_list` 为空，按 `WECOM_HOOK_BOT_NAMES` 文本兜底识别；外部群非模板闲聊静默忽略，不登记姓名；内部发布群保留发起人姓名自助登记（`user_map.json`）。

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

- 工作表「充值台账」：两行表头 + 23 个业务列（A~W）；X~AE 为隐藏辅助列「条目编号 / 登记时间 / 在线记录号 / 处理状态 / 来源群ID / 发起人 / 打款截图 / 通知客户时间」，请勿手动改动或删除（旧工作簿启动时自动补新列）。第 3 行起每行一条记录。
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
│   ├── notify_store.py    # 外部群充值完成通知待发队列（失败重试）
│   ├── group_registry.py  # 群注册表：群用途、发送者白名单、充值发布群解析
│   └── user_store.py      # userid → 姓名 映射（user_map.json）
├── recharge/
│   ├── recharge_detector.py   # 充值意图与文本字段识别
│   ├── recharge_request.py    # 群消息解析、客户消歧、校验、生成台账记录
│   ├── image_fields.py        # 打款截图与充值回执字段解析
│   ├── charge_publish.py      # 核算与结构化充值单分组渲染、处理状态常量
│   ├── customer_notify.py     # 外部群「充值完成通知」文案
│   └── chat_target.py         # 向充值发布群发送文本的统一出口
├── ocr/
│   └── ocr_tencent.py     # 腾讯云 OCR 封装
├── channels/
│   ├── http_kit.py        # 本地 HTTP 服务公用解析/响应工具（rpa_adapter 与 im_gateway 共用）
│   ├── im_gateway.py      # 自建网关：对机器人提供收发接口，底层固定 Wecome PC Hook
│   ├── rpa_adapter.py     # RPA / 协议服务适配：本地回调接收、HTTP 发送与图片下载
│   └── wxwork_hook_transport.py  # PC Hook 通道（Transport 实现）：回调归一化与发送接口组包
├── handlers/
│   ├── common.py          # 通道状态、群回复与图片 OCR、台账后台补写
│   ├── recharge.py        # 外部充值需求群处理：模板解析、打款截图收集、登记台账
│   └── publish.py         # 内部充值发布群处理：核算发布指令与回执截图核验
├── scripts/
│   ├── hook_capture.py    # 企微 Hook 回调抓包工具（试用与对接阶段使用）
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
├── pending_customer_notifications.json  # 运行时不定期出现：外部群通知失败队列（台账同目录）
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

## 自建网关与底层 Transport

`channels/im_gateway.py` 是机器人 ↔ 企微 PC Hook 之间的网关层：

- 对机器人提供 `/send_text`、`/send_image`、`/download_image`（与 `channels/rpa_adapter.py` 契约一致，`X-RPA-Token` 校验）；
- 入站由 Transport 调用 `ImGateway.emit_inbound(统一消息结构)`，网关转发到机器人回调地址；
- 底层通讯抽象为 `Transport`：`bind_gateway` / `start` / `stop` + `send_text` / `send_image` / `download_image`；当前唯一实现为 `WxWorkHookTransport`（Wecome PC Hook）。

### PC Hook 通道（Wecome-Work-Hook）

通过本机 Wecome-Work-Hook 工具接入企微 PC 客户端（实测适配企微 5.0.3.6005）：

- 端口：Wecome HTTP `8888`、当前实例 `port`（如 `1273`，写入 `WECOM_HOOK_INSTANCE_PORT`）；Wecome 把消息回调到本机 `http://127.0.0.1:19210/hook/events`；自建网关 `19000`；机器人回调 `18080`。
- 入站：文本消息 `msg_type=2`、图片消息 `msg_type=14`；`type="api_call"` 日志推送、单聊、未登记群直接丢弃；`is_self_msg=1` 默认丢弃防回环。
- 外部群个人微信成员 @ 机器人时 `at_list` 为空，正文保留 `@显示名 ` 前缀，按 `WECOM_HOOK_BOT_NAMES` 兜底识别并剥离。
- 图片下载：企微来源 `source_type=2` 走 `/api/cdn/vwork-image`；个人微信来源 `source_type=1` 走 `/api/cdn/vperson-file`。
- 试用单账号联调开关：`WECOM_HOOK_ACCEPT_SELF=true`（接收本账号消息）、`WECOM_HOOK_SELF_MENTION_PREFIX=小易`（本人账号前缀模拟 @）；正式独立小号必须关闭/清空。
- 完整启动步骤、回调字段口径与故障排查见 [docs/04-接入通道与部署运维.md](docs/04-接入通道与部署运维.md)。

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

- 全部 8 个测试文件归档在 `tests/`，当前共 **127 项**，测试分布与覆盖见 [docs/05-测试与验收记录.md](docs/05-测试与验收记录.md)：
  - `tests/test_recharge_request.py`：需求解析（含自然写法：千川/ADQ 账户ID、自然充值金额、首行客户名、多账户金额归属）、默认值与别名、固定公式、客户映射、校验、台账写入、银行回单与回执核验
  - `tests/test_ha_acceptance.py`：走自研 IM 通道路由的完整业务链路验收
  - `tests/test_charge_publish.py`：核算、分组结构化充值单格式、状态拦截与充值群出口
  - `tests/test_im_channel.py`：群注册表、消息归一化、RPA 回调/出站接口、分发闸门与外部群闲聊边界
  - `tests/test_recharge_image_collect.py`：挂起等打款截图窗口、自然写法等图、同发送者收图、旧模板作废、超时与多图分配
  - `tests/test_hook_transport.py`：Hook 回调归一化、外部个微 @ 文本兜底、企微/个微来源图片引用与下载、发送与入站过滤
  - `tests/test_hook_capture.py`：Hook 抓包工具
  - `tests/test_sop_upgrades.py`：政策历史回填与冲突、新账户待补政策+核算自动补算、结构化充值单示例格式与分组、内部群文本+打款截图发送、回执真实 OCR 夹具 5 条核验、候选优先级与防重、核验通过携截图通知外部群、通知失败队列重试

## 推荐模板与已知边界

外部充值需求群支持固定模板与客户自然写法（字段缺失时直接回复缺少原因，不猜测）。

推荐模板：

```
下单日期：
投放平台：
渠道合作方：
客户名称：
充值金额：
充值账号ID：
91071050        1085
对客政策：
对内政策：
```

客户自然写法（已支持，可多平台多账户分别写金额）：

```
知予慕禾
千川账户ID：1883278207191067
充值20,000.00币
ADQ账户ID：1234567890
充值10,000币
```

- 群聊必须 @机器人；只处理群注册表里已登记且启用的群，发送者必须在白名单内。
- 模板写了「收款金额」或客户使用自然写法时，机器人在原消息挂起等待同一发送者补发打款截图（首图 30 秒内，收到图后静默 3 秒、总上限 45 秒）；同一发送者新需求会作废旧需求；纯图片无文字只回提示。
- 未写收款金额的模板与自然写法到点按无截图登记；垫款/备款（备注或原文含垫款、备款、垫资）直接登记且到款主体记「回款」。
- 政策点位默认从台账历史按账户ID回填；无历史的新账户对客政策记「待确认」、下单现金/对外打款留空，由运营在台账补政策，后台自动核算时补算回填并发布；消息里的多档政策仍不自动选档。
- 10 分钟内同账户同金额同政策重复登记会被拦截，在需求中加一行「确认新单」可放行。
- 回执核验只在 `publish_order` 内部群生效；回执必须为支出方向，且公司名称（主体）、账户ID、金额与台账「应充值金额（币）」一致才通过；差异时回复明细，不通过。回执不写入台账，核验通过后按来源群向外部群发送回执截图+充值完成通知（不支持发送时 @ 客户）。
- 目前仅「资金账户记录」多行回执接入自动核验（真实运营截图已验证）；单张充值成功回执只解析字段并回复尚未接入核验。
- 结构化充值单对客政策显示为百分比（如 8.5%，台账只存乘数）；若需显示「内循对私8.5%」这类原文前缀需另行维护映射。
- 退款相关字段保留但暂不填写；在线智能表格为单向新增镜像，不反向回写 Excel。
- 完整业务规则见 [docs/02-业务规则与计算口径.md](docs/02-业务规则与计算口径.md)。

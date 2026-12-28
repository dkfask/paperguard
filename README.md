# PaperGuard — 论文格式全流程约束系统

基于 **FastAPI + Vue 3** 的 Web 应用,把论文格式从"事后检查"变为"**写作时约束**":

- **模板约束写作**:教师在线配置论文模板(章节结构 + 每类元素的字体/字号/行距/缩进/分页规则 + 封面字段),学生从零开始写作时,结构由模板生成、排版样式自动应用且不可修改,只需填写内容
- **一键导出 docx**:写作内容按模板生成符合规范的 `.docx`,可直接提交
- **上传检查兜底**:对已有 `.docx` 按 YAML 规则包(GB/T 7713、GB/T 7714、校规)检查并自动修复,原文件永不被修改,上传文件仅在处理期间使用

## 当前试点范围

单学校试点仅开放教师、学生和系统管理员。保留论文写作、模板、提交审核、过程材料、消息、
通用文档，以及教师个人写作和自用模板；系统管理员继续负责身份审核和必要管理。
学院管理员及其他未开放角色不能登录，旧会话和直接接口请求也会被拒绝。
新注册的 `user` 仅用于申请教师或学生身份，审核通过前不能进入业务功能；社会用户入口暂停。
已有账号及其内容不删除，系统管理员可将关闭角色的账号调整为开放角色。
显式批准并持久化的平台运维绑定继续按原授权校验，不由客户端角色字段授予权限。
这些限制是代码中的试点策略，不会自动修改生产配置或历史数据库记录。

## 架构

```
┌──────────────────────────┐   HTTP    ┌──────────────────────────────┐
│  Vue 3 前端               │ ───────▶ │  FastAPI 后端                 │
│  · 模板管理 (章节+样式)    │  /api/*  │  · 模板 / 项目 / 工作流 / 归档  │
│  · 结构化写作 (锁定样式)   │          │  · 核心引擎 (检查/修复引擎)     │
│  · 上传检查 / 报告         │          └──────────────────────────────┘
└──────────────────────────┘
```

- **backend/app/models/** — 模板(章节树 + TextStyle)与写作项目(段落块)数据模型
- **backend/app/core/export/** — 按模板生成 docx 的导出引擎
- **backend/app/core/** — 检查引擎(不可变 IR → YAML 规则包 → JMESPath/JSONLogic → 修复回写)
- **backend/app/db.py** — SQLite 存储(可用 `PAPERGUARD_DB_PATH` 覆盖)
- **frontend/** — Vue 3 + Vite:模板编辑页、写作页、上传检查页
- **工作流闭环** — 批次/阶段/成员导入、阶段配置版本、任务、提交快照、教师审核、过程材料、消息、报表和归档包
- **小程序（MP0–MP3，真机 UAT 仍 BLOCKED）** — uni-app 微信小程序（微信登录/校内账号绑定、任务/提交详情/审阅/消息/账号安全 Tab）；`miniprogram/package.json` 的 `test:flow` 覆盖 MP1–MP3 流程、隐私与预检逻辑，真机门禁 `UAT-MP-DEVICE` 仍为 BLOCKED，长篇写作继续使用桌面端

## 快速开始(本地开发)

```bash
# 后端管理员 bootstrap 密码(至少 12 位, 含字母和数字)
export PAPERGUARD_ADMIN_PASSWORD='请替换为强密码'
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt          # 仅运行服务
pip install -r requirements-dev.txt      # 需要跑测试时用这个(含 pytest/Pillow)
uvicorn app.main:app --reload          # http://localhost:8000

# 前端 (Node 24，与 frontend/Dockerfile 及 CI 一致)
cd frontend
npm install
npm run dev                            # http://localhost:5173 (自动代理 /api)
```

浏览器打开 http://localhost:5173:

1. **模板管理** — 编辑内置模板或新建(章节结构、每类元素样式、封面字段)
2. **我的论文** — 选择模板新建论文,进入结构化写作(左侧章节树,右侧锁定样式编辑器)
3. **导出 docx** — 写作页右上角一键导出
4. **上传检查** — 对已有 docx 做格式检查/修复
5. **AI 写作助手** — 写作页内润色/续写段落,按正文一键生成 摘要/Abstract/关键词

## AI 写作助手

配置优先级为：**用户自带配置 → 所属学校配置 → 平台全局默认 → 环境变量默认**。
管理员接口可用 `organization_id` 指定学校；不传时操作平台全局默认。当前管理页面
仍配置全局默认，学校覆盖通过受控管理接口配置。OpenAI 兼容端点使用
`/chat/completions`，以 `/anthropic` 结尾的端点使用 Anthropic Messages 协议。

- **环境变量默认模型**：

  ```bash
  export PAPERGUARD_AI_BASE_URL='https://api.openai.com/v1'
  export PAPERGUARD_AI_API_KEY='<由受控环境注入，不写入仓库>'
  export PAPERGUARD_AI_MODEL='<供应商实际支持的模型>'
  # PAPERGUARD_AI_TIMEOUT 默认 60 秒
  ```

  本地 `.env` 已被 gitignore；显式环境变量优先。生产凭据由受控环境注入，
  不在报告、日志或页面中回传明文。

- **离线幂等切片（SQLite/local mock）**：AI 请求按 `tenant/member + action + Idempotency-Key` 隔离；同域同载荷只派发一次，unknown 不自动重发。历史 `(user_id,key)` 记录不自动回填租户；这不是收费、生产迁移或最终对账能力。
- **用户自带模型（BYOK）**：仅本账号生效。保存、清除、管理员修改均记录审计元数据；
  密钥和论文正文不进入审计。系统已有密钥时，管理员保存配置可留空 API Key 以保留原值。
- **邮件验证**：配置 Resend 的 `PAPERGUARD_RESEND_API_KEY` / `PAPERGUARD_RESEND_FROM`，
  或 SMTP 的 `PAPERGUARD_SMTP_HOST` / `PORT` / `USER` / `PASSWORD` / `FROM`。
  **未配置邮件服务时，邮箱注册、验证码发送和邮箱绑定明确返回 `EMAIL_NOT_CONFIGURED`，
  不降级为免验证成功**。无邮箱的兼容账号注册与学校统一注册是独立路径。
- **忘记密码**：登录页通过已绑定并验证的邮箱恢复账号。使用
  `password_reset` 用途验证码（10 分钟有效、60 秒发送间隔、连续输错 5 次锁定），
  新密码至少 12 位且含字母与数字。重置成功后验证码失效，原有全部会话撤销；
  不自动登录、不改变角色或账号状态。未绑定/验证邮箱或邮件服务未配置时，
  页面提示联系导师或管理员。登录及恢复失败只显示提示信息，请求 ID 保留为内部诊断字段。
  恢复验证码使用现有 `PAPERGUARD_SECRET_KEY` 主密钥计算绑定邮箱的 HMAC，
  主密钥缺失时拒绝发码和重置；不接受旧的无密钥验证码摘要。
  停用账号拒绝恢复、登录与会话访问；待审核账号仍保留原有审批限制。
  登录签发会话时在事务内复查密码快照，阻止旧密码登录与重置并发产生有效会话。
  改密、首次设置密码、邮箱绑定及教师重置共用凭据快照复查；
  身份和组织信息保存只更新对应字段，避免旧请求覆盖已经恢复的密码。
- **静态密钥保护**：配置 `PAPERGUARD_SECRET_KEY` 后，新写入供应商密钥以 AES-GCM
  `pgsec1$...` 格式加密并校验完整性，页面仅显示脱敏摘要。主密钥使用至少 32 字节随机值，
  通过受控环境保存，和数据库备份分开保管，恢复时使用原主密钥，**不得直接换新值**。
  缺少主密钥、发现明文存量凭据或解密失败均 fail-closed，不会静默回退到其他供应商；
  存量明文迁移必须在受控维护窗口完成。
- **运行治理**：SSRF 防护、数据接收方披露、每日调用次数配额、突发限流、用量记录和
  上游熔断已实现。默认每用户每 UTC 日 200 次、每分钟 10 次，可用
  `PAPERGUARD_AI_DAILY_QUOTA` / `PAPERGUARD_AI_BURST_PER_MINUTE` 调整；
  熔断默认连续 5 次失败后打开，30 秒后允许恢复探针，可用
  `PAPERGUARD_AI_BREAKER_THRESHOLD` / `PAPERGUARD_AI_BREAKER_RESET_SEC` 调整。
  新的 W-08/C1 前置切片把请求登记、分钟/日非付费 quota 预留、审计和 reservation 状态放进同一 SQLite 事务；`unknown` 持有不自动释放或重发，仍不代表余额、收费或财务账务。

### 商业化边界：已有运行用量，尚无收费账务

`ai_usage` 与次数配额用于运行控制，**不是余额、token 成本或财务账本**。
当前熔断拒绝也计入请求次数；这不代表供应商已收费，不能直接据此对用户扣款。
当前没有充值、订阅、套餐、支付、发票、余额扣减和资金对账能力。

商业化按 [商业化范围与放行条件](docs/product/商业化范围与放行条件_20260930.md)
推进：先完成非付费试点运营与权益设计，再在计费主体、BYOK、免费额度、失败结算、
价格和数据退出规则明确后实现账务与支付。该范围文档是设计与验收边界，不是上线声明。

### 发布身份与验收证据

代码提交、PR/CI、部署版本、运行探针与真实业务验收分别记录，不能互相替代。
生产文本标记 `current-release` 与 JSON 标记 `current-release.json` 通过
`ops/sync-release-markers.py` 核验后同步；脚本默认只读，后端源码及前端产物
任一摘要不匹配即失败关闭，只有显式 `--write` 才备份旧 JSON 并原子更新元数据。
它**不部署代码、不重启服务，也不会把较新的测试提交伪装成生产版本**。

```bash
python3 ops/sync-release-markers.py source-manifest \
  --repo /absolute/path/to/paperguard --revision <实际部署的完整提交> \
  > /secure/operator/path/source-checksums.json

# 在目标服务器上，先只读核验；确认后才加 --write
python3 ops/sync-release-markers.py sync \
  --root /home/ubuntu/paperguard --webroot /var/www/paperguard \
  --expected-release <current-release 中的实际版本> \
  --source-manifest /secure/operator/path/source-checksums.json
```

前端发布时可传入 `PAPERGUARD_RELEASE_SOURCE_MANIFEST` 接入同一核验；未提供源码清单
时不声称 JSON 标记已同步。元数据校正的时间记录为 `marker_updated_at`，不捏造部署时间。
最新收口记录见 [CI、审计与异常恢复报告](docs/reports/CI审计与异常恢复收口_20260930.md)，
尚未放行项见 [未决项](docs/evidence/未决项_20260913.md)。
2026-09-30 已复核追加验收提交 `0740f8f` 的四组 workflow、七项检查全部通过；
后续提交仍须重新读取 PR 最新 head 的 CI。生产管理员审计已通过生产浏览器核验；生产恢复演练、
失败归档任务处置、其他角色完整 UAT 仍是未决项，商业化仅完成范围设计。

### 后端构建身份与发布闭环

匿名 `GET /api/version` 返回 `component=backend`、完整 `source_revision`、
`release_id`、`build_id`、UTC `built_at`、可空的 `product_version` 与
`identity_status`，响应带 `Cache-Control: no-store`。接口不访问数据库、Git 或运行时
环境变量；进程创建时从已安装模块旁的 `_build_info.json` 读取一次，并核对后端源码摘要。
有效声明返回 200 / `declared`；元数据缺失返回 503 / `missing`，字段冲突、源码漂移或
不安全文件返回 503 / `invalid`，所有身份字段置空。`declared` 是构建身份声明，不能
单独证明前端、worker、小程序、数据库或整个部署已验证。
503 同时使用现有 `ErrorBody` 错误字段与关联 `request_id`，保持错误契约和身份空值一致。

发布 ID 采用 `<SHA前7位>-<发布标签>-b<UTC构建ID>`，例如
`00ee4c9-p0-1-b20261008T145019Z`；完整 SHA 始终单独保留。构建 ID 格式为
`YYYYMMDDTHHMMSSZ`。产品版本只接受显式 SemVer（如 `0.3.0-rc.1`），尚未统一产品版本时
保持 `null`，不能从不同组件的包版本猜测或自动分配产品版本。

在明确提交的干净源码/制品目录中冻结身份（只读取 Git，不创建提交）：

```bash
python3 ops/freeze-build-identity.py --repo /absolute/path/to/paperguard \
  --revision <已批准发布的40位完整SHA> --build-id <UTC构建ID> --release-label p0-1
# 可选：--app-dir <实际打包的backend/app目录> --product-version <已批准产品版本>
PAPERGUARD_REQUIRE_BUILD_IDENTITY=1 docker compose build
```

生成的 `backend/app/_build_info.json` 为构建期生成文件，不提交 Git（已在 `.gitignore:2` 忽略，避免路径检查误报为仓库缺失文件），必须随相同后端源码一起打包。
冻结器逐文件比对所指定提交的应用源码，并核验 `--repo/backend` 中的 Dockerfile、
requirements.txt、.dockerignore 及可选的 Dockerfile.dockerignore；修改、缺失或额外源码、
未提交的上述构建输入均拒绝生成身份。`--app-dir` 只指定封装的应用源码，不改变 Docker
上下文；Docker 构建仍须使用已核验的 `--repo/backend`。Docker 构建遇到
无效声明始终失败；本地开发允许缺失声明，但 `/api/version` 保持 503。
release-preflight 会冻结当前检出 SHA，严格构建三个镜像，并比对容器版本接口与发布 ID。
未提交修改不能借旧提交 SHA 获得新的发布身份或最新提交 CI 证据。

main 每次发布必须完成以下闭环，失败时停止推进并使用已核验的恢复方案：

1. 固定完整 SHA，确认该 SHA 的测试和 release-preflight 全绿；记录目标、窗口、
   回滚负责人及可恢复的上一版本（非 Docker 服务器使用源码/前端/依赖快照）。
2. 明确数据库与资产路径，完成一致备份、副本迁移演练和恢复核验；按授权执行部署，
   记录实际部署 SHA、发布 ID、时间与制品摘要。
3. 逐项核验 live / ready 200、版本声明与部署 SHA 一致、所需 OpenAPI 路由、前端；
   小程序品牌需实际客户端验收。暂停或未执行项必须明确保留。
4. 使用 GitHub Environment `paperguard-online-verification` 中用户提供的三项秘密值，
   手动触发 online-verification，输入部署记录中的完整 `expected_backend_revision`。
   workflow 绿色且 evidence artifact 的后端 SHA 匹配后，才结束发布。

线上验证脚本需要 Python >=3.10、curl 和 jq，复用后端的日期 / SemVer 身份校验。
受控本地配置注入环境后，等价验证命令为：

```bash
PAPERGUARD_ONLINE_EXPECTED_BACKEND_REVISION=<部署记录中的完整SHA> bash ops/online-verify.sh
bash ops/test-online-verify.sh  # 回环 mock 契约，不访问生产
```

新版 evidence（format_version=3）分别记录 `verifier_source_revision` 和
`deployed_backend.source_revision`；前者绝不能替代后者。未提供期望 SHA 的本地检查只
检查身份声明，不能作为一次发布的 SHA 对账验收。旧制品没有版本接口，须先部署包含
该功能且已冻结身份的提交，不能对旧制品跳过版本检查以制造新门禁绿灯。

## Docker 部署(服务器)

```bash
# 1. 服务器安装 Docker + Docker Compose 后:
git clone https://github.com/dkfask/paperguard.git
cd paperguard
# 完成上节授权/备份闭环，检出已通过 CI 的发布 SHA，注入受控配置后:
python3 ops/freeze-build-identity.py --repo "$PWD" \
  --revision <已批准的完整SHA> --build-id <UTC构建ID> --release-label p0-1
export PAPERGUARD_REQUIRE_BUILD_IDENTITY=1
docker compose up -d --build

# 2. 访问
#    前端:  http://服务器IP:8080
#    后端不直接暴露, 由前端 Nginx 代理 /api
```

- 数据(论文项目 SQLite + 上传图片)持久化在 Docker volume `paperguard_data`,重建/升级容器不丢数据
- 服务端 Word 排版可通过应用和 worker 的 `PAPERGUARD_SERVER_LAYOUT=1` 启用。两者须使用相同的 LibreOffice、Java、校验通过的 UNO 依赖和模板所需字体；容器需显式传入变量并挂载获准使用的字体。目录及分页证据以服务器排版为准，其他 Word/WPS 环境可能重新分页。含尚不支持的封面分页规则的模板会被拒绝交付。
- 启动时默认保留上传图片，不自动清理无引用文件。经核对和备份后，如需启用启动清理，可由受控环境显式设置 `PAPERGUARD_STARTUP_IMAGE_CLEANUP=true`；仅清理扫描判定为无引用且超过 24 小时的文件。
- `worker` 容器负责站内通知 outbox 消费和截止提醒调度，与后端共享数据库卷；可用 `PAPERGUARD_WORKER_INTERVAL_SECONDS` 调整周期
- 关键环境变量（对照当前 `docker-compose.yml` 与后端源码；未列出默认值表示无硬编码默认或按代码回退）：

  | 变量名 | 默认 / 行为 | 用途与来源 |
  | --- | --- | --- |
  | `PAPERGUARD_ADMIN_PASSWORD` | 必填，无默认 | 首次部署管理员 bootstrap 密码，长度至少 12 位（`backend/app/auth.py`；`docker-compose.yml` 强制校验） |
  | `PAPERGUARD_SECRET_KEY` | 无默认（缺失则 fail-closed） | 部署主密钥（推荐 ≥32 字节随机值，独立于 DB 备份保管），用于供应商凭据 AES-GCM 静态加解密及密码恢复验证码 HMAC（`backend/app/services/secret_store.py`） |
  | `PAPERGUARD_CORS_ORIGINS` | 后端默认 `http://localhost:5173`；compose 默认 `http://localhost:8080` | 逗号分隔的允许跨域来源（`backend/app/main.py`、`docker-compose.yml`） |
  | `PAPERGUARD_DATA_DIR` | 默认 `backend/data`；compose 设为 `/app/data` | 运行时数据根目录（上传图片、归档等；`backend/app/db.py`） |
  | `PAPERGUARD_DB_PATH` | 默认 `data_dir()/paperguard.db`；compose 设为 `/app/data/paperguard.db` | SQLite 数据库路径；设定时其父目录优先级高于 `PAPERGUARD_DATA_DIR`（`backend/app/db.py`） |
  | `PAPERGUARD_SQLITE_JOURNAL_MODE` | 留空不强制切换 | SQLite 日志模式，仅支持 `delete` 或 `wal`（设为 `wal` 时连接启用 `PRAGMA synchronous = NORMAL`；非法值启动报错，`backend/app/db.py`） |
  | `PAPERGUARD_JAVA_PATH` | compose 设为 `/usr/bin/java`；未设时回退 `PATH` 中的 `java` | 服务端排版使用的 Java 运行时路径（`backend/app/services/office_layout.py`） |
  | `PAPERGUARD_OFFICE_JAR` | compose 设为 `/app/office/libreoffice.jar` | 已校验摘要的排版 JAR 路径；显式配置后若文件缺失、摘要不符或缺少 Java 则拒绝降级执行（`backend/app/services/office_layout.py`） |
  | `PAPERGUARD_SOFFICE_PATH` | 未设时依次查找 `PATH` 中的 `soffice`、`libreoffice` | LibreOffice 可执行文件路径，用于旧版 `.doc` 转换与服务端排版（`backend/app/services/legacy_word.py`、`backend/app/services/office_layout.py`） |
  | `PAPERGUARD_OFFICE_FONTCONFIG` | 留空 | 可选字体配置文件路径；配置后若文件不存在则拒绝执行排版（`backend/app/services/office_layout.py`） |
  | `PAPERGUARD_WORKER_INTERVAL_SECONDS` | compose 默认 `30` | worker 轮询间隔秒数（`docker-compose.yml`） |
  | `PAPERGUARD_REQUIRE_BUILD_IDENTITY` | compose 默认 `0` | 镜像构建期是否强制要求已冻结的 `_build_info.json`（发布构建应设为 `1`） |

- 部署脚本与示例配置提示：`deploy.sh` 头部注释提到的 `--rebuild` 参数目前脚本未解析（实际仅判断 `${1:-}` 是否为 `--no-pull`，否则仍先执行 `git pull --ff-only`，且构建命令为 `docker compose up -d --build`，不包含 `--no-cache`）；脚本当前仍探测静态 `/api/health`（未改脚本），正式/staging 就绪与版本核验请以 `/api/health/ready` 与 `/api/version` 为准（见 `docker-compose.staging.yml` 与 `.github/workflows/release-preflight.yml`）。仓库根目录 `.env.example` 仅含部分示例变量（AI 默认模型、小程序凭据、Resend 邮件），完整键名以本节与 `docker-compose.yml` 为准。
- 小程序服务端还需在受控 secrets 中设置 `PAPERGUARD_WECHAT_APP_ID`、`PAPERGUARD_WECHAT_APP_SECRET` 和独立的 `PAPERGUARD_MP_BINDING_SECRET`; 未配置时 MP 登录保持关闭并返回明确错误码
- 订阅消息模板映射通过环境变量 `PAPERGUARD_WECHAT_SUBSCRIBE_TEMPLATES` 下发 JSON（事件类型 → 模板 ID），源码与 compose 不写入可用凭据或模板字面量；未配置时只走站内消息
- 微信真机 / 合法域名 UAT 前置：在 `miniprogram/` 执行 `npm run check:wechat-uat`。该门禁只打印阻塞项（合法域名、AppID、服务端凭据是否已从环境注入、订阅模板、真机点击），**不能替代开发者工具/真机验收**。`localhost`、裸 IP、`example.com` / `example.edu` 等占位域名一律失败关闭；构建微信小程序时 `VITE_API_BASE_URL` 必须是备案 HTTPS 域名。凭据只从受控环境读取，源码与报告不写入可用字面量。
- 试点角色与管理页面门禁：在 `frontend/` 执行 `npm run check:college-admin`（保留命令名），并跑 `backend/tests/test_policy_lifecycle.py` 与 `backend/tests/test_pilot_role_access.py`。覆盖学院管理员关闭、管理页面结构、组织树和角色落地；浏览器回归为 `frontend/e2e/pilot-role-access.spec.ts`。这是本地代码门禁，不替代线上或真实用户验收。
- 小程序隐私/分享/角标：首启需同意隐私说明（登录凭证、账号绑定、推送标识；不采集手机号/位置）；「我的」含关于与隐私政策；提交/审阅/正文页禁用分享，仅任务首页可分享；消息 Tab 用未读数设置角标。由 `miniprogram/` 的 `check:structure` 与 `test:flow` 覆盖，不是真机 UAT。
- 小程序提交详情展示教师退回理由与修订截止；预检/确认提交对逾期、已有待审、正文过期返回稳定错误码，并给出「联系教师 / 查看待审核提交 / 重新预检」下一步。仍不是真机 UAT。
- 小程序学生可撤回待审核提交（教师不能代撤）；提交历史展示修改说明与上轮未解决阻断；我的任务把已通过/归档阶段折叠为历史。由 `check:structure`、`test:flow` 与工作流 happy path 覆盖，不是真机 UAT。
- 小程序登录页用户可见名称为「论文卫士Pro」；任务、提交详情与提交确认页展示截止倒计时/逾期时长；提交确认页、提交详情与教师审阅检查页签逐条展示必交材料绑定结果，检查未完成/失败给出重新预检；提交详情时间线按提交、撤回、退回、通过事件展示；教师「其他任务」打开已有决定的只读审阅记录，审阅页在已退回/已通过后不再显示退回、通过、新增批注或人工确认。`GET /api/my-tasks` 在撤回/重开后仍用 `last_submission_id` 回填只读 `current_submission`，不把撤回提交重新排进待审队列。仍不是真机 UAT。
- 当前 PR 已落地租户/成员运行时基础、可信上下文与类型化 SaaS API 切片、限定租户 AI 元数据查询/待复核 CAS 和密钥 fail-closed；这**不等于完整多租户 SaaS**。现有业务资源全量 tenant_id/RLS、租户级恢复、对账、支付和商业放行仍未完成。不要把本地测试或 CI 绿灯宣传成 SaaS 已上线。详见 `docs/tenancy/implementation-status-20261004.md`。
- 上传检查和自动修复需要登录; 项目与图片按用户权限隔离
- 上传检查文件只在处理期间使用; 写作项目和图片会持久化到 Docker volume, 删除项目后按引用回收图片
- 导出和自动修复生成的临时文件在响应完成后清理

### 反向代理(可选,HTTPS/域名)

用 Nginx/Caddy 把 80/443 转发到 `http://127.0.0.1:8080` 即可,无需改应用配置。

### 升级

```bash
# 仅适用于本地调试
git pull
docker compose up -d --build
```

正式环境升级须按上文「后端构建身份与发布闭环」检出目标完整 SHA、执行 `ops/freeze-build-identity.py` 冻结 `backend/app/_build_info.json`，并设置 `PAPERGUARD_REQUIRE_BUILD_IDENTITY=1` 构建镜像（避免 `/api/version` 返回 503 `missing`）。

### 备份数据

```bash
docker run --rm -v paperguard_data:/data -v $(pwd):/backup alpine tar czf /backup/paperguard-backup.tar.gz -C /data .
```

## API

以下列出核心与常用公开接口（已对照 `backend/app/api/*.py` 核验；完整路由以运行实例的 OpenAPI 为准）。

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/health` | 基础健康检查 |
| GET | `/api/health/live` | 进程存活探针 |
| GET | `/api/health/ready` | 就绪探针（校验业务存储可访问） |
| GET | `/api/version` | 匿名后端构建身份声明（`Cache-Control: no-store`；缺失或无效返回 503） |
| GET/POST | `/api/templates` | 模板列表与创建 |
| GET/PUT/DELETE | `/api/templates/{tpl_id}` | 模板读取、更新与删除(结构+样式+封面字段) |
| POST | `/api/templates/admission/assess` | 保存前评估模板准入状态（不落库） |
| GET | `/api/templates/capability-gaps` | 租户作用域、无 PII 的模板能力缺口雷达（需教师/管理员） |
| GET/POST | `/api/templates/import-jobs` | 列出或提交异步 `template.import` 导入任务（POST 返回 202） |
| GET | `/api/templates/import-jobs/{job_id}` | 查询异步模板导入任务状态、阶段进度及结果载荷 |
| POST | `/api/templates/import-jobs/{job_id}/retry` | 重试作用域内可重试的失败导入任务 |
| POST | `/api/templates/strip-comments` | 生成删除批注后的模板副本（不修改原文件） |
| POST | `/api/templates/import` | 上传 Word 文档直接识别样式配置 |
| POST | `/api/templates/parse` | 解析上传的 `.doc`/`.docx` 模板候选（可选规范文档） |
| GET | `/api/templates/parse/candidates` | 列出可见的模板解析候选 |
| GET | `/api/templates/parse/candidates/{candidate_id}` | 获取单个模板解析候选详情 |
| POST | `/api/templates/parse/assess` | 评估模板解析候选 |
| POST | `/api/templates/parse/writing-profile` | 为模板候选准备写作画像（writing profile） |
| POST | `/api/templates/parse/confirm` | 确认模板解析候选 |
| POST | `/api/templates/parse/publish` | 基于已确认且具备试排证据的候选发布模板 |
| GET | `/api/templates/{tpl_id}/writing-specification` | 读取模板写作规范 |
| POST | `/api/templates/{tpl_id}/writing-profile/propose` | 生成模板写作画像建议 |
| POST | `/api/templates/{tpl_id}/publish-writing-profile` | 发布模板写作画像 |
| GET | `/api/projects` | 项目列表 |
| POST | `/api/projects` | 基于模板创建写作项目 |
| GET/PUT/DELETE | `/api/projects/{id}` | 项目读写 |
| PUT | `/api/projects/{id}/section/{key}` | 保存章节内容(标题+段落) |
| PUT | `/api/projects/{id}/meta` | 保存封面字段 |
| POST | `/api/projects/{id}/export` | 按模板同步导出 docx（历史兼容接口） |
| POST/GET | `/api/projects/{id}/export-jobs` | 创建或查询持久化 DOCX 导出任务 |
| GET | `/api/projects/{id}/export-jobs/{export_id}/download` | 下载已完成的项目导出制品 |
| POST | `/api/projects/{id}/import-docx` | 预览或将已有 DOCX 正文、表格和图片导入当前草稿 |
| GET | `/api/packs` | 检查规则包列表 |
| GET | `/api/policies` | 当前用户可见的学校规范/教师要求 |
| GET | `/api/policies/{id}` | 规范集合详情 |
| POST | `/api/policies` | 创建规范集合 |
| PUT | `/api/policies/{id}` | 更新未发布草稿 |
| POST | `/api/policies/{id}/publish` | 发布规范版本（发布后不可原地修改） |
| POST | `/api/policies/{id}/archive` | 停用规范版本 |
| POST | `/api/policies/{id}/versions` | 从已发布规范创建新版本草稿 |
| POST | `/api/policies/{id}/documents` | 上传规范参考文档 |
| POST | `/api/policies/import` | 上传规范文档，AI 解析并创建可编辑草稿 |
| GET | `/api/policies/{id}/audit` | 查看规范审计记录 |
| GET | `/api/audit` | 按资源、动作、操作者和组织范围查询统一审计投影 |
| GET | `/api/audit/export` | 按同一权限与筛选条件导出脱敏审计 CSV |
| GET/POST | `/api/organizations` | 组织层级列表与创建（`POST` 仅活跃系统管理员，见 PR #53） |
| GET/PUT/DELETE | `/api/organizations/{unit_id}` | 组织节点读取、更新与删除 |
| GET | `/api/projects/{id}/check` | 按模板快照和项目规范生成统一检查报告 |
| GET | `/api/projects/{id}/check-runs` | 查看项目检查运行记录 |
| GET | `/api/projects/{id}/compliance-report` | 生成送审/归档合规报告 |
| POST | `/api/projects/{id}/requirements/{item}/waiver` | 对单条要求申请豁免 |
| POST | `/api/projects/{id}/requirements/waivers/{waiver_id}/revoke` | 撤销已批准豁免并触发候选版本复核 |
| POST | `/api/projects/{id}/requirements/{item}/dispute` | 对单条要求提交申诉 |
| GET | `/api/projects/{id}/requirements/upgrade-preview` | 预览规范快照升级差异 |
| POST | `/api/projects/{id}/requirements/upgrade` | 显式升级项目规范快照 |
| POST | `/api/check` | 上传 docx 检查 |
| POST | `/api/fix` | 上传 docx 自动修复并下载 |
| GET/POST | `/api/cohorts` | 批次列表与创建 |
| POST | `/api/cohorts/{id}/members/import` | 成员批量导入预检与部分成功提交 |
| POST | `/api/cohorts/{id}/stages` | 创建阶段草稿 |
| POST | `/api/stages/{id}/preview` | 阶段发布预览 |
| POST | `/api/stages/{id}/publish` | 发布阶段并冻结成员快照 |
| POST | `/api/stages/{id}/versions` | 创建阶段配置升级版本与影响预览 |
| POST | `/api/stages/{id}/versions/{config_id}/publish` | 发布升级版本并显式迁移任务 |
| GET/POST | `/api/submission-candidates`、`/api/submissions` | 提交预检、幂等正式提交与版本快照 |
| POST | `/api/submissions/{id}/reviews` | 教师审核、退回或通过 |
| GET/POST | `/api/archives` | 异步归档任务与归档包查询 |
| GET | `/api/jobs` | 查询归档和项目导出等持久后台任务 |
| GET/POST | `/api/outbox`、`/api/outbox/claim` | 查看范围内待发送事件、原子领取租约 |
| POST | `/api/outbox/{id}/ack`、`/fail`、`/retry` | 消费确认、失败回退/封顶和人工重试 |
| GET/PUT/POST | `/api/operations/retention`、`/api/operations/backup` | 保留期限配置与管理员一致性备份下载 |
| GET | `/api/saas/v1/context` | 返回服务端解析的租户、成员、能力和授权版本上下文 |
| GET/POST | `/api/saas/v1/tenants` | 平台管理员创建租户；成员可读取被授权租户列表 |
| GET/POST | `/api/saas/v1/tenants/{tenant_id}/memberships` | 成员范围读取与平台管理员成员绑定 |
| POST | `/api/saas/v1/tenants/{tenant_id}/first-owner` | 平台管理员在已批准 draft 租户绑定首位所有者 |
| POST | `/api/saas/v1/tenants/{tenant_id}/activate` | 平台管理员租户启用检查入口（当前受限切片仍拒绝启用） |
| GET/POST | `/api/saas/v1/projects` | 租户/成员限定空白手写项目列表与创建 |
| GET/PATCH | `/api/saas/v1/projects/{project_id}` | 租户/成员限定空白手写项目读取与 CAS 更新 |
| POST | `/api/saas/v1/projects/{project_id}/exports`、`/jobs` | 未隔离导出/任务入口（当前受限切片显式拒绝） |
| GET | `/api/saas/v1/ai/requests` | 限定租户/成员的 AI 请求元数据列表（不返回正文） |
| GET | `/api/saas/v1/ai/requests/{request_id}/recovery-plan` | 查询单条 AI 请求元数据恢复计划 |
| POST | `/api/saas/v1/ai/requests/{request_id}/reconciliation` | 将 `unknown` 状态标记为 `reconciliation_required`（CAS，不重发/退款） |
| POST | `/api/projects/{id}/export-preview` | 正式下载前只读预览版本、规范门禁、缺失项、章节/表格/图片/公式摘要 |
| POST | `/api/auth/mp/login` | 微信 code 换取已绑定会话或一次性绑定票据 |
| POST | `/api/auth/email/code` | 发送邮箱验证码；密码恢复使用 `purpose=password_reset` |
| POST | `/api/auth/reset-password` | 使用 `email`、`email_code`、`new_password` 恢复密码并撤销旧会话 |
| POST | `/api/auth/mp/bind` | 用校内账号密码绑定当前微信身份 |
| POST | `/api/auth/mp/unbind` | 小程序会话下经口令确认解绑微信 |

## 命令行

核心引擎也保留了 Click CLI:

```bash
paperguard check paper.docx --pack GB-T-7713-1-2006
paperguard fix paper.docx -o fixed.docx --pack GB-T-7713-1-2006
paperguard backup /backup/paperguard-backup.zip
paperguard restore /backup/paperguard-backup.zip --yes  # 停止服务后执行
paperguard migrate  # 幂等创建/升级 SQLite 并输出迁移账本

# 也可单次执行 worker（排障/演练）
PAPERGUARD_WORKER_ONCE=1 python -m app.worker
```

## 测试

```bash
cd backend
pip install -r requirements-dev.txt   # 含 pytest/Pillow；生产镜像只装 requirements.txt
pytest -q        # 以当轮 CI / 本地实际运行结果为准（不写死具体数字）；覆盖引擎 / docx 读写 / 模板与项目 API / 规范生命周期 / 工作流与安全回归 / 小程序认证契约
```

## 模板与规则

- **模板**(`/api/templates`):章节树 + 每类元素样式 + 封面字段,在线配置
- **检查规则包**(`backend/app/core/rules/packs/*.yaml`):GB/T 7713、GB/T 7714、SIM-UNIV 通用规则,每条含 `scope`(JMESPath)、`when`(JSONLogic)、`message` 和可选 `fix`; 规范项可按规则 ID 冻结受控覆盖 `when/scope/severity/message/fix`
- **写作规范**:学校/学院/专业/课程/批次/教师要求独立建模,支持 Markdown frontmatter、自动/人工/文档要求、组织绑定、版本生效时间、项目快照、统一报告、豁免和申诉留痕

### 2026-10-04 SaaS 安全基础续作（受限本地切片）

PR #34 已有只读历史归属准入、显式平台批准下的draft/首位owner与安全成员创建，以及tenant/member限定的空白手写项目create/list/get/CAS update。导出、文件、异步及完整启用尚未隔离的入口拒绝，不代表共享SaaS上线。

- [实施状态与证据边界](docs/tenancy/implementation-status-20261004.md)
- [待裁决的客户映射/平台身份/指导关系/DB选择](docs/tenancy/conditional-tenancy-decision-packet.md)
- [本轮交付记录](docs/releases/2026-10-04-pr34-ownership-pilot.md)

本地真实历史归属预检仍BLOCKED；无生产迁移、部署、合并或真实UAT授权。

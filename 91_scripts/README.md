# Gigahistoria v3.1 脚本

> [!WARNING]
> 当前架构以本地 Markdown 和 `.gigahistoria` 为唯一业务权威源。飞书只使用
> `ReviewQueue`、`ReviewBatch`、`ModelRun` 三张审核工作台表。不存在业务 Data Base
> push/pull 命令，也不要直接运行内部模块。

## 日常正式入口

正式生产流程只需要两个界面：

1. Gigahistoria 可视化操作台：生成、Evidence、分批送审、拉取、回写、修订、发布和清理。
2. 飞书审核工作台：人工填写决定与意见。

操作员不需要在日常流程中执行 CLI。以下 CLI 仅保留给开发、自动化测试和故障恢复：

```powershell
cd D:\Gigahistoria\91_scripts
py -3 gigahistoria.py --help
```

程序与数据库已经解耦。开发环境默认使用仓库根目录；连接同事已有数据库时使用：

```powershell
$env:GIGAHISTORIA_HOME = "D:\ExistingDatabase"
py -3 gigahistoria_ui.py --port 8765

# 或只对本次启动指定
py -3 gigahistoria_ui.py --home "D:\ExistingDatabase" --port 8765
```

“系统维护”可预检并保存下次启动使用的数据库根目录、飞书模式和飞书表映射文件。该配置位于
`%LOCALAPPDATA%\Gigahistoria\instance.json`，与业务数据库分离；运行中不会热切换数据库。
解析优先级为显式 `--home/--feishu-config`、环境变量、本机实例配置、开发目录默认值。
离线试用模式会阻止所有飞书调用；`lark_cli` 模式要求本机独立授权，并在执行真实任务前通过
ReviewQueue、ReviewBatch、ModelRun 字段合同预检。平台不接收或保存飞书 App Secret 和用户令牌。
管理员可在“系统维护 → 飞书审核工作台向导”粘贴 Base 或 Wiki 链接。向导只读解析 Base、
自动识别三张审核表并逐字段检查；全部通过后将映射保存到当前数据库的
`.gigahistoria/config/feishu_tables.json`，并登记为下次启动配置，无需手工编写 JSON。

允许平台写入之前，先运行完全只读的兼容检查：

```powershell
py -3 gigahistoria.py doctor --home "D:\ExistingDatabase" --json
py -3 gigahistoria_doctor.py --home "D:\ExistingDatabase"
```

`doctor` 检查目录、字段合同、主键、Schema、SQLite、工作流锁和权限，不创建目录、
不初始化控制库，也不修复任何对象。返回码 `0` 表示可连接，`2` 表示存在写入阻断。
已有 `control.db` 在首次由新版程序打开前会自动生成 SQLite 完整备份，再按
`schema_migrations` 顺序升级；迁移失败恢复原库，高于程序支持版本时拒绝写入。

“系统维护”还提供三项通用试用能力：完整备份、恢复为新数据库副本、脱敏诊断包。
备份对控制库使用 SQLite 快照，对其他文件使用 SHA-256 清单；恢复永不覆盖当前实例，
只写入尚不存在的新目录并通过 Doctor 后完成。诊断包不包含史料正文、会话令牌、飞书 token
或模型密钥。远程访问日志达到 10 MB 后轮转，最多保留 5 代。

Windows 便携包构建：

```powershell
python -m pip install -r requirements-windows.lock.txt
pwsh ./packaging/build-windows.ps1 -Version 3.0.0-p1
```

产物位于 `packaging/release/Gigahistoria-Platform-<version>-win-x64.zip`，包含操作台、
Doctor、前端静态资源、CMD/PowerShell 启动器、锁定依赖、许可摘要和 UTF-8 文件哈希，
不包含任何业务数据库或密钥。构建会自动启动冻结后的 EXE，并验证中文路径、只读检查、
端口冲突和核心 API；任一检查失败不会生成发布 ZIP。
包内 `RELEASE.json` 声明程序、业务 Schema、控制库兼容区间、审核适配器和签名状态；
当前预览版为 `unsigned`，真实性依靠 ZIP 外层 SHA-256 与包内 `SHA256SUMS.txt` 核对。

可视化控制台入口：

```powershell
cd D:\Gigahistoria\91_scripts
py -3 -m pip install -r requirements-ui.txt
cd ui
npm install
npm run build
cd ..
py -3 gigahistoria_ui.py
```

操作台内置以下生产约束：基础拆分必须明确目标篇章和史籍；语义生成、EvidenceScope、
审核计划与发布必须锁定史籍和篇章；B2-B11 按阶段门顺序开放；所有写操作先预演；
每个后台作业执行前后自动保存运行快照；送审前可一键核对飞书三张审核表的字段合同。

### 当前指引与完整流程

操作台顶部“当前指引”是日常操作的权威下一步入口。它根据本地对象、StageGate、
ReviewPlan、需修订队列、EvidenceScope 和后台作业实时计算，不依靠操作员记忆流程：

- 导入批次完成后，引导生成基础可追溯层；基础层完成后依次进入 B1、B2。
- 审核计划按 `planned → dispatched/reviewing → review_completed → applied → archived`
  给出“推送、拉取、回写、归档”中的唯一下一动作。
- `review_completed` 只表示决定已经拉取，不能归档；必须先回写到本地权威数据。
- B3、B4、B5、B7、B8、B9、B11 和 P1 会在需要时先引导生成或处理本地对象，
  对象存在后再引导创建审核计划。
- 需修订对象和正在运行的作业优先于后续阶段；最近一次相关作业失败时持续提供日志入口。
- “流程总览”展示导入、基础层、B1-B11 和 P1 共 14 个节点；推荐按钮只负责导航和预选，
  不会绕过预演、人工决定或确认执行。

远程操作推荐使用 Tailscale。安装并登录 Tailscale 后，在本机启动：

```powershell
cd D:\Gigahistoria\91_scripts
py -3 gigahistoria_ui.py --remote --no-browser --session-hours 8
```

启动器会自动读取本机 Tailscale IPv4 地址，监听所有本地接口，但 API 默认只接受
本机回环地址和 Tailscale 的 IPv4/IPv6 地址。远程访问记录写入
`.gigahistoria/remote_access_audit.jsonl`，记录来源地址、操作路径、结果和耗时，
不记录会话令牌或请求正文。会话到期后必须重新启动控制台。

如确需在受信任局域网内使用，必须同时声明展示地址和允许网段：

```powershell
py -3 gigahistoria_ui.py --remote `
  --remote-address 192.168.1.20 `
  --allowed-network 192.168.1.0/24 `
  --session-hours 4
```

不要通过路由器端口映射、DMZ 或公网安全组直接公开控制台端口。普通本机模式仍使用
`py -3 gigahistoria_ui.py`，默认只绑定 `127.0.0.1`。

普通模式仅监听 <code>127.0.0.1</code>；远程模式按上述安全边界监听，并使用启动时生成的临时会话令牌。
所有写操作必须先预演；执行时会再次核对参数、影响数量和本地输入指纹。
作业、日志和 UI 审计保存在 `.gigahistoria/control.db`，业务权威源仍是本地 Markdown。

“系统维护 → 本地访问账号”可由管理员创建具名访问链接。角色分为 `operator`（业务执行）、
`review_manager`（审核计划与回写）和 `viewer`（只读）；启动时生成的本机链接为 `admin`。
访问令牌只保存哈希，可随时停用。后台作业在入队时固化发起账号，作业记录、业务审计和
远程访问审计均记录账号及角色。系统配置、账号管理、不可逆清除和审核回滚仅限管理员。

模型库连接元数据保存在当前数据库，API Key 使用 Windows DPAPI 绑定当前 Windows 用户，
密文位于 `%LOCALAPPDATA%\Gigahistoria\credentials.json`。密钥不进入数据库备份、诊断包或
便携 ZIP，也不能在另一台电脑或另一个 Windows 用户下解密；每位试用者需自行重新填写。
审核业务通过 `review_platform.py` 的统一协议调用，当前内置适配器为 Feishu/lark-cli；
模型连接采用 OpenAI-compatible HTTPS 接口，可在 Element、Corpus 和 Relation 工作流分别绑定。

## 0. 史料录入与远程提交

管理员在操作台“史料录入”页填写贡献者名称并点击“创建入口”，系统只显示一次带随机
贡献者令牌的 `/submit` 链接。贡献者令牌只存哈希，不能访问管理员 API；管理员会话令牌
也不会交给贡献者。入口可随时停用。

贡献者可以上传 `.txt`、`.md`、`.pdf` 或 `.docx`，单文件最大 50 MB。默认每位贡献者
每日最多 20 个文件、累计 200 MB，隔离区总容量上限为 2 GB；贡献者页面实时显示用量。
这些上限可通过 `GIGAHISTORIA_DAILY_UPLOAD_COUNT`、`GIGAHISTORIA_DAILY_UPLOAD_BYTES`
和 `GIGAHISTORIA_TOTAL_UPLOAD_BYTES` 调整。上传时须填写史料名称、
作者、时代、版本、篇章范围、分类、许可类型、来源说明和权利确认。提交时脚本执行扩展名、
大小、文件结构、文本提取、SHA-256 重复和 Windows Defender 检查。贡献者只能查看和撤回
自己的待处理记录，不能直接写入正式语料目录。

管理员根据机器检查和解析结果直接执行“预演接收”或“预演驳回”，不再重复填写权利或适用性确认；外部贡献者仍须在上传时确认有权提交材料。
接收预演会再次核对提交状态、原文件哈希、提取正文哈希、机器检查结果和内容质量警告。
确认执行后只写入按 submission_id 隔离的候选暂存区，不修改正式 `raw`、Source 或全局书目：

```text
.gigahistoria/candidates/<submission_id>/normalized.txt
.gigahistoria/source_uploads/<submission_id>.json
```

接收不会创建 Source 或 IngestionBatch；管理员随后必须进入“史籍拆解”，选择该候选并确认
正式导入批次。同一作品的新候选不会覆盖旧候选；旧候选标记为 `superseded`，撤回新候选时可恢复。
正式导入时才更新 `raw` 和书目配置，并冻结原文件、标准化正文和资产清单。任一路径写入失败都会
恢复接收前快照。当前机器若 Windows Defender 产品被禁用，检查结果
会明确显示 `unavailable / product_disabled`；文本提取和其余检查仍必须通过，管理员可在看到
警告后决定是否接收。正式使用前建议启用 Defender 或接入另一套扫描引擎。

## 0.1 公网控制面与本机执行代理

公网控制面位于 `D:\Gigahistoria\92_control_plane`，只保存用户、权限、任务、批准、结果与
审计，不连接本地资料库。本机代理是唯一执行方，只通过 HTTPS 主动连接公网端：

```powershell
cd D:\Gigahistoria\91_scripts
$env:GIGAHISTORIA_CONTROL_PLANE_URL = "https://control.example.org"
$env:GIGAHISTORIA_AGENT_ID = "agent-local-01"
$env:GIGAHISTORIA_AGENT_SECRET = "与控制面一致的随机密钥"

py -3 gigahistoria_agent.py pending
py -3 gigahistoria_agent.py approve JOB_xxx
py -3 gigahistoria_agent.py once
py -3 gigahistoria_agent.py run --interval 10
```

只读任务可自动领取；所有本地写任务必须先在公网端批准，再在本机执行 `approve`。
代理只接受固定操作和字段白名单，不接受任意 SQL、Shell、URL 或文件路径。执行回执先落到
`.gigahistoria/remote_agent_inbox.json`，结果上传失败时只重传结果，不会重复执行任务。
完整部署、安全边界和故障处理见 `92_control_plane/README.md`。

## 1. 四个人工字段

只有以下四个字段必须由人决定，脚本不得臆造：

- `ReviewQueue.human_decision`
- `ReviewQueue.review_comments`
- `ConfidenceAssessment.adjustment_reason`
- `PackageManifest.client_delivery_status`

后两项通过审核意见回写：B9 的意见写入 `adjustment_reason`；交付包意见以
`pending:`、`in_progress:` 或 `completed:` 开头，脚本据此写入
`client_delivery_status`。

## 2. 初始化和校验

```powershell
py -3 gigahistoria.py layout init
py -3 gigahistoria.py layout bootstrap-sources --batch-name "第一批" `
  --description "首次导入" --sources 史记 --include-in-base 史记 --dry-run
py -3 gigahistoria.py layout bootstrap-sources --batch-name "第一批" `
  --description "首次导入" --sources 史记 --include-in-base 史记
py -3 gigahistoria.py validate local
py -3 gigahistoria.py validate schema
```

`validate local` 完全离线。`validate schema` 只读核对两个 Base 的 17 张表、260 个
字段，包括字段名、字段类型和全部单选选项；它不会向业务 Data Base 写入记录。

## 3. 史籍拆解

“史籍拆解”采用“上传解析 -> 人工确认元数据 -> 登记为候选 -> 创建不可变导入批次”的顺序。
候选列表只读取 `.gigahistoria/source_uploads` 中已确认、已接收的登记记录，不扫描 `raw`
目录，因此首次打开页面时不会提前出现或默认勾选任何史籍名称。本机管理员可直接上传
`.txt`、`.md`、`.pdf` 或 `.docx`；系统先在隔离区执行查毒、文本提取和书名识别，再显示
识别依据与置信度。正文标题和文档元数据优先，文件名只作为低置信度回退。管理员修正书目
字段、完成权利确认并通过接收预演后，该材料才进入可勾选候选。

批量上传按文件顺序独立执行并显示“等待、解析中、完成、失败、跳过”状态。单个文件的格式、
重复或解析错误不会阻止后续文件；后台连接中断时停止尚未发出的请求，并明确标记哪些文件尚未
上传。重新选择同一批文件即可重试，已存在的相同内容会显示为跳过。`Failed to fetch` 不再作为
最终错误直接展示，连接失败会提示重启后台并使用新的会话链接。独立启动时的运行输出和异常日志
位于 `.gigahistoria/logs/ui-console.out.log` 与 `.gigahistoria/logs/ui-console.err.log`。
上传完成后默认打开本批第一条解析结果。每条“预演确认并加入导入候选”执行成功后，界面自动
打开下一条待确认材料；操作人员也可用上一条、下一条按钮切换，并查看当前序号与剩余数量。
每次批量上传生成独立 `upload_session_id`，页面可按书名、文件名、提交 ID 或会话 ID 检索，并显示
会话数、处理中容量和隔离区记录容量。上传结果可导出为 JSON。机器识别值保存在
`inferred_metadata`，人工确认值单独保存；人工改名后识别方式明确变为 `manual_override`，不会继续
沿用机器置信度。已接收但尚未进入正式 IngestionBatch 的记录可点击“预演移除候选”。执行后保留
审核状态记录并删除独立候选目录；若它替代了另一个未导入版本，则恢复上一候选。
“移除候选”不是删除上传原件。确需清除文件时，先完成移除候选或驳回，再到“史料录入”选择
该记录并点击“预演彻底删除上传文件”。确认后系统删除隔离区上传原件及该提交的内容快照，并把
数据库记录改为不含文件名、哈希、元数据和解析结果的 `purged` 审计墓碑。此操作不可恢复；已接收、
待确认或已经正式导入的材料均不能直接执行。

每条候选同时具有 `SW_*` 作品 ID、`SV_*` 版本 ID 和 `SA_*` 文件资产 ID。批次按候选 ID 与哈希
选取，不再只按书名选取；同一作品在一个批次中只能选择一个版本。相同原文件哈希或同作品相同正文哈希会阻止重复登记；同名但内容变化
显示“内容已变化”；未知史籍显示“缺少史籍配置”，点击“配置书目”填写作者、时代、
分类、体例、责任类型和版本后才能导入。脚本为新增史籍生成稳定的本地主键和目录键，配置
保存在 `.gigahistoria/config/source_profiles.json`，后续流程统一使用该键。页面不会默认选择导入范围、
`include_in_base` 或参与拆解范围。每个批次分别写入唯一的 `00_inbox` Markdown 和
`.gigahistoria/generation_runs/bootstrap` JSON 清单；已有 Source 只复用，不改写其
最初 `batch_id`。正式导入的永久资产结构为：

```text
.gigahistoria/import_assets/<source_version_id>/original.<ext>
.gigahistoria/import_assets/<source_version_id>/normalized.txt
.gigahistoria/import_assets/<source_version_id>/manifest.json
```

资产清单记录 submission、作品、版本、文件哈希、解析器、质量警告和人工审定元数据；后续
拆解读取批次冻结版本，不读取可能已被下一版替换的 `raw/<史籍>.txt`。

未产生 SourceFile、Chapter 或其他下游对象的已完成批次可以“预演作废”；已有下游对象时门禁
阻止作废。作废只把批次标记为 `cancelled`，不删除永久资产或审计记录。操作员名称默认是
`local_admin`，可通过 `GIGAHISTORIA_OPERATOR_NAME` 配置。提交主流程严格按
`pending_acceptance -> accepted -> imported` 流转；另有 `rejected`、`withdrawn`、
`removed`、`superseded`、`purged` 分支。每次变化写入 `submission_events`。

基础追溯层只生成 SourceFile、Chapter 和 Segment，不提前生成 CorpusSegment：

```powershell
py -3 gigahistoria.py generate traceability `
  --batch-id ib_xxxxxxxxxxxx --source 史记 --chapter 项羽本纪 --dry-run

py -3 gigahistoria.py generate traceability `
  --batch-id ib_xxxxxxxxxxxx --source 史记 --chapter 项羽本纪
```

Element 草案在 B2 完成后从已批准的 Segment 生成。此时只写
`segment_id` 和 Segment 内偏移，`corpus_segment_id`、`entity_id` 保持空值：

可视化操作台提供独立的 `模型库` 与 `元素抽取` 菜单。先在模型库统一登记
OpenAI-compatible 连接，再在 Element 中分别选择模型 1 和模型 2。模型 1
Chat Completions API 理解 Segment 并高召回抽取候选，模型 2 使用另一配置独立
复核、拒绝、修订并补充遗漏；脚本最终使用原文精确引文计算偏移，不接受模型虚构
的定位。API 密钥优先使用当前 Windows 用户的 DPAPI 加密存储，也可从配置的环境变量读取；
`.gigahistoria/config/model_library.json` 只保存模型库条目、工作流绑定和环境变量名，
不会写入密钥。Windows 加密密钥位于 `%LOCALAPPDATA%\Gigahistoria\credentials.json`，不随数据库复制。修改连接后应在模型库
测试，再分别保存 Element、CorpusSegment、Relation 的模型角色绑定，才能执行对应阶段。
模型响应缓存位于 `.gigahistoria/cache/element_ai`，运行记录位于本地 ModelRun 与
Element 抽取运行日志中，均不包含 API 密钥。

```powershell
py -3 gigahistoria.py generate element `
  --source 史记 --chapter 项羽本纪 --dry-run

py -3 gigahistoria.py generate element `
  --source 史记 --chapter 项羽本纪
```

B3 审核完成后执行双模型语义切分：模型 1 根据句意和已批准 Element 提出
CorpusSegment，模型 2 独立复核并可修订。脚本随后执行硬校验，要求全部句段逐字
拼回完整 Segment、无遗漏、无重复，且每个 Element 完整落入唯一 CorpusSegment；
任一条件不满足都会回滚，不能用机械标点规则静默替代模型结果：
该步骤使用“史籍拆解”页为 CorpusSegment 单独绑定的两套模型库连接，并使用独立提示词、缓存和
ModelRun。操作台以 Segment、已审 Element 的输入哈希和实际输出数量共同确认切分完成；存在
旧流程 CorpusSegment 或中断后的半成品时显示“旧切分待处理”，不会直接覆盖。

```powershell
py -3 gigahistoria.py generate corpus-split `
  --source 史记 --chapter 项羽本纪 --dry-run

py -3 gigahistoria.py generate corpus-split `
  --source 史记 --chapter 项羽本纪
```

B4 CorpusSegment 审核完成后再重新绑定。脚本按 Segment 内偏移唯一匹配
已批准的 CorpusSegment；无法唯一匹配的 Element 保持未绑定，不能进入 B5：

```powershell
py -3 gigahistoria.py generate element-bind `
  --source 史记 --chapter 项羽本纪 --dry-run

py -3 gigahistoria.py generate element-bind `
  --source 史记 --chapter 项羽本纪
```

绑定步骤生成后续待审的 Entity、Term 和 ExternalCharacter 候选，但不生成 Relation。
B6 Entity 审核完成后，进入独立的 `关系关联` 菜单。模型 1 从已审 CorpusSegment、
B5 Element 和 B6 Entity 提出关系命题，模型 2 独立复核；脚本最后强制检查实体端点、
实体类型适配、类型枚举、来源 Element、原文断言谓词、分字段时间锚点、重复项和自关系。
脚本只能做有限的方向一致性检查，复杂语义方向仍由 B7 人工审核决定。Relation 只能引用
同篇章可追溯的已批准实体，`source_element_id` 不得为空；机器生成的置信度最高为 B，
不能直接产生 A。B6 `completed` 门禁由后端强制执行，CLI、界面和远程代理均不能绕过。
旧流程 Relation 会显示为“旧结果待处理”，新流程不会覆盖或混写：

```powershell
py -3 gigahistoria.py generate relation `
  --source 史记 --chapter 项羽本纪 --dry-run

py -3 gigahistoria.py generate relation `
  --source 史记 --chapter 项羽本纪
```

预演中的数量表示“待推理 CorpusSegment 上下文”，不是最终 Relation 条数。输入哈希覆盖
CorpusSegment、Element 绑定与 Entity 类型/别名，输出哈希覆盖 Relation 正文；任一步写入
失败都会撤销本轮新增 Relation，并保存失败运行记录。仅当当前范围全部是未送审 `draft_ai`
时，才允许显式重置：

```powershell
py -3 gigahistoria.py relation reset --source 史记 --chapter 项羽本纪 --dry-run
py -3 gigahistoria.py relation reset --source 史记 --chapter 项羽本纪
```

只要存在 `pending_review`、已审或已发布 Relation，重置就会整体拒绝。

Relation 在独立页面选择两套模型库连接，并使用独立提示词、缓存
`.gigahistoria/cache/relation_ai`、运行记录 `.gigahistoria/relation_runs` 和 ModelRun。

默认增量写入，不清空目录。已处于 `pending_review/approved/rejected/needs_revision/
revised/published` 的对象禁止被脚本静默覆盖。`traceability --reset` 只清理指定范围；
若范围包含已审对象必须额外使用 `--force`，操作前应先备份。

## 4. Evidence 和 Assessment

EvidenceScope 定义文件示例：

```json
{
  "name": "项羽本纪首轮证据范围",
  "target": {"source": "史记", "chapter": "项羽本纪"},
  "sources": [
    {"source": "史记集解", "chapters": ["项羽本纪"], "required": true},
    {"source": "史记索隐", "chapters": ["项羽本纪"], "required": true},
    {"source": "史记正义", "chapters": ["项羽本纪"], "required": true},
    {
      "source": "汉书",
      "chapters": ["*"],
      "required": false,
      "exclusion_reason": "尚未完成与目标篇章相关的篇章定位，后续增量补充"
    },
    {
      "source": "资治通鉴",
      "chapters": ["*"],
      "required": false,
      "exclusion_reason": "尚未完成与目标篇章相关的篇章定位，后续增量补充"
    }
  ]
}
```

```powershell
py -3 gigahistoria.py evidence scope-create --file .\evidence_scope.json
py -3 gigahistoria.py evidence corpus-prepare --scope ES_xxx --dry-run
py -3 gigahistoria.py evidence corpus-prepare --scope ES_xxx --confirm
py -3 gigahistoria.py evidence index --scope ES_xxx
py -3 gigahistoria.py evidence candidates --snapshot ECS_xxx
py -3 gigahistoria.py assessment generate --snapshot ECS_xxx
```

`corpus-prepare` 必须位于 Evidence 索引和匹配之前。它对 EvidenceScope 覆盖的目标篇章与
相关史籍篇章逐个检查 Segment，并按句末标点、软边界和 120 字硬上限重建句级
CorpusSegment。若范围中存在已审核 CorpusSegment，或旧 EvidenceSnapshot 会因改写而失效，
命令会阻断执行；应先清理或回退相应试运行派生成果，不得强制覆盖来源定位。

`evidence index` 只允许在句级准备检查通过后创建带
`corpus_split_policy_version=2` 的新快照；`evidence candidates` 拒绝旧策略快照。
正式 B8 候选只接受完整覆盖快照。B9 只读取同一快照下已经 `approved` 的 Evidence；
`evidence index --incremental` 产生新快照且不修改旧快照。新快照完成 B8 审核后，
再显式运行 `assessment generate` 生成对应 Assessment。

旧版 Evidence 快照只在 B9 派生字段导致兼容问题时使用以下迁移；迁移不会替代句级重拆：

```powershell
py -3 gigahistoria.py evidence migrate-hash-policy --snapshot ECS_xxx --dry-run
py -3 gigahistoria.py evidence migrate-hash-policy --snapshot ECS_xxx --confirm
```

## 5. ReviewPlan 和送审

```powershell
py -3 gigahistoria.py review plan `
  --stage B4_corpus_segment `
  --source 史记 --chapter 项羽本纪 `
  --batch-size 500

py -3 gigahistoria.py review show --plan RP_xxx
py -3 gigahistoria.py review priority `
  --plan RP_xxx --batches 1,3,5-7 --priority high

py -3 gigahistoria.py review dispatch `
  --plan RP_xxx --batches 1,3,5-7 `
  --reviewer-id ou_xxx --dry-run

py -3 gigahistoria.py review dispatch `
  --plan RP_xxx --batches 1,3,5-7 `
  --reviewer-id ou_xxx
```

ReviewBatch 最多 500 条，是审核管理单位；脚本内部按飞书 API 上限拆成
`200 + 200 + 100`，这是技术传输单位。失败只重试未成功分片，计划和批次编号不变，
传输尝试保存在 `.gigahistoria/transfer_logs`。

`ReviewBatch.needs_revision_count` 与批准数、拒绝数分别统计。P1 交付阶段使用
`pipeline_stage=P1_package_delivery`、`object_type=package_manifest`，这两个值必须
同时存在于 ReviewQueue 和 ReviewBatch 的在线单选合同中。

`ReviewBatch.review_plan_id` 显式关联本地计划；B8/B9/P1 额外写入
`evidence_snapshot_id`。一个批次中检测到多个 ECS 快照时，dispatch 会拒绝送审。

审核工作台不启用 ReviewQueue 逐条通知工作流。逐条触发会按记录消耗飞书流程次数，
API 的 200 条传输分片也不会降低这一消耗。“每日待审核汇总”和“批次完成通知”
由飞书 Base 自动化配置负责，不属于本地 CLI 的发送能力。

任务分配和多人协作由飞书或其他审核平台负责。脚本在 dispatch 时只写入
`assignee` 和 `assignment_status`，不维护跨平台任务锁。审核平台应按负责人建立个人
视图并限制重复处理；更换平台时只需保持这两个字段及审核决定的入站映射。

## 6. 回写、修订和发布

```powershell
py -3 gigahistoria.py review refresh --plan RP_xxx --reviewer-id ou_xxx
py -3 gigahistoria.py review apply --plan RP_xxx --reviewer-id ou_xxx
py -3 gigahistoria.py review finalize --plan RP_xxx --reviewer-id ou_xxx

py -3 gigahistoria.py review revise `
  --queue RQ_xxx --note "根据审核意见修订" `
  --fields-json '{"normalized_text":"修订后的文本"}'
py -3 gigahistoria.py review resubmit --queue RQ_xxx
```

`review revise` 必须通过 `--fields-json` 修改已有业务字段，或通过 `--body-file`
提供完整修订正文；只填写修订说明会被拒绝。主键、对象类型、审核状态、版本号和同步字段
不能从修订入口修改。可视化操作台提供同等的字段 JSON 与正文编辑器。

`refresh` 拉取人工决定；`apply` 校验内容哈希后写回本地对象和完整审核历史；
`ReviewQueue.local_apply_status` 按
`pending → decision_pulled → applied/conflict/apply_failed` 记录入站回写状态，
`applied_at` 记录成功写入本地权威数据的时间。它与只表示出站传输状态的
`sync_status` 相互独立。
`finalize` 是“拉取并回写”的组合操作：先读取飞书决定，再对决定完整的所选批次应用；
尚未填完的批次继续保持 reviewing。B5 使用独立阶段状态，不会覆盖 Element 在 B3
已获得的批准状态。

ModelRun 的当前 `verification` 任务是批次级确定性规则预检，不调用大模型：
`object_id` 留空并由 `batch_id` 定位，`input_tokens/output_tokens/cost_cny` 为 0
属于正确结果。以后接入真正模型任务时再填写这些可选计量字段。

回写同时生成 `reviewer`、`reviewed_at`，并把 `assignment_status` 置为
`completed`。操作台必须从当前数据库的审核人白名单中选择审核人后才能推送；当前实例已验证并启用 xyber、moss、Desmend，CLI
必须传对应的飞书 open_id。回写优先取命令行审核人，其次取飞书记录中的 reviewer 或
assignee，因此这些字段不是额外人工填写字段。

完成指定范围全部阶段后：

```powershell
py -3 gigahistoria.py package generate --snapshot ECS_xxx --dry-run
py -3 gigahistoria.py package generate --snapshot ECS_xxx

py -3 gigahistoria.py review plan `
  --stage P1_package_delivery --source 史记 --chapter 项羽本纪

py -3 gigahistoria.py review publish `
  --source 史记 --chapter 项羽本纪 --dry-run
py -3 gigahistoria.py review publish `
  --source 史记 --chapter 项羽本纪 --confirm
```

## 7. 取消、回滚和清理

```powershell
py -3 gigahistoria.py review cancel --plan RP_xxx --dry-run
py -3 gigahistoria.py review cancel --plan RP_xxx --confirm
py -3 gigahistoria.py review archive --plan RP_xxx

py -3 gigahistoria.py review rollback --event-id REV_xxx --dry-run
py -3 gigahistoria.py review rollback --event-id REV_xxx --confirm

py -3 gigahistoria.py review compact `
  --keep-completed-batches 1 `
  --completed-retention-days 30 `
  --model-run-retention-days 90 `
  --dry-run

py -3 gigahistoria.py review compact `
  --keep-completed-batches 1 `
  --completed-retention-days 30 `
  --model-run-retention-days 90 `
  --confirm
```

compact 只有在审核决定已应用、历史与 latest 快照都存在、批次没有残留远端队列且
超过保留期时才删除。完整历史永久保存在 `.gigahistoria/review_history`；飞书只保留
待审核和近期记录。

## 8. B11 Entity 归并

Entity 保持现有 15 字段。B11 必须使用显式候选：

```powershell
py -3 gigahistoria.py review plan-b11 `
  --file .\b11_candidates.json `
  --depends-on RB_CH007_B10_xxx
```

批准归并前会快照 Entity、Element、Relation 和别名映射。发生错误时自动恢复；事后可用
`review rollback --event-id REV_xxx` 撤销。旧 Entity 不删除，而是在
`disambiguation_note` 中保留重定向记录。

## 9. CLI、可视化操作台与审计边界

以下生产操作同时提供 CLI 和可视化入口：原始来源登记、基础可追溯层、语义层、
EvidenceScope、句级语料准备、Evidence 索引/候选、Assessment、Package、审核计划与维护操作。
可视化操作仍执行同一内部函数，并使用同一工作流锁、预演令牌和影响数量校验。

以下命令仅保留为维护或试验 CLI，不在普通可视化页面暴露：

- `review trial-approve`：只用于明确标记的链路试验，不代表真实人工审定。
- `audit snapshot`：生成运行审计 JSON。
- `audit report --run RUN_xxx --output ..\docs\检查报告.html`：从审计快照生成试运行检查报告。

审计快照保存在 `.gigahistoria/run_audits`；每个对象最近一次审核保存在
`.gigahistoria/review_latest`，完整历史保存在 `.gigahistoria/review_history`。

## 10. StageGate、快照与发布白名单

ReviewPlan 可以提前建立，但 `review dispatch` 会强制检查上一阶段的本地 StageGate。整章所有批次 apply 完成后自动生成 completed Gate；确实没有处理对象时，必须登记带理由的 not_applicable Gate：

```powershell
py -3 gigahistoria.py review stage-show `
  --stage B10_term --chapter-id ch_src_han_001_0007

py -3 gigahistoria.py review stage-waive `
  --stage B11_cross_chapter_merge `
  --chapter-id ch_src_han_001_0007 `
  --reason "本轮无跨篇章归并候选"
```

B8、B9、P1 只接受完整且内容哈希有效的同一 Evidence 快照。`package generate` 还会在 `.gigahistoria/package_manifests` 固化交付文件白名单；`review publish` 只发布 P1 已批准、`client_delivery_status=completed`、P1 Gate 已完成且业务哈希未变化的清单对象。

单对象回写使用 `.gigahistoria/transactions` 事务快照；纯本地生成、Evidence、计划、修订、发布和回滚任务还会在获得全局锁后建立任务级文件事务，异常时恢复旧文件并删除本任务产生的新文件。涉及飞书写入或删除的 dispatch/apply/finalize/cancel/compact 不执行整任务文件回滚，以免远端已成功而本地传输日志被抹除；它们按分片日志和稳定 ID 续传。任务开始前再次核对预演输入指纹，发生变化即以 `PREVIEW_STALE` 终止。CLI 与可视化操作台共用 `.gigahistoria/locks/workflow.lock`，写操作不能并发。飞书读取命令允许有限重试；创建、更新和删除命令超时后不自动重发，应依据本地传输日志和远端 `queue_id` 对账后再续传。

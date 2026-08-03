# Gigahistoria v3.1 脚本

> [!WARNING]
> 当前架构以本地 Markdown 和 `.gigahistoria` 为唯一业务权威源。飞书只使用
> `ReviewQueue`、`ReviewBatch`、`ModelRun` 三张审核工作台表。不存在业务 Data Base
> push/pull 命令，也不要直接运行内部模块。

唯一公开入口：

```powershell
cd D:\Gigahistoria\91_scripts
py -3 gigahistoria.py --help
```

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

## 0. 远程原始语料提交

管理员在操作台“语料提交”页填写贡献者名称并点击“创建入口”，系统只显示一次带随机
贡献者令牌的 `/submit` 链接。贡献者令牌只存哈希，不能访问管理员 API；管理员会话令牌
也不会交给贡献者。入口可随时停用。

贡献者可以上传 `.txt`、`.md`、`.pdf` 或 `.docx`，单文件最大 50 MB，并须填写史料名称、
作者、时代、版本、篇章范围、分类、许可类型、来源说明和权利确认。提交时脚本执行扩展名、
大小、文件结构、文本提取、SHA-256 重复和 Windows Defender 检查。贡献者只能查看和撤回
自己的待处理记录，不能直接写入正式语料目录。

管理员必须先点击“预演接收”或“预演驳回”。接收预演会再次核对提交状态、文件哈希、
目标路径冲突和机器检查结果；确认执行后以事务方式一次生成：

```text
raw/<史料名称>.txt
01_source/<史料名称>.md
00_inbox/YYYYMM/submission_<submission_id>.md
```

任一路径写入失败都会恢复接收前快照。当前机器若 Windows Defender 产品被禁用，检查结果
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
py -3 gigahistoria.py layout bootstrap-sources --dry-run
py -3 gigahistoria.py layout bootstrap-sources
py -3 gigahistoria.py validate local
py -3 gigahistoria.py validate schema
```

`validate local` 完全离线。`validate schema` 只读核对两个 Base 的 17 张表、260 个
字段，包括字段名、字段类型和全部单选选项；它不会向业务 Data Base 写入记录。

## 3. 本地生成

基础追溯层：

```powershell
py -3 gigahistoria.py generate traceability `
  --source 史记 --chapter 项羽本纪 --dry-run

py -3 gigahistoria.py generate traceability `
  --source 史记 --chapter 项羽本纪
```

语义层：

```powershell
py -3 gigahistoria.py generate semantic `
  --source 史记 --chapter 项羽本纪 --dry-run

py -3 gigahistoria.py generate semantic `
  --source 史记 --chapter 项羽本纪
```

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
  --queue RQ_xxx --note "根据审核意见修订"
py -3 gigahistoria.py review resubmit --queue RQ_xxx
```

`refresh` 拉取人工决定；`apply` 校验内容哈希后写回本地对象和完整审核历史；
`ReviewQueue.local_apply_status` 按
`pending → decision_pulled → applied/conflict/apply_failed` 记录入站回写状态，
`applied_at` 记录成功写入本地权威数据的时间。它与只表示出站传输状态的
`sync_status` 相互独立。
`finalize` 要求选择的批次全部完成并应用。B5 使用独立阶段状态，不会覆盖 Element
在 B3 已获得的批准状态。

ModelRun 的当前 `verification` 任务是批次级确定性规则预检，不调用大模型：
`object_id` 留空并由 `batch_id` 定位，`input_tokens/output_tokens/cost_cny` 为 0
属于正确结果。以后接入真正模型任务时再填写这些可选计量字段。

回写同时生成 `reviewer`、`reviewed_at`，并把 `assignment_status` 置为
`completed`。审核人优先取命令行 `--reviewer-id`，其次取飞书记录中的 reviewer 或
assignee；因此这三个字段不是额外人工字段。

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

回写使用 `.gigahistoria/transactions/events` 事务日志，异常时恢复全部受影响文件。CLI 与可视化操作台共用 `.gigahistoria/locks/workflow.lock`，写操作不能并发。飞书读取命令允许有限重试；创建、更新和删除命令超时后不自动重发，应依据本地传输日志和远端 `queue_id` 对账后再续传。

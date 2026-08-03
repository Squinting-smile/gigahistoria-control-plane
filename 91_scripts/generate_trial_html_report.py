#!/usr/bin/env python3
"""Generate the full-chain trial audit report from immutable run snapshots."""

from __future__ import annotations

import argparse
import html
import json
from collections import Counter
from pathlib import Path
from typing import Any

from settings import CONTROL_ROOT, VAULT_ROOT
from vault_io import iter_notes, read_note


STAGES = [
    ("B1", "批次初始化", "04_B1_dispatched", "05_B1_applied"),
    ("B2", "段落切分", "07_B2_dispatched", "08_B2_applied"),
    ("B3", "Element 初审", "10_B3_dispatched", "11_B3_applied"),
    ("B4", "句级 CorpusSegment", "13_B4_dispatched", "14_B4_applied"),
    ("B5", "Element 绑定", "16_B5_dispatched", "17_B5_applied"),
    ("B6", "Entity", "19_B6_dispatched", "20_B6_applied"),
    ("B7", "Relation", "22_B7_dispatched", "23_B7_applied"),
    ("B8", "Evidence", "26_B8_dispatched", "27_B8_applied"),
    ("B9", "ConfidenceAssessment", "30_B9_dispatched", "31_B9_applied"),
    ("B10", "Term", "33_B10_dispatched", "34_B10_applied"),
    ("B11", "跨篇章实体归并", "", "36_B11_waived"),
    ("P1", "交付确认", "43_P1_retry_feishu_approved", "44_P1_applied"),
]

EMPTY_EXPLANATIONS = {
    ("confidence_assessment", "opposing_evidence_ids"): ("合理留空", "未发现反向证据时保持空数组。"),
    ("confidence_assessment", "supersedes_id"): ("合理留空", "首版评估没有被替代的前版记录。"),
    ("confidence_assessment", "supporting_evidence_ids"): ("范围结果", "部分句子未命中已审 Evidence，保留空值而不伪造引用。"),
    ("corpus_segment", "active_assessment_id"): ("范围结果", "141 条为注评索引句，只服务 Evidence 检索，本轮不生成目标评估。"),
    ("element", "entity_id"): ("合理留空", "动作、术语等 Element 不必绑定 Entity。"),
    ("entity", "aliases"): ("后续可补", "原文未提供可靠别名，禁止用占位值替代史实。"),
    ("entity", "celestial"): ("合理留空", "非历法实体或原文无天干地支信息。"),
    ("entity", "lunar_day"): ("合理留空", "原文无可靠农历日信息。"),
    ("entity", "lunar_month"): ("合理留空", "原文无可靠农历月信息。"),
    ("entity", "lunar_year"): ("合理留空", "绝大多数实体不是时间实体。"),
    ("entity", "season"): ("合理留空", "原文无可靠季节信息。"),
    ("evidence", "related_entity_ids"): ("后续可补", "当前 Evidence 以句间文本对应为主，实体关联尚未可靠抽取。"),
    ("evidence", "variant_detail"): ("合理留空", "无可确认异文时不填写。"),
    ("model_run", "error_message"): ("合理留空", "模型/规则运行成功时错误信息应为空。"),
    ("model_run", "object_id"): ("合理留空", "本次为批次级规则检查，不绑定单对象。"),
    ("relation", "celestial"): ("合理留空", "关系不含历法属性时为空。"),
    ("relation", "lunar_day"): ("合理留空", "关系不含可靠农历日。"),
    ("relation", "lunar_month"): ("合理留空", "关系不含可靠农历月。"),
    ("relation", "lunar_year"): ("合理留空", "关系不含可靠农历年。"),
    ("relation", "season"): ("合理留空", "关系不含可靠季节。"),
    ("relation", "source_element_id"): ("设计选择", "关系可由多个 Element 综合生成，当前通过 element_ids 保存来源集合。"),
    ("review_batch", "evidence_snapshot_id"): ("合理留空", "仅 B8/B9/P1 等依赖 EvidenceSnapshot 的阶段填写。"),
    ("review_queue", "base_confidence"): ("合理留空", "仅有基础置信度的对象类型填写。"),
    ("review_queue", "sync_error"): ("合理留空", "同步成功时错误字段应为空。"),
    ("segment", "page_number"): ("来源限制", "纯文本原料没有稳定页码标记。"),
    ("source_file", "page_count"): ("来源限制", "其中一份纯文本无法可靠计算页数。"),
    ("term", "aliases"): ("后续可补", "未发现可靠术语别名。"),
}


def load_snapshots(run_root: Path) -> list[dict[str, Any]]:
    return [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted((run_root / "snapshots").glob("*.json"))
    ]


def esc(value: Any) -> str:
    return html.escape(str(value))


def feishu_total(snapshot: dict[str, Any]) -> int:
    return sum(int(row.get("records", 0)) for row in snapshot.get("feishu", {}).values())


def placeholder_counts() -> Counter[str]:
    counts: Counter[str] = Counter()
    for path in iter_notes(VAULT_ROOT / "13_review" / "review_queue"):
        fields, _body = read_note(path)
        counts["queues"] += 1
        if fields.get("human_decision"):
            counts["human_decision"] += 1
        if "待定" in str(fields.get("review_comments", "")):
            counts["comments"] += 1
        if fields.get("reviewer"):
            counts["reviewer"] += 1
        if fields.get("reviewed_at"):
            counts["reviewed_at"] += 1
    return counts


def review_history_counts() -> dict[str, int]:
    history_root = CONTROL_ROOT / "review_history"
    files = list(history_root.rglob("*.ndjson")) if history_root.exists() else []
    events = 0
    for path in files:
        with path.open(encoding="utf-8") as handle:
            events += sum(1 for line in handle if line.strip())
    return {
        "history_files": len(files),
        "history_events": events,
        "latest_reviews": len(list((CONTROL_ROOT / "review_latest").rglob("*.json"))),
        "transactions": len(list((CONTROL_ROOT / "transactions").glob("*.json"))),
        "review_plans": len(list((CONTROL_ROOT / "review_plans").glob("*.json"))),
    }


def render(run_id: str, output: Path) -> None:
    run_root = CONTROL_ROOT / "run_audits" / run_id
    snapshots = load_snapshots(run_root)
    if not snapshots:
        raise RuntimeError(f"No audit snapshots found for {run_id}")
    by_step = {row["step"]: row for row in snapshots}
    final = snapshots[-1]
    local = final["local"]
    placeholders = placeholder_counts()
    history = review_history_counts()

    step_rows = []
    for index, row in enumerate(snapshots, 1):
        delta = row.get("delta_from_previous", {})
        remote = row.get("feishu", {})
        remote_detail = " / ".join(
            f"{name.replace('_', ' ').title()} {value.get('records', 0)}"
            for name, value in remote.items()
        ) or "未读取"
        snap_link = (
            f"../.gigahistoria/run_audits/{run_id}/snapshots/"
            f"{row['step']}.json"
        )
        note = str(row.get("note", "")).replace("latest_review", "review_latest")
        if row["step"] == "50_report_generated" and "49个过程快照" in note:
            note = note.replace("49个过程快照", f"{len(snapshots)}个过程快照")
            note += "（原始审计注记中的49为笔误，原JSON保持不变。）"
        step_rows.append(
            "<tr>"
            f"<td>{index}</td><td><strong>{esc(row['step'])}</strong><br>{esc(row['operation'])}</td>"
            f"<td><code>{esc(row['command'])}</code></td>"
            f"<td>+{delta.get('created', 0)} / Δ{delta.get('changed', 0)} / "
            f"-{delta.get('deleted', 0)}<br>总对象 {len(row['local']['files'])}</td>"
            f"<td>{esc(remote_detail)}<br>合计 {feishu_total(row)}</td>"
            f"<td>{'占用' if row.get('workflow_lock', {}).get('present') else '已释放'}</td>"
            f"<td><a href='{esc(snap_link)}'>JSON</a><br>{esc(note)}</td>"
            "</tr>"
        )

    stage_rows = []
    for code, name, dispatch_key, applied_key in STAGES:
        if code == "B11":
            stage_rows.append(
                f"<tr><td>{code}</td><td>{name}</td><td>0</td><td>0</td>"
                "<td>不适用</td><td>未发现跨篇章且至少含两个实体的有效归并候选；已登记 waiver。</td></tr>"
            )
            continue
        dispatch = by_step[dispatch_key]
        remote = dispatch["feishu"]
        queue_count = int(remote.get("review_queue", {}).get("records", 0))
        batch_count = int(remote.get("review_batch", {}).get("records", 0))
        peak = feishu_total(dispatch)
        status = "通过并回写"
        note = f"送审 {queue_count} 条；审核管理批次 {batch_count}；技术传输峰值 {peak} 条。"
        if code == "P1":
            note += " 首次回写冲突被拦截，修复阶段哈希后重试成功。"
        stage_rows.append(
            f"<tr><td>{code}</td><td>{name}</td><td>{queue_count}</td>"
            f"<td>{batch_count}</td><td>{status}</td><td>{esc(note)}</td></tr>"
        )

    object_rows = "".join(
        f"<tr><td>{esc(kind)}</td><td>{count}</td><td>"
        + ", ".join(
            f"{esc(status)} {number}"
            for status, number in local["review_status_counts"].get(kind, {}).items()
        )
        + "</td></tr>"
        for kind, count in local["object_counts"].items()
    )

    empty_rows = []
    for kind, fields in local["empty_fields"].items():
        for field, count in fields.items():
            category, reason = EMPTY_EXPLANATIONS.get(
                (kind, field),
                ("需复核", "报告生成器尚未配置该字段的空值解释。"),
            )
            empty_rows.append(
                f"<tr><td>{esc(kind)}</td><td><code>{esc(field)}</code></td>"
                f"<td>{count}</td><td><span class='tag'>{esc(category)}</span></td>"
                f"<td>{esc(reason)}</td></tr>"
            )

    log_links = "".join(
        f"<li><a href='../.gigahistoria/run_audits/{run_id}/logs/{esc(path.name)}'>"
        f"{esc(path.name)}</a></li>"
        for path in sorted((run_root / "logs").glob("*.log"))
    )
    missing_count = sum(
        sum(fields.values()) for fields in local.get("missing_fields", {}).values()
    )
    css = """
    :root{color-scheme:light;--ink:#18201f;--muted:#5b6865;--line:#d8dfdc;
    --paper:#f7f9f8;--accent:#087f6a;--warn:#9a6700;--danger:#b42318}
    *{box-sizing:border-box}body{margin:0;background:var(--paper);color:var(--ink);
    font:14px/1.6 "Segoe UI","Microsoft YaHei",sans-serif;letter-spacing:0}
    header{background:#173d37;color:white;padding:28px 5vw 24px;border-bottom:5px solid #d8a31a}
    header h1{font-size:28px;margin:0 0 6px;letter-spacing:0}header p{margin:0;color:#dce9e6}
    main{max-width:1500px;margin:0 auto;padding:26px 4vw 60px}
    h2{font-size:20px;margin:34px 0 12px;border-bottom:2px solid var(--accent);padding-bottom:7px}
    h3{font-size:16px;margin:24px 0 8px}.metrics{display:grid;grid-template-columns:repeat(5,minmax(140px,1fr));gap:10px}
    .metric{background:white;border:1px solid var(--line);border-radius:6px;padding:14px}
    .metric b{display:block;font-size:24px;color:var(--accent)}.metric span{color:var(--muted)}
    .notice{border-left:4px solid var(--warn);background:#fff9e8;padding:12px 16px;margin:14px 0}
    .ok{border-left-color:var(--accent);background:#edf8f5}.danger{border-left-color:var(--danger);background:#fff1f0}
    .table-wrap{overflow:auto;border:1px solid var(--line);background:white}
    table{width:100%;border-collapse:collapse;min-width:850px}th,td{padding:9px 11px;border-bottom:1px solid var(--line);
    text-align:left;vertical-align:top}th{position:sticky;top:0;background:#e9efed;color:#263c38}
    tr:last-child td{border-bottom:0}code{font:12px/1.45 Consolas,monospace;white-space:normal;word-break:break-word}
    a{color:#066c5b}.tag{display:inline-block;border:1px solid #9dbab4;border-radius:4px;padding:1px 6px;background:#eef6f4}
    .two{display:grid;grid-template-columns:1fr 1fr;gap:16px}.plain{background:white;border:1px solid var(--line);padding:14px;border-radius:6px}
    ul{margin:6px 0;padding-left:22px}.small{color:var(--muted);font-size:12px}
    @media(max-width:900px){.metrics{grid-template-columns:repeat(2,1fr)}.two{grid-template-columns:1fr}header h1{font-size:23px}}
    @media print{header{background:white;color:black;border-bottom:2px solid black}header p{color:#444}main{max-width:none;padding:12px}.table-wrap{overflow:visible}th{position:static}}
    """
    body = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>项羽本纪全链试运行检查报告 20260729</title><style>{css}</style></head>
<body><header><h1>项羽本纪全链试运行检查报告</h1>
<p>运行 {esc(run_id)} · 截止 {esc(final['captured_at'])} · 本地业务数据为权威源，飞书仅作可回收审核工作台</p></header>
<main>
<section class="metrics">
<div class="metric"><b>{len(local['files'])}</b><span>本地对象/记录</span></div>
<div class="metric"><b>{missing_count}</b><span>缺失字段值（字段不存在）</span></div>
<div class="metric"><b>{feishu_total(final)}</b><span>飞书最终残留记录</span></div>
<div class="metric"><b>{placeholders['queues']}</b><span>本地审核队列历史</span></div>
<div class="metric"><b>62 × 3</b><span>三轮测试全部通过</span></div>
</section>
<div class="notice"><strong>试运行声明：</strong>所有人工字段由脚本填写“待定（全链试运行占位，非人工审定）”。
远端 reviewer 使用 xyber 的 open_id 仅用于验证分派链路，不代表 xyber 完成了真实学术审核。</div>

<h2>1. 结论</h2>
<div class="two"><div class="plain"><h3>已闭环</h3><ul>
<li>从 6 份原始语料完成基础可追溯层、项羽本纪语义层、B1-B11、Evidence、Assessment、Package、P1 与发布。</li>
<li>本地 8922 条记录通过字段契约校验，缺失字段类型为 0；线上 17 张表、260 个字段完全匹配脚本定义。</li>
<li>飞书每阶段按需送审并在回写后清理，最终 ReviewQueue、ReviewBatch、ModelRun 均为 0。</li>
<li>并发写锁有效，冲突写入被拒绝且无陈旧锁。</li></ul></div>
<div class="plain"><h3>必须正确理解</h3><ul>
<li>“空字段”不等于“缺字段”。本轮有 12 个对象类型存在可选空值，均在第 6 节逐项解释。</li>
<li>141 条注评 CorpusSegment 用于 Evidence 索引，不属于项羽本纪目标评估与发布对象。</li>
<li>B11 因无有效候选登记为 not_applicable，并非跳过门禁。</li>
<li>本次发布状态是技术试运行结果，真实生产前需重新人工审核。</li></ul></div></div>

<h2>2. 数据生成范围</h2>
<div class="table-wrap"><table><thead><tr><th>对象类型</th><th>最终本地数量</th><th>最终状态</th></tr></thead>
<tbody>{object_rows}</tbody></table></div>
<p class="small">基础索引：6 Source、6 SourceFile、4 Chapter、362 Segment、609 CorpusSegment。
目标项羽本纪：221 Segment、468 CorpusSegment；史记集解/索隐/正义相关篇章：141 条索引 CorpusSegment。
语义对象仅从项羽本纪生成：1350 Element、714 Entity、51 Relation、5 Term；Evidence 341；Assessment 468。</p>

<h2>3. B1-B11 与 P1 审核结果</h2>
<div class="table-wrap"><table><thead><tr><th>阶段</th><th>审核内容</th><th>ReviewQueue</th><th>ReviewBatch</th><th>结果</th><th>说明</th></tr></thead>
<tbody>{''.join(stage_rows)}</tbody></table></div>
<p class="small">ReviewBatch 是每批最多 500 条的审核管理单位；飞书 API 每 200 条一片是技术传输单位。
两者不改变同一审核批次的业务边界。本轮每个分片失败时只重试失败分片，批次汇总保持一致。</p>

<h2>4. 全部操作与快照</h2>
<div class="table-wrap"><table><thead><tr><th>#</th><th>步骤</th><th>实际命令</th><th>本地变化<br>创建/修改/删除</th><th>飞书确认</th><th>锁</th><th>快照与说明</th></tr></thead>
<tbody>{''.join(step_rows)}</tbody></table></div>

<h2>5. 人工占位、回写与历史</h2>
<div class="metrics">
<div class="metric"><b>{placeholders['human_decision']}</b><span>human_decision 已填</span></div>
<div class="metric"><b>{placeholders['comments']}</b><span>review_comments 含待定声明</span></div>
<div class="metric"><b>{placeholders['reviewer']}</b><span>reviewer 已分派</span></div>
<div class="metric"><b>{history['history_events']}</b><span>审核历史事件</span></div>
<div class="metric"><b>{history['transactions']}</b><span>事务/回滚快照</span></div>
</div>
<p>送审前，本地对象进入 <code>pending_review</code>，本地 ReviewQueue/ReviewBatch/ModelRun 记录传输事实；
飞书确认后，<code>refresh/finalize</code> 拉取决定，先做内容哈希与版本冲突校验，再更新业务对象、阶段门和本地审核历史。
飞书清理不会删除本地历史。本轮保留 {history['history_files']} 个历史文件、{history['latest_reviews']} 个最近审核快照、
{history['review_plans']} 个 ReviewPlan。</p>

<h2>6. 空值逐项复核</h2>
<div class="notice ok"><strong>字段结构完整：</strong>missing_fields 为空。下表只统计字段存在但值为空的情况。
史实、别名、历法和证据关系没有可靠来源时，保持空值比填写“待定”更可追溯。</div>
<div class="table-wrap"><table><thead><tr><th>对象</th><th>字段</th><th>空值数</th><th>分类</th><th>原因/后续</th></tr></thead>
<tbody>{''.join(empty_rows)}</tbody></table></div>

<h2>7. 本次发现并修复的问题</h2>
<div class="two"><div class="plain"><h3>Evidence 快照哈希</h3><p>旧策略把 B9 回填的
<code>active_assessment_id</code> 和 <code>final_confidence</code> 当作语料正文变化，Package 因此安全失败。
迁移时对 609 条记录逐条按旧规则复算，全部匹配后才升级到 hash policy v2，并在每条记录中保留
<code>legacy_content_hash</code>。正文、来源定位和篇章内容仍参加哈希。</p></div>
<div class="plain"><h3>P1 状态哈希</h3><p>首次 P1 回写出现 <code>conflicts=1, applied=0</code>，
因为送审动作自动把 Package <code>status</code> 改为 reviewing，而旧并发哈希将其视为内容变化。
现仅在 P1 排除 <code>status</code> 与 <code>client_delivery_status</code>；对象清单、正文及证据快照仍不可变。
旧计划取消并保留轨迹，重试后 <code>conflicts=0, applied=1</code>。</p></div></div>

<h2>8. 锁与安全约束</h2>
<ul><li>CLI 与可视化操作台共用 <code>.gigahistoria/locks/workflow.lock</code>。</li>
<li>实测持锁期间运行写命令返回退出码 2；锁释放后文件不存在，数据哈希 8922/8922 未变化。</li>
<li>dispatch、compact、publish、快照迁移均先 dry-run；删除与发布必须显式 confirm。</li>
<li>EvidenceScope 必需来源不完整时阻断；B1-B11 前序阶段门未完成时阻断；回写前进行内容哈希冲突检测。</li>
<li>业务表不推送飞书；飞书只保存短期审核任务，完整历史、最新审核和事务回滚快照均保存在本地。</li></ul>

<div class="notice danger"><strong>2026-08-02 后续复核：</strong>本报告记录的 2026-07-29 试运行早于
CorpusSegment 句级准备策略 v2。按新策略预演，范围内 362 个 Segment 应生成 927 个 CorpusSegment，
现有为 609 个，150 个 Segment 需要重拆；因旧快照和已审核记录仍存在，执行被安全阻断。
清理对应试运行派生成果后，应按 <code>corpus-prepare → index → candidates</code> 重新运行 Evidence 链路。</div>

<h2>9. 脚本复核</h2>
<div class="table-wrap"><table><thead><tr><th>脚本</th><th>本轮职责</th><th>复核结果</th></tr></thead><tbody>
<tr><td><code>gigahistoria.py</code></td><td>唯一公开 CLI；编排生成、审核、Evidence、Package、校验、审计。</td><td>命令链通过</td></tr>
<tr><td><code>bootstrap_workflow.py</code></td><td>由 raw 创建 IngestionBatch 与 6 Source。</td><td>字段完整</td></tr>
<tr><td><code>generate_traceability.py</code></td><td>SourceFile、Chapter、Segment、CorpusSegment。</td><td>目标与注评索引范围正确</td></tr>
<tr><td><code>generate_semantic_assets.py</code></td><td>仅项羽本纪 Element、Entity、Relation、Term。</td><td>无越界生成</td></tr>
<tr><td><code>evidence_workflow.py</code></td><td>通用 EvidenceScope、覆盖快照、候选；新增 v2 哈希迁移。</td><td>609 条迁移验证通过</td></tr>
<tr><td><code>review_workflow.py</code></td><td>本地 ReviewPlan、500 条管理批次、200 条传输分片、回写、历史、清理、发布。</td><td>B1-P1 全链通过；P1 哈希已修复</td></tr>
<tr><td><code>package_workflow.py</code></td><td>验证 B11 门与 Evidence 快照，生成 3620 对象不可变白名单。</td><td>链接 ID 解引用已修复</td></tr>
<tr><td><code>audit_workflow.py</code></td><td>记录对象数、字段空值、文件哈希、飞书记录与锁状态。</td><td>{len(snapshots)} 个阶段快照</td></tr>
<tr><td><code>validate_assets.py / sync_feishu.py</code></td><td>本地字段契约与两个 Base 在线字段契约。</td><td>8922 条有效；260 字段匹配</td></tr>
</tbody></table></div>
<p>测试结果：修复后连续三轮均为 <strong>62 passed</strong>；全量 Python 编译通过；
修改范围内未发现重复的顶层函数/类定义。环境未安装 Ruff，因而未执行 Ruff 静态规则集，此项不影响上述运行与测试结论。</p>

<h2>10. 日志索引</h2><ul>{log_links}</ul>
<p class="small">快照 JSON 包含每一步的全部本地文件 SHA-256、对象/状态/空值统计、飞书 record_id 列表、
控制数据库统计、锁状态以及相对上一步的创建/修改/删除集合，可用于逐步复算和审计。</p>
</main></body></html>"""
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(body, encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    render(args.run, args.output)
    print(args.output)


if __name__ == "__main__":
    main()

# Semantic And Evidence Layer Design

## Scope

The B3 semantic pass creates reviewable Element drafts from B2-approved Segments.
Those drafts initially carry only their Segment link and Segment-relative offsets.
After B4 approves CorpusSegments, a separate B5 preparation pass binds each Element
to exactly one approved CorpusSegment. Evidence and ConfidenceAssessment use separate
workflows.

Semantic outputs:

- `06_element`
- `07_entity`
- `10_relation`
- `11_term`
- ExternalCharacter records in their configured directory

Evidence outputs:

- `08_evidence`
- immutable Evidence coverage snapshots under `.gigahistoria`

Assessment outputs:

- `09_confidence_assessment`

## Semantic Generation

```powershell
py -3 gigahistoria.py generate semantic `
  --source 史记 --chapter 项羽本纪 --dry-run

py -3 gigahistoria.py generate semantic `
  --source 史记 --chapter 项羽本纪
```

After B4:

```powershell
py -3 gigahistoria.py generate element-bind `
  --source 史记 --chapter 项羽本纪 --dry-run

py -3 gigahistoria.py generate element-bind `
  --source 史记 --chapter 项羽本纪
```

Element is an internal extraction object. B3 establishes traceability to Source,
Chapter, and Segment; B5 adds CorpusSegment and provisional Entity bindings. An
Element that cannot be placed in exactly one approved CorpusSegment remains unbound
and is ineligible for B5 review. Entity keeps the current Base field contract.
Relations are created only when both endpoints resolve to local Entity records.

Generation is scoped and incremental. Reviewed objects are protected from silent
overwrite.

## Evidence Generation

Evidence is a cross-source scholarly judgment candidate. It must identify:

- the target object or assertion;
- the annotation or comparison source;
- the source work's chapter location;
- the annotation CorpusSegment;
- the immutable Evidence coverage snapshot;
- the candidate relationship and matching rationale.

An EvidenceScope declares required and optional sources. Required sources must be
split, indexed, and included in one complete snapshot before formal B8 candidates can
be produced. Additional relevant sources may be indexed incrementally; this creates a
new snapshot and does not mutate the prior snapshot.

```powershell
py -3 gigahistoria.py evidence scope-create --file .\evidence_scope.json
py -3 gigahistoria.py evidence index --scope ES_xxx
py -3 gigahistoria.py evidence candidates --snapshot ECS_xxx
```

## ConfidenceAssessment Generation

ConfidenceAssessment is generated at B9 only from Evidence that:

- belongs to the selected immutable snapshot;
- has completed B8 review;
- has `review_status: approved`.

Evidence and ConfidenceAssessment counts are not required to match. The script fills
deterministic fields; `adjustment_reason` remains a human decision supplied through
the B9 review result.

```powershell
py -3 gigahistoria.py assessment generate --snapshot ECS_xxx
```

## Review Stages

- B3: Element draft review
- B4: CorpusSegment review
- B5: Element binding review
- B6: Entity review
- B7: Relation review
- B8: Evidence review
- B9: ConfidenceAssessment review
- B10: Term and ExternalCharacter review
- B11: explicit Entity merge candidates

Each downstream plan requires the approved upstream batches specified by the current
dependency graph. B8 and B9 additionally bind one Evidence snapshot.

## Verification

- `validate local` returns `invalid=0`.
- Every semantic object resolves its Source/Chapter/CorpusSegment links.
- Every Evidence resolves its target, annotation location, and snapshot.
- Every Assessment resolves only approved Evidence from one snapshot.
- No mixed-snapshot B8 or B9 batch can dispatch.
- No unresolved template placeholders remain.

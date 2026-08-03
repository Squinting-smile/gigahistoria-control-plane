# Semantic And Evidence Layer Operation Plan

## Goal

Generate semantic candidates, build a complete Evidence snapshot, and create B3-B11
review plans without pushing business data to the Data Base.

## 1. Generate semantic candidates

```powershell
cd D:\Gigahistoria\91_scripts

py -3 gigahistoria.py generate semantic `
  --source 史记 --chapter 项羽本纪 --dry-run

py -3 gigahistoria.py generate semantic `
  --source 史记 --chapter 项羽本纪

py -3 gigahistoria.py validate local
```

## 2. Review B3-B7

Create local ReviewPlans for Element draft, CorpusSegment, Element binding, Entity,
and Relation. Creating a plan does not dispatch it.

```powershell
py -3 gigahistoria.py review plan `
  --stage B3_element_draft --source 史记 --chapter 项羽本纪 --batch-size 500

py -3 gigahistoria.py review show --plan RP_xxx
```

Dispatch selected batches only after their upstream dependencies are approved.

## 3. Define and index EvidenceScope

```powershell
py -3 gigahistoria.py evidence scope-create --file .\evidence_scope.json
py -3 gigahistoria.py evidence index --scope ES_xxx
py -3 gigahistoria.py evidence candidates --snapshot ECS_xxx
```

Formal B8 candidates require a complete snapshot. Optional sources may be added later
with incremental indexing, which creates a new snapshot.

## 4. Review Evidence and generate Assessment

Create and complete the B8 plan. Then generate B9 records from approved Evidence in
the same snapshot:

```powershell
py -3 gigahistoria.py assessment generate --snapshot ECS_xxx
```

Do not compare Evidence and Assessment by total count; only approved Evidence is
eligible for B9.

## 5. Review B10 and B11

B10 reviews Term and ExternalCharacter. B11 accepts only explicit merge candidate
files, records a full pre-merge snapshot, and supports event rollback.

## 6. Validate and package

```powershell
py -3 gigahistoria.py validate local
py -3 gigahistoria.py package generate --snapshot ECS_xxx --dry-run
py -3 gigahistoria.py package generate --snapshot ECS_xxx
```

Package generation requires the applicable review stages and one consistent Evidence
snapshot. `PackageManifest.client_delivery_status` remains a human field.

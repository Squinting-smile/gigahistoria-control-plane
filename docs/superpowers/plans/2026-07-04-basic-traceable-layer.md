# Basic Traceable Layer Operation Plan

## Goal

Generate SourceFile, Chapter, paragraph-level Segment, and sentence-level
CorpusSegment records for a selected Source and Chapter through the public CLI.

## Entry Point

```powershell
cd D:\Gigahistoria\91_scripts
py -3 gigahistoria.py --help
```

Do not run internal generator modules directly.

## Procedure

### 1. Validate layout and contracts

```powershell
py -3 gigahistoria.py layout init
py -3 gigahistoria.py validate local
py -3 gigahistoria.py validate schema
```

`validate schema` is read-only. It checks the two Base schemas but does not push
business data.

### 2. Preview the selected scope

```powershell
py -3 gigahistoria.py generate traceability `
  --source 史记 --chapter 项羽本纪 --dry-run
```

Confirm the selected Source, Chapter, input file, expected object counts, and protected
reviewed objects.

### 3. Generate

```powershell
py -3 gigahistoria.py generate traceability `
  --source 史记 --chapter 项羽本纪
```

The command writes incrementally to `02_source_file`, `03_chapter`, `04_segment`, and
`05_corpus_segment`.

### 4. Verify

```powershell
py -3 gigahistoria.py validate local
```

Acceptance conditions:

- no invalid local records;
- all parent links resolve;
- every CorpusSegment has one parent Segment;
- a Segment may have multiple CorpusSegments;
- no unresolved template placeholders;
- original and normalized Chinese text is intact.

### 5. Create review plans

Create B1 Chapter, B2 Segment, and B4 CorpusSegment plans only when their dependency
gates are satisfied. ReviewBatch size is at most 500 records. Dispatch is a separate,
selective operation and is not performed by generation.

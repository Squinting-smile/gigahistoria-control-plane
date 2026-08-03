# Basic Traceable Layer Design

## Scope

The traceable layer is generated from local Source metadata and raw historical
texts. Local Markdown and `.gigahistoria` are the business authority.

Inputs:

- `01_source`
- `raw`
- `90_templates`

Outputs:

- `02_source_file`
- `03_chapter`
- `04_segment`
- `05_corpus_segment`

## Data Model

For each selected source and chapter:

1. SourceFile records the physical input file, checksum, encoding, and Source link.
2. Chapter records the chapter boundary and ordered source position.
3. Segment records paragraph-level or source-layout-level blocks.
4. CorpusSegment splits Segment text into sentence-level review and extraction units.

Segment and CorpusSegment are not one-to-one. One Segment may contain multiple
CorpusSegments. Each CorpusSegment must link to exactly one parent Segment and retain
its Source, Chapter, order, text offsets, original text, normalized text, and content
hash.

## Parsing Rules

- Detect chapter headings with source-aware rules.
- Preserve Chinese original text and source annotation text.
- Remove transport metadata and page markers from normalized text.
- Do not introduce English translations into `normalized_text`.
- Split Segment at paragraph, layout, or citation-block boundaries.
- Split CorpusSegment at sentence boundaries while preserving the parent Segment link.
- Generate stable local IDs and SHA-256 content hashes.

## Write Rules

Generation is scoped by Source and Chapter and is incremental by default. It does not
clear complete output directories.

Objects in `pending_review`, `approved`, `rejected`, `needs_revision`, `revised`, or
`published` cannot be silently overwritten. Scoped reset requires `--reset`; a range
containing reviewed objects additionally requires `--force` and a prior backup.

Generated reviewable objects begin at `draft_ai`. Dispatch persists
`machine_checking`, runs deterministic checks, and only eligible objects enter
`pending_review`.

## Verification

- Every SourceFile links to an existing Source.
- Every Chapter links to an existing Source.
- Every Segment links to an existing SourceFile and Chapter.
- Every CorpusSegment links to an existing Segment, Source, and Chapter.
- CorpusSegment offsets and order are valid within the parent Segment.
- No unresolved template placeholders remain.
- Chinese text remains valid UTF-8 and `normalized_text` contains no generated English.
- `validate local` returns `invalid=0`.

## Commands

```powershell
cd D:\Gigahistoria\91_scripts

py -3 gigahistoria.py generate traceability `
  --source 史记 --chapter 项羽本纪 --dry-run

py -3 gigahistoria.py generate traceability `
  --source 史记 --chapter 项羽本纪

py -3 gigahistoria.py validate local
```

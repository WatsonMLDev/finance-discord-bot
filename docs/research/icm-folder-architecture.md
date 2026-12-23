# ICM Folder-as-Agent Architecture and Mutation Boundaries

## Context & Research Question

Against primary sources—the [`RinDig/icm-architect`](https://github.com/RinDig/icm-architect) skill repository, its templates and Python tools, and the underlying specification paper (*Interpretable Context Methodology: Folder Structure as Agentic Architecture*, Van Clief & McDermott, [`arXiv:2603.16021`](https://arxiv.org/abs/2603.16021))—how does the **Interpretable Context Methodology (ICM)** structure "folder structure as agent" workflows so progressive filesystem navigation and local code scripts replace monolithic system prompts and large tool-schema payloads?

This report documents the mechanics of ICM from verbatim primary files and evaluates where ICM fits—and where it requires architectural seams—inside an open-source personal finance Discord assistant tracking `Linked Accounts`, `Pending Holds`, `Posted Transactions`, `Internal Transfers`, `Annotations`, `Inquiries`, `Flags`, and `Recognition Patterns` (see [`GLOSSARY.md`](../../GLOSSARY.md)).

### Primary Sources Consulted

- **Paper / Protocol Specification**: Jake Van Clief & David McDermott, *"Interpretable Context Methodology: Folder Structure as Agentic Architecture"* (also introducing the *Model Workspace Protocol*), March 2026 — [`https://arxiv.org/abs/2603.16021`](https://arxiv.org/abs/2603.16021)
- **Reference Agent Skill Repository**: [`https://github.com/RinDig/icm-architect`](https://github.com/RinDig/icm-architect) (MIT License), examined verbatim across:
  - `README.md` and `SKILL.md`
  - `references/core.md`, `references/forms.md`, `references/system-map.md`, `references/bundle-from-sources.md`
  - `assets/templates/` (`entry.md`, `CONTEXT.md`, `stage-CONTEXT.md`, `questionnaire.md`, `bundle-schema.md`, `keep-out.txt`, `context-map-schema.md`, `context-map-node.md`, `object.md`, `process.md`, `concept.md`, `source.md`, `plan.md`, `claim.md`)
  - `scripts/` (`links.py`, `index.py`, `quotes.py`, `viz.py`)
- **Companion Methodology Repository**: [`https://github.com/RinDig/Interpretable-Context-Methodology`](https://github.com/RinDig/Interpretable-Context-Methodology)

---

## 1. ICM Primitives & Progressive Context Loading

ICM's central thesis is that sequential, human-inspectable agent work does not need multi-agent orchestration code: *"numbered folders carry sequencing, hierarchy carries context scoping, plain markdown files carry state. One agent, reading the right files at the right moment, replaces a multi-agent framework"* (`RinDig/icm-architect:SKILL.md#L9`, `README.md#L5`).

### 1.1 Three Primitives and Ten Invariants

Every ICM workspace is composed from three structural primitives (`SKILL.md#L35-L42`, `README.md#L18`):

1. **Sequence**: Numbered directories (`01_`, `02_`, ...) encoding execution order where each stage's `output/` becomes the next stage's input (`SKILL.md#L20`, `SKILL.md#L39`).
2. **Shelf**: A directory holding homogeneously shaped Markdown files, each instantiated by copying a blank starter from `_templates/` (`SKILL.md#L27`, `SKILL.md#L40`).
3. **Catalog**: A small, content-free routing file that points downward (`AGENTS.md`, `CONTEXT.md`, or a script-generated `_index.md`) and never stores domain payload (`SKILL.md#L41`, `references/core.md#L59`).

These primitives are governed by ten invariants (`SKILL.md#L15-L27`):

| # | Invariant | Operational Rule in `RinDig/icm-architect` | Source |
|---|---|---|---|
| 1 | **One folder, one job** | Each directory performs one step or holds one entity shape and documents itself internally. | `SKILL.md#L18` |
| 2 | **Small, stable entry file** | Root `AGENTS.md` stays under ~60 lines; answers only *"where am I, where does everything live, where do I go for task X"*. | `SKILL.md#L19`, `assets/templates/entry.md#L1-L26` |
| 3 | **Numbering encodes order** | `NN_kebab-name` (`01_research`) for stages; ordinal prefixes (`00-tracker.md`) for ordered files. | `SKILL.md#L20`, `references/core.md#L54` |
| 4 | **Every working folder has a contract** | A `CONTEXT.md` declaring exact `Inputs`, `Process`, `Outputs`, and `Check`. | `SKILL.md#L21`, `assets/templates/stage-CONTEXT.md#L1-L24` |
| 5 | **Factory vs. product** | Stable rules/schemas (`_shared/`, `references/`) live apart from per-run artifacts (`output/`). | `SKILL.md#L22`, `references/core.md#L21` |
| 6 | **Every step ends at a check** | Execution halts after each stage until verified by a person, script, or small model (`check.md`). | `SKILL.md#L23`, `references/core.md#L49` |
| 7 | **Load only what the step needs** | Keep active step context (entry + contract + references + inputs) under **~8,000 tokens**; *"Prevent, don't compress."* | `SKILL.md#L24`, `references/core.md#L70-L72` |
| 8 | **Plain text, linkable, queryable** | Markdown + YAML frontmatter; relative resolving links; one home per fact; `# Title` on first heading (`grep -rm1 '^# ' .`). | `SKILL.md#L25`, `references/core.md#L60` |
| 9 | **Status lives on disk** | Inferred from what files exist in `output/`, `check.md` verdicts, or a frontmatter `status:` line; `_index.md` is script-generated, never hand-edited. | `SKILL.md#L26`, `references/core.md#L61` |
| 10 | **Instantiate by copying** | New units copy `_templates/*`; workspace scripts live in `_tools/`. | `SKILL.md#L27`, `references/core.md#L55-L57` |

Underscore-prefixed folders sort to the top and contain workspace meta-machinery rather than run work: `_shared/` (factory reference), `_templates/` (starters), `_tools/` (scripts), `_meta/` (schemas and privacy blocklists), and `_archive/` (retired artifacts, never deleted blindly) (`references/core.md#L55`, `SKILL.md#L84`).

### 1.2 The Five Canonical Forms (and Umbrellas)

ICM defines five composable recipes over Sequences, Shelves, and Catalogs (`SKILL.md#L58-L66`, `references/forms.md#L1-L120`):

- **Pipeline** (`references/forms.md#L7-L38`): A numbered `stages/01_.../ -> 02_.../` production line with `output/` handoffs, `_shared/` factory rules, and `setup/questionnaire.md` for one-time factory configuration (`assets/templates/questionnaire.md#L1-L9`). Multiple pipelines sharing one `_shared/` factory form an **Umbrella** (`SKILL.md#L43`, `references/forms.md#L31`).
- **Record library** (`references/forms.md#L40-L63`): A `records/` shelf of uniform entities stamped from `_templates/record-template/`, each carrying a lifecycle `status:` line in frontmatter (`briefed -> active -> archived`) aggregated into `records/_index.md` by `_tools/index.py`. Records can internally nest mini-pipelines or bundles (`references/forms.md#L59`).
- **Knowledge bundle** (`references/forms.md#L65-L92`, `references/bundle-from-sources.md#L1-L106`): Cross-linked Markdown cards with typed YAML frontmatter (`type:`, `layer:`, `access_tier:`, `strength:`), read via layered loading (`layer A` essentials -> `layer B` task-scoped -> `layer C` raw evidence) rather than full-directory ingestion.
- **Context map** (`references/forms.md#L94-L116`, `assets/templates/context-map-node.md#L1-L29`): An organizational graph of closed node types (`team`, `process`, `job`, `data-asset`, `governance`, `pattern`) connected by `consumes:` and `produces:` frontmatter links.
- **System map** (`references/forms.md#L118-L120`, `references/system-map.md#L1-L124`, `assets/templates/object.md`, `assets/templates/process.md`): A change-impact graph (`objects/`, `processes/`, `effects/CONTEXT.md`) over a live codebase or vault that cites `path:line` and classifies entities into `live`, `leftover`, or `ghost` universes (`references/system-map.md#L21-L27`).

### 1.3 The Five-Layer Context Hierarchy & Token Budget

Rather than concatenating every domain rule, schema, and past state into a 30,000–50,000-token system prompt (`references/core.md#L70-L72`), ICM scopes context across five explicit layers (`references/core.md#L7-L23`, `arXiv:2603.16021`):

| Layer | Typical File | Question Answered | Architectural Role | Target Token Budget |
|---|---|---|---|---|
| **L0** | `AGENTS.md` | *"Where am I?"* | Workspace identity, folder table, event-to-route table | 300–800 tokens |
| **L1** | Root `CONTEXT.md` | *"Where do I go?"* | One-screen pipeline overview or record lifecycle | 200–500 tokens |
| **L2** | Stage / Shelf `CONTEXT.md` | *"What do I do?"* | **The control point**: explicit inputs, process, outputs, check | 200–500 tokens |
| **L3** | `references/`, `_shared/` | *"What rules apply?"* | **Factory** (stable constraints across runs) | 500–2,000 tokens |
| **L4** | `output/`, run inputs | *"What am I working with?"* | **Product** (working artifacts specific to this run) | Varies (total step < ~8,000 tokens) |

Key progressive-loading mechanisms in `RinDig/icm-architect`:

- **Vendor-neutral single entry point**: `AGENTS.md` is canonical (`README.md#L22`, `references/core.md#L52`). Client-specific entry files never duplicate content; `CLAUDE.md` contains `@AGENTS.md`, `GEMINI.md` contains `@./AGENTS.md`, and other tools get a one-line `"Read AGENTS.md first."` pointer (`references/core.md#L52`). `_tools/links.py` parses `@(\S+\.md)` imports to verify these pointers never dangle (`scripts/links.py#L40`, `scripts/links.py#L126-L128`).
- **L2 as explicit context selector (positive + negative boundaries)**: Every stage `CONTEXT.md` (`assets/templates/stage-CONTEXT.md#L5-L10`, `references/core.md#L27-L49`) divides `## Inputs` into exact backticked paths labeled `Working (this run):` and `Reference (every run):`, followed by an explicit negative fence:
  ```markdown
  Do NOT load: other stages' references, earlier runs, the whole `_shared/` folder.
  ```
  Context selection becomes an auditable file diff rather than runtime LLM judgment (`references/core.md#L20`).
- **Recursive L1 routers and generated `_index.md` files**: If an L3 reference directory or record shelf grows too large to scan, it receives its own internal `CONTEXT.md` router (`references/core.md#L22`) or a one-line-per-item `_index.md` generated from YAML frontmatter (`title`, `description`, `status`) by `_tools/index.py` (`scripts/index.py#L54-L71`). Agents jump via `_index.md` and relative links rather than crawling directories (`references/forms.md#L78`, `references/forms.md#L109`).
- **Hard privacy boundaries (`_meta/keep-out.txt` and `access_tier`)**: In Knowledge Bundles, raw verbatim transcripts/documents live inside `sources/raw/` (skipped by downstream readers), while `_meta/keep-out.txt` lists case-insensitive whole-word phrases (names, confidential terms) forbidden anywhere outside `sources/raw/` and `_meta/`—including frontmatter, `_index.md`, and `AGENTS.md` (`assets/templates/keep-out.txt#L1-L8`, `assets/templates/bundle-schema.md#L23-L25`, `scripts/quotes.py#L156-L185`). Notes also carry `access_tier` frontmatter to separate shareable abstracted patterns from restricted raw evidence (`references/forms.md#L80`).

### 1.4 The Cold-Agent "Walk Test"

ICM validates every workspace using the **Walk Test** (`SKILL.md#L97-L109`): a fresh agent with zero prior session state starts at the workspace root and must:

1. Read `AGENTS.md` (`assets/templates/entry.md`) and determine workspace identity and exact task location within `AGENTS.md` **plus at most two additional file reads** (`SKILL.md#L99`, `references/system-map.md#L64`).
2. Open the target stage's `CONTEXT.md` and find exact backticked input paths, numbered process steps, output path, and single concrete check (`SKILL.md#L100`).
3. Report workspace status purely by inspecting disk state (`stages/*/output/` artifacts, `check.md` verdicts, or record frontmatter `status:`) without hidden database/memory state (`SKILL.md#L101`, `assets/templates/CONTEXT.md#L16`).
4. Confirm zero content payload in routing catalogs, zero duplicated facts across files, total per-step load under ~8,000 tokens, and clean exit (`0`) from `python -I _tools/links.py` (`SKILL.md#L102-L107`).

---

## 2. Deterministic Code Scripts Inside Stages

ICM does not expose dozens of fine-grained Python functions to the LLM via persistent JSON tool-calling schemas. Instead, mechanical and deterministic operations are packaged as standalone CLI scripts inside `_tools/` and referenced only inside the specific stage contracts that use them (`README.md#L44`, `SKILL.md#L112`, `arXiv:2603.16021`).

### 2.1 How `RinDig/icm-architect` Structures and Invokes `scripts/*.py`

All four reference scripts in `RinDig/icm-architect/scripts/` follow strict design conventions:

- **Zero external dependencies & isolated invocation**: Every script uses Python 3 standard library modules only (`pathlib`, `re`, `json`, `sys`, `urllib.parse`, `bisect`, `os`) and documents invocation with Python's isolated flag `python -I _tools/<script>.py` from the workspace root (`SKILL.md#L104`, `scripts/links.py#L4-L6`, `scripts/index.py#L4`, `scripts/quotes.py#L5-L6`).
- **Workspace-root self-discovery**: Scripts default `root` to `Path(__file__).resolve().parent.parent` (the parent of `_tools/`), making invocations location-independent (`scripts/links.py#L93`, `scripts/index.py#L52`, `scripts/quotes.py#L172`).
- **Deterministic exit codes (`0` vs. `1`) and plain-text diagnostics**:
  - `scripts/links.py` (`#L1-L164`): Walks `.md` files outside `.git`, `node_modules`, `_archive`, `_templates`, and `raw`; verifies Markdown links `[text](path)`, frontmatter `consumes:`/`produces:` paths, `@AGENTS.md` pointer imports, and backticked paths under `## Inputs` headings. Notably, lines under `## Inputs` containing `"reference"` are checked strictly (`h.exists()`), whereas `"working"` per-run inputs pass as long as their parent directory exists (`h.parent.is_dir()`), because prior-run outputs might not exist before execution (`scripts/links.py#L131-L140`). Optional `--graph FILE` emits a JSONL node/edge graph (`#L144-L153`).
  - `scripts/index.py` (`#L1-L76`): Scans target shelf directories for `.md` files (excluding `NOT_NOTES` like `AGENTS.md`, `CONTEXT.md`, `_index.md`, `log.md`) and record subfolders containing `CONTEXT.md`, parses YAML frontmatter (`title`, `description`, `status`), and overwrites `<folder>/_index.md` with header `<!-- generated by _tools/index.py; do not edit -->` (`#L58-L70`).
  - `scripts/quotes.py` (`#L1-L235`): Parses `"verbatim line" (key position)` citations against `sources/raw/*` (supporting timestamped transcripts, paged documents, and plain text), verifies ellipsis cuts (`...`) do not drop negations (`NEGATION` regex `#L37-L38`, `#L208-L211`), enforces citation presence under `## In their words` (`#L162-L169`), and scans all non-skipped `.md` files (including frontmatter and catalogs) for `_meta/keep-out.txt` violations (`#L178-L185`), exiting `1` on any problem (`#L229`).
  - `scripts/viz.py` (`#L1-L589`): Compiles one or more `links.py --graph` JSONL files into a standalone interactive Cytoscape.js + Marked HTML viewer (`viz.html`) with backlink inspection (`#L121-L129`).

### 2.2 Integration with Stage Markdown Contracts and `check.md` Gates

Scripts integrate with stage contracts (`stages/NN_name/CONTEXT.md`) at two distinct points:

1. **Inside `## Process` ("the command is the step")**: Instead of describing data manipulation in prose or exposing an always-loaded MCP tool schema, the L2 `CONTEXT.md` embeds the exact CLI invocation inline (`SKILL.md#L112`, `assets/templates/stage-CONTEXT.md#L14`):
   ```markdown
   ## Process
   1. If an input is missing or empty, stop and say which.
   2. Run `python -I _tools/count_rows.py stages/03_tally/output/rows.csv`.
   ```
   Because the agent only reads `stages/03_tally/CONTEXT.md` when routed to stage `03`, zero tokens are spent on `count_rows.py`'s interface during stages `01` or `02`.
2. **Inside `## Check` (Automated Verification Gate)**: Invariant 6 mandates that every stage end at a concrete check (`SKILL.md#L23`, `references/core.md#L48-L49`, `assets/templates/stage-CONTEXT.md#L22-L24`). When the checker is a script (or small verifier model) rather than a human, it writes `check.md` alongside the stage's `output/` artifact:
   - First line `pass` -> the agent may route to the next numbered stage (`assets/templates/entry.md#L19`, `assets/templates/CONTEXT.md#L16`).
   - First line `fail: <why>` -> execution halts immediately so upstream errors cannot cascade downstream (`SKILL.md#L23`).
   - ICM's *"Let it harden"* guardrail (`SKILL.md#L112`) codifies progressive automation: start with human checks, script any check or mechanical step whose rules stabilize, and fold stages that require no judgment.

### 2.3 Adapting `_tools/*.py` to a Relational Financial Database (SQLite / Postgres)

In a personal finance system, storing thousands of individual `Pending Holds` and `Posted Transactions` as separate Markdown files would break ACID guarantees, decimal precision, idempotency on Plaid webhook replays, and relational join integrity (such as linking a `Posted Transaction` that supersedes an earlier `Pending Hold`, or pairing two legs of an `Internal Transfer` across `Linked Accounts`).

Adapting ICM's `_tools/*.py` pattern to wrap SQLite or Postgres preserves relational integrity while keeping agent context interpretable and under ~8,000 tokens:

- **Relational DB as Ledger Source of Truth; Markdown/JSON Slices as L4 Working Artifacts**:
  - Normalized tables store `Linked Accounts`, `Pending Holds`, `Posted Transactions`, `Internal Transfers`, `Annotations`, `Flags`, and execution audit logs.
  - At the start of a stage, a deterministic CLI script (e.g., `python -I _tools/ledger.py export-unclassified --run-id <id> --out stages/01_triage/output/unclassified.md`) queries the database and materializes a compact, human-readable Markdown/JSON batch slice (under the stage's token cap) into `output/`.
- **Stage-Scoped CLI Subcommands Replace Global Database Tool Schemas**:
  - Rather than giving the LLM raw SQL access or loading 25 CRUD tool schemas into every turn, each stage's `CONTEXT.md` documents only the 1–2 CLI commands permitted in that stage (e.g., stage `02_match` invokes `_tools/reconcile_holds_and_transfers.py`; stage `03_classify` reads `instance/patterns/_index.md` and writes proposed classifications to `output/proposals.json`; stage `04_commit` runs `_tools/apply_classifications.py --verify`).
- **Deterministic `check.md` Financial Invariants**:
  - Verification scripts write `pass` or `fail: <why>` to `output/check.md` by checking hard accounting invariants against the DB and stage output: every proposed transaction ID exists on an active `Linked Account`, every `Internal Transfer` pairs equal-and-opposite legs within a valid settlement window without counting as external spending, no `Posted Transaction` double-counts its superseded `Pending Hold`, and every applied `Recognition Pattern` slug resolves in `instance/patterns/_index.md`.

---

## 3. Batch Pipelines vs. Live Conversational Chatbots

ICM's authors explicitly state the boundary where filesystem orchestration stops and application framework code is required (`SKILL.md#L113`, corroborated in `arXiv:2603.16021`):

> **"Know where ICM loses.** Real-time multi-agent collaboration, high-concurrency multi-user serving, and automated mid-pipeline branching genuinely need framework code. ICM is for sequential, checked, repeatable work: most knowledge work, but not all of it." (`RinDig/icm-architect:SKILL.md#L113`)

### 3.1 Where ICM Naturally Fits: Asynchronous Batch Financial Flows

ICM's **Pipeline** (`references/forms.md#L7-L38`) and **Knowledge bundle / Record library** (`references/forms.md#L40-L92`) forms map cleanly onto asynchronous background jobs triggered by Plaid sync webhooks or scheduled cron timers:

1. **Transaction Sync & Reconciliation Pipeline** (isolated per-run directory `runs/<sync-id>/stages/01_...` or sequential single-worker queue):
   - `01_ingest`: Deterministic script pulls Plaid sync deltas into SQLite/Postgres (`Pending Holds` and `Posted Transactions` across `Linked Accounts`) and emits a summary slice + `check.md`.
   - `02_reconcile`: Deterministic matcher pairs `Pending Hold` -> `Posted Transaction` settlements (handling tip/gas-pump amount drift) and links cross-account `Internal Transfers`; ambiguous candidates are emitted to `output/ambiguous_pairs.md`.
   - `03_classify`: Agent loads `AGENTS.md` -> stage `CONTEXT.md` -> `instance/patterns/_index.md` + matching `Recognition Pattern` files + `output/unclassified.md` (<8,000 tokens total), auto-applying high-confidence patterns and drafting `Inquiry` candidates for unrecognizable merchants or unexplained `Internal Transfers`.
   - `04_verify_and_enqueue`: Script validates schema/privacy rules into `check.md` and enqueues verified `Inquiries` for Discord delivery.
2. **Periodic Pattern Compaction & Budget Review Pipelines**: Weekly/monthly batch runs that inspect recent user `Annotations` and `Flags`, propose durable `Recognition Patterns` (following ICM's rule of requiring repeated evidence before codifying a cross-cutting pattern, cf. `references/forms.md#L113`), and write human-editable drafts before promotion.

### 3.2 Where Pure ICM Breaks Down: Live Conversational Discord Sessions

Using raw ICM pipeline folders directly as the runtime state machine for live Discord chat introduces four failure modes:

| Failure Mode | Why Pure ICM Breaks Down | Primary Source Anchor |
|---|---|---|
| **1. State Contention & Non-Atomic Disk Writes** | Pipeline status is whatever exists in `stages/*/output/` (`assets/templates/CONTEXT.md#L16`), and `_tools/index.py` rewrites `_index.md` via plain `Path.write_text()` without file locking (`scripts/index.py#L70`). Concurrent Discord replies and background Plaid sync runs mutating the same `output/` or `_index.md` will race, clobber edits, or read half-written state. | `SKILL.md#L26`, `SKILL.md#L113`, `scripts/index.py#L70` |
| **2. Cold-Walk Latency vs. Conversational Memory** | Walking `L0 -> L1 -> L2 -> L3 -> L4` sequentially via separate file-read tool calls adds multi-turn LLM latency to interactive chat. Conversely, keeping a long-lived stateful agent session across dozens of chat messages causes context drift and breaks ICM's `<8,000`-token stateless per-step isolation. | `references/core.md#L9-L15`, `references/core.md#L70-L72` |
| **3. Dynamic Mid-Turn Conversational Branching** | ICM Pipelines execute in fixed `01_ -> 02_ -> 03_` folder order (`SKILL.md#L20`, `SKILL.md#L113`). In Discord, a user replying to an `Inquiry` may simultaneously provide an `Annotation` (*"$84 at Target was $60 groceries + $24 household"*), confirm an `Internal Transfer`, add a reimbursement `Flag`, and ask *"how much dining budget is left?"*—requiring dynamic intent fan-out rather than linear directory handoffs. | `SKILL.md#L113`, `arXiv:2603.16021` |
| **4. Ephemeral Cross-Turn Discord Session State** | Discord message/thread IDs, reply correlation, retry idempotency, and concurrent open `Inquiries` across days do not fit a single-slot `stages/*/output/` folder where *"the next stage reads whatever is here"* (`references/forms.md#L21`). | `references/forms.md#L21`, `SKILL.md#L113` |

### 3.3 Hybrid Architecture: Event-Driven Discord Harness + Scoped ICM Shelves

To combine responsive Discord UX with ICM's interpretability and token discipline:

1. **Application Harness Owns Concurrency, Routing, and ACID State**: A Python Discord bot + webhook process manages event loops, per-thread locks, Discord message correlation, and SQLite/Postgres writes.
2. **Each Conversational Turn Executes a Single Scoped ICM Task Contract**: Instead of chaining multi-stage folders mid-chat, the Discord router maps an incoming turn (e.g., *reply to active `Inquiry`*, *ad-hoc budget query*, *manual `Flag` request*) directly to one L2 task `CONTEXT.md` (`contracts/resolve-inquiry/CONTEXT.md`), pre-loading L0 + L2 + the specific `Inquiry` context + relevant `Recognition Patterns` `_index.md` in a single bounded (<8,000-token) prompt turn.
3. **`Inquiries` Modeled via Database + Optional ICM Record Library Projection**: Active `Inquiries` carry lifecycle status (`open -> answered -> resolved`) in Postgres/SQLite (preventing write races) and can optionally project one self-contained record folder per `Inquiry` (`instance/inquiries/inq-2026-0042/CONTEXT.md`, per ICM's **Record library** form, `references/forms.md#L40-L63`) written exclusively through a serialized `_tools/inquiry_record.py` helper that acquires a lock before updating the record and regenerating `_index.md`.

---

## 4. Safe Folder Mutation & Open-Source Privacy Seam

An open-source personal finance bot faces a dual boundary problem:
1. **Self-corruption risk**: If the agent can freely edit workspace Markdown files to learn `Recognition Patterns` or update `Inquiries`, a hallucination or prompt injection inside a merchant descriptor could overwrite `AGENTS.md`, weaken a stage's `CONTEXT.md` `## Check`, or alter `_tools/*.py`.
2. **Privacy & git-leak risk**: Personal budget rules, `Annotations`, `Linked Account` names, merchant `Recognition Patterns`, and PII blocklists must never tangle with the open-source repository tree or leak into commits/logs.

### 4.1 Primary ICM Mechanisms for Separation and Privacy

`RinDig/icm-architect` provides four explicit structural rules that establish this seam:

1. **Method and Instance Live Apart**:
   - *"The blank, reusable template of a structure is a different artifact from any filled-in deployment of it. When a structure proves out, extract the template before it tangles with the data."* (`references/core.md#L65`; see also `SKILL.md#L93` and `references/forms.md#L115`).
2. **Factory vs. Product + One-Time Setup Questionnaire**:
   - `setup/questionnaire.md` (`assets/templates/questionnaire.md#L1-L9`) captures user-specific rules once and writes them into `_shared/` reference files so workflow contracts remain generic while user preferences live in modular reference files.
3. **Instantiate by Copying + Script-Only Index Generation**:
   - Agents never invent ad-hoc file structures or hand-edit `_index.md`; every new record or concept is stamped from `_templates/*` (`SKILL.md#L27`) and indexed deterministically by `_tools/index.py` (`SKILL.md#L26`, `scripts/index.py#L58`).
4. **Hard Keep-Out Scanning & Access Tiers**:
   - `_meta/keep-out.txt` (`assets/templates/keep-out.txt#L1-L8`) + `_tools/quotes.py` (`scripts/quotes.py#L156-L185`) enforce whole-word case-insensitive checks across every Markdown file (including YAML frontmatter and catalogs), failing with exit code `1` if restricted identifiers escape raw storage, and explicitly instructing: *"Keep this file out of anything that is published"* (`assets/templates/keep-out.txt#L6`, `assets/templates/bundle-schema.md#L25`).
   - Knowledge Bundle notes carry `access_tier` frontmatter (`references/forms.md#L80`) and role-only anonymization rules (`assets/templates/bundle-schema.md#L24`, `references/bundle-from-sources.md#L78`) so private raw evidence never travels into shareable layers.

### 4.2 Concrete Two-Tree Architecture for `finance-discord-bot`

Applying ICM's *Method vs. Instance* rule produces a clean split between the **Immutable Open-Source Method Tree** (tracked in public Git) and the **Mutable Private Instance Tree** (mounted via `$FINANCE_INSTANCE_DIR` outside the repo, or placed under a strictly `.gitignore`d `instance/` mount point backed by a private Git repo/volume):

```text
finance-discord-bot/                  # PUBLIC GIT REPO (Read-Only to Agent at Runtime)
├─ AGENTS.md                          # L0 catalog: routes tasks to contracts/ & instance/
├─ CONTEXT.md                         # L1 architecture & lifecycle overview
├─ _meta/
│  └─ schema.md                       # Closed frontmatter schemas for Recognition Patterns & Inquiries
├─ _templates/
│  ├─ recognition-pattern.md          # Blank stamp for a learned Recognition Pattern
│  ├─ inquiry-record.md               # Blank stamp for an Inquiry record
│  └─ budget-policy.md                # Blank starter filled via setup/questionnaire.md
├─ _tools/                            # Deterministic stdlib/DB Python CLIs (read-only)
│  ├─ links.py                        # Verifies relative links & contract Inputs across trees
│  ├─ index.py                        # Regenerates instance/*/_index.md deterministically
│  ├─ privacy_check.py                # Adapts quotes.py keep-out + regex PII/account checks
│  ├─ ledger.py                       # Scoped read/write CLI over SQLite/Postgres
│  └─ promote_pattern.py              # Atomically stamps, validates & indexes a Recognition Pattern
├─ setup/
│  └─ questionnaire.md                # Bootstraps instance/_shared/ for a new user
├─ stages/                            # Batch reconciliation Pipeline contracts (L2 CONTEXT.md only)
│  ├─ 01_ingest/CONTEXT.md
│  ├─ 02_reconcile/CONTEXT.md
│  └─ 03_classify/CONTEXT.md
└─ contracts/                         # Single-turn conversational L2 contracts for Discord turns
   ├─ resolve-inquiry/CONTEXT.md
   └─ explain-budget/CONTEXT.md

$FINANCE_INSTANCE_DIR/ (or instance/) # PRIVATE USER VOLUME / PRIVATE REPO (Gitignored in OSS repo)
├─ _meta/
│  └─ keep-out.txt                    # Real account numbers, legal names, employer strings (unpublished)
├─ _shared/                           # User's personal factory rules (from setup/questionnaire.md)
│  ├─ budget-categories.md
│  └─ transfer-policies.md
├─ patterns/                          # Shelf of learned Recognition Patterns (mutable via _tools/)
│  ├─ _index.md                       # Script-generated by _tools/index.py
│  └─ venmo-rent-split.md             # Stamped from _templates/recognition-pattern.md
├─ inquiries/                         # Record library of open/resolved Inquiries
│  ├─ _index.md                       # Script-generated by _tools/index.py
│  └─ inq-2026-0042/CONTEXT.md
├─ runs/                              # Ephemeral per-run L4 working outputs & check.md verdicts
│  └─ sync-20261223T1800Z/
│     ├─ 01_ingest/{output/, check.md}
│     ├─ 02_reconcile/{output/, check.md}
│     └─ 03_classify/{output/, check.md}
└─ db/
   └─ finance.sqlite                  # ACID store for Linked Accounts, Pending Holds, Posted Transactions,
                                      # Internal Transfers, Annotations, Inquiries, and Flags
```

### 4.3 Mutation Guardrails for Agent-Evolved Knowledge

To allow the assistant to learn new `Recognition Patterns` and record `Annotations` / `Flags` from Discord `Inquiries` without risking harness corruption or privacy leaks:

1. **OS / Mount-Level Read-Only Enforcement on the Method Tree**: Run the agent worker with `AGENTS.md`, `CONTEXT.md`, `stages/`, `contracts/`, `_meta/schema.md`, `_templates/`, and `_tools/` mounted read-only (or disallow write paths outside `$FINANCE_INSTANCE_DIR` inside the agent tool wrapper). The agent cannot rewrite its own prompts, checks, or Python scripts.
2. **Mediated Writes via `_templates/` + `_tools/promote_pattern.py`**:
   - When a user's `Annotation` on an `Inquiry` reveals a repeatable rule, the agent does not freehand-write arbitrary Markdown into `patterns/`. Instead, it proposes structured fields (merchant matcher, `Internal Transfer` vs. category target, confidence conditions, anonymized provenance) to `_tools/promote_pattern.py` (or writes a draft to `runs/<id>/output/pattern_draft.md`).
   - The script stamps `_templates/recognition-pattern.md`, validates required YAML frontmatter against `_meta/schema.md`, sanitizes Markdown links/headings to prevent prompt-injection breakout, runs `privacy_check.py` (enforcing `instance/_meta/keep-out.txt` and account-number patterns), writes `check.md` (`pass` / `fail: <why>`), atomically moves the file into `instance/patterns/<slug>.md` via `os.replace`, and regenerates `instance/patterns/_index.md` via `index.py`.
3. **CI Privacy Gate on the Open-Source Repo**: Run `python -I _tools/links.py` and `python -I _tools/privacy_check.py` in CI on the public repository to guarantee all contract links resolve against blank example fixtures while zero `instance/` artifacts, `_meta/keep-out.txt` entries, or personal `Recognition Patterns` can ever be committed upstream.

---

## Summary Decision Matrix for `finance-discord-bot`

| Subsystem | Recommended Pattern | Rationale Grounded in Primary Sources |
|---|---|---|
| **Prompt & Context Routing** | ICM L0–L4 hierarchy (`AGENTS.md` -> `CONTEXT.md` -> `L2` contract -> `_shared/` -> `output/`), <8,000 tokens/step | Prevents 30k–50k monolithic prompt bloat; auditable `Inputs` + `Do NOT load:` fences (`references/core.md#L7-L50`, `#L70-L72`). |
| **Database & Tool Access** | Relational DB (SQLite/Postgres) wrapped by stage-scoped `python -I _tools/*.py` CLIs + `check.md` gates | Eliminates global JSON tool-schema bloat while preserving ACID ledger integrity for `Pending Holds`, `Posted Transactions`, and `Internal Transfers` (`SKILL.md#L23`, `#L112`). |
| **Background Account Sync** | ICM **Pipeline** (`stages/01_ingest` -> `02_reconcile` -> `03_classify`) writing to per-run `instance/runs/<id>/` | Sequential, repeatable, check-gated workflow—ICM's primary sweet spot (`references/forms.md#L7-L38`). |
| **Live Discord Chat & `Inquiries`** | Event-driven Python harness + single-turn L2 task contracts + locked DB/`Record library` `Inquiry` projection | Avoids ICM's documented concurrency, lock-free file contention, and mid-pipeline branching limitations (`SKILL.md#L113`, `scripts/index.py#L70`). |
| **Learned `Recognition Patterns` & User Rules** | Immutable git-tracked Method tree (`:ro`) + external/gitignored `instance/` Shelf mutated via `_templates/` & `keep-out.txt` checks | Enforces *"Method and instance live apart"* and prevents prompt-injection self-modification or PII leaks into OSS commits (`references/core.md#L65`, `assets/templates/keep-out.txt`). |

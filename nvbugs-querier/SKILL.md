---
name: nvbugs-querier
description: >
  Query, create, comment on, and close NVBugs using the NVBugs REST API
  via the bundled nvbugs_api.py script (no MCP dependency). Use when asked about
  NVBugs, bug status, bug searches, filing new bugs, closing bugs, or adding
  comments. Triggers on: "look up nvbug X", "search for TRT-LLM bugs",
  "file a blossom bug", "create an nvbug", "close bug X", "comment on bug X",
  "what's the status of nvbug X", "find open P0 bugs", "search bugs with keyword Y".
  中文关键词：查询nvbug、搜索bug、创建bug、关闭bug、添加评论、bug状态。
---

# NVBugs REST API

API: `https://prod.api.nvidia.com/int/nvbugs/api/`

Requires `NVBUGS_API_TOKEN` in `.env`.

## CLI Tool

All operations go through `scripts/nvbugs_api.py` — Python stdlib only, no external dependencies.

**Important**: The script auto-loads `NVBUGS_API_TOKEN` from `.env` in the current working directory. Always run from the **project root** (where `.env` lives) — do NOT `cd` into the skill directory. Use the absolute path to invoke the script.

### Commands

```
nvbugs_api.py get-bug <bug_id> [--json]
nvbugs_api.py search-bugs [--synopsis X] [--module X] [--status X] [--priority X]
                          [--keywords X] [--severity X] [--disposition X]
                          [--submitter X] [--assignee X] [--description X]
                          [--limit N] [--json]
nvbugs_api.py create-bug --template {blossom,trt,trt-llm} --synopsis "..." [--description "..."] [--keywords "..."] [--dry-run]
nvbugs_api.py comment-bug <bug_id> --text "..." [--no-notify]
nvbugs_api.py close-bug <bug_id> [--comment "..."] [--dry-run]
nvbugs_api.py update-bug <bug_id> [--status X] [--synopsis X] [--keywords X] [--priority X] [--dry-run]
```

## Workflows

### 1. Search Bugs

Build filters from the user's criteria, then run `search-bugs`:

```bash
# Open TRT-LLM P0 bugs
python3 <skill-dir>/scripts/nvbugs_api.py search-bugs \
  --module "TensorRT - TRT_LLM" --status "Dev - Open - To fix" --priority "P0-Must have"

# Bugs with keyword containing "L0" in synopsis
python3 <skill-dir>/scripts/nvbugs_api.py search-bugs --synopsis "*[L0]*"

# Blossom GPU-drop bugs
python3 <skill-dir>/scripts/nvbugs_api.py search-bugs --module "IPP - Blossom Support" --synopsis "*GPU drop*"
```

Filter values support wildcards (`*`), `AND`, `OR`, `NOT`. See **references/api-fields.md** for all searchable fields and values.

After getting results, summarize: total count, breakdown by status/priority, and list notable bugs.

### 2. Get Bug Details

```bash
python3 <skill-dir>/scripts/nvbugs_api.py get-bug 5978049
```

### 3. Create Bug from Template

Three templates available, each modeled after a real reference bug. Read `references/bug-templates.json` for full payloads. The `_`-prefixed fields (`_reference_bug`, `_synopsis_format`, `_description_template`, `_notes`) are metadata for Claude — they are stripped before submission.

**`create-bug` creates a submitted bug** (the NVBugs API does not support draft creation). Always use `--dry-run` first to review before creating.

#### `blossom` — Blossom node issues (ref: NVBug 5849745)

- Module: IPP - Blossom Support
- Synopsis format: `[sw-tensorrt] [Blossom] <node-name> <issue>`
- Priority: P0-Must have, Keywords: `blossom_cust_trt`
- CC: Blossom support team (pre-filled)
- **Do NOT set Engineer or ARB** — Blossom team triages internally

```bash
python3 <skill-dir>/scripts/nvbugs_api.py create-bug --template blossom \
  --synopsis "[sw-tensorrt] [Blossom] a4u8g-0059 has GPU drop" \
  --description "Node a4u8g-0059.ipp2a2.colossus (A10) GPU count decreased: 8 -> 7." --dry-run
```

#### `trt` — TensorRT bugs (ref: NVBug 2634116)

- Module: Machine Learning - TensorRT
- Priority: Unprioritized (set by triager later)
- Description must include: Environment, Reproduction Steps, Expected/Actual Behavior

```bash
python3 <skill-dir>/scripts/nvbugs_api.py create-bug --template trt \
  --synopsis "Convolution layer produces wrong output with INT8 on A100" \
  --description "Environment\nGPU: A100\nTRT: 10.5\nCUDA: 12.6\n\nReproduction Steps\n..." --dry-run
```

#### `trt-llm` — TRT-LLM bugs (ref: NVBug 4465156)

- Module: TensorRT - TRT_LLM
- Priority: Unprioritized (set by triager later)
- Description must include: Problem Description, Environment (CPU/GPU/Libraries/OS), Steps to Reproduce, Expected/Actual Behavior

```bash
python3 <skill-dir>/scripts/nvbugs_api.py create-bug --template trt-llm \
  --synopsis "Attention kernel crash on H100 with FP8" \
  --description "Description of the problem\nSegfault in attention kernel...\n\nEnvironment\nGPU: H100\nTRT-LLM: main\nCUDA: 12.6\n\nSteps to Reproduce\n1. Run ...\n\nExpected Behavior\n...\n\nActual Behavior\n..." --dry-run
```

**Always use `--dry-run` first** and confirm with the user before creating.

### 4. Add Comment

```bash
python3 <skill-dir>/scripts/nvbugs_api.py comment-bug 5978049 --text "Verified fix on A100."
```

### 5. Close Bug

Fetches the bug, clears ARB, adds an optional comment, sets status to "Dev - Closed - Verified", and saves.

```bash
# Dry run
python3 <skill-dir>/scripts/nvbugs_api.py close-bug 5978049 --comment "Verified and closing." --dry-run

# Close for real
python3 <skill-dir>/scripts/nvbugs_api.py close-bug 5978049 --comment "Verified and closing."

# Close without notification
python3 <skill-dir>/scripts/nvbugs_api.py close-bug 5978049 --no-notify
```

**Always use `--dry-run` first** and confirm with the user before closing.

## Safety Rules

- **create-bug**: Always `--dry-run` first, show the user what will happen, and get explicit confirmation before creating (bugs are submitted immediately, not drafts).
- **close-bug / update-bug**: Always `--dry-run` first, show the user what will happen, and get explicit confirmation before running without `--dry-run`.
- **comment-bug**: Show the user the exact comment text before posting.
- Never close or modify bugs without the user's explicit request.

## Reference Files

- **references/api-fields.md** — Searchable field names, filter syntax, status/priority values, response schema
- **references/bug-templates.json** — Template payloads for blossom/trt/trt-llm bug creation

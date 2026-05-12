# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

A .NET (C#) code-quality scanner powered by **Tree of Thoughts** (ToT) reasoning via the `claude -p` CLI.  
It clones a GitHub .NET repo, analyses each `.cs` file across three reasoning angles, and posts confirmed findings as **GitHub Issues** on `702nethunter/tot-engine` for review.

No external Python packages — only `claude`, `gh`, and `git` must be on `PATH`.

## Running the scanner

```bash
# Dry run — ToT analysis only, no Issues posted
python scanner.py \
  --target-repo https://github.com/owner/dotnet-app \
  --no-publish

# Full run — analyse and post findings as GitHub Issues
python scanner.py \
  --target-repo  https://github.com/owner/dotnet-app \
  --issues-repo  702nethunter/tot-engine \
  --max-files 10 \
  --beam-width 3 \
  --min-score 0.55
```

## Architecture

```
scanner.py
├── ThoughtState        one ToT branch (hypothesis + all scores)
├── FileResult          per-file output (confirmed issues list)
└── DotNetCodeScanner
    ├── collect_cs_files()    glob *.cs, skip obj/bin/Migrations/generated
    ├── scan_file()           per-file ToT pipeline (see below)
    ├── generate_report()     LLM-written Markdown summary
    ├── setup_labels()        idempotent label creation via gh CLI
    ├── publish_as_issues()   one Issue per finding + one summary Issue
    └── run()                 orchestrates everything
```

### Per-file ToT pipeline (`scan_file`)

Three parallel thought branches, one per angle:

| # | Angle | GitHub label |
|---|-------|-------------|
| 1 | SOLID / design patterns | `solid-design` |
| 2 | Async/await & threading | `async-threading` |
| 3 | Exception handling & resources | `exception-resources` |

```
generate_thoughts (3 branches)
  → state_value_score ×3
  → vote_branches
  → compute_final_score
  → self_reflect (survivors above min-score only)
  → compute_final_score
  → confirmed issues (score >= min-score, not rejected)
```

### Scoring weights

| Component          | Weight |
|--------------------|--------|
| `state_value`      | 0.45   |
| `vote_score`       | 0.35   |
| `reflection_score` | 0.20   |

Rejected findings get `final_score = 0.0` regardless.

### GitHub Issues layout

Each confirmed finding → one Issue with labels `dotnet-scan`, `critical`/`moderate`, and the angle label.  
After all findings are posted, a **summary Issue** is created with a table linking every detail Issue and the full Markdown report in a `<details>` block.

Labels are created/updated automatically via `gh label create --force`.

## Key flags

| Flag            | Default                    | Effect |
|-----------------|---------------------------|--------|
| `--target-repo` | _(required)_              | GitHub URL of the .NET repo to scan |
| `--issues-repo` | `702nethunter/tot-engine` | Where findings are posted as Issues |
| `--max-files`   | `10`                      | Files scanned (largest first) |
| `--beam-width`  | `3`                       | Top findings kept per file |
| `--min-score`   | `0.55`                    | Threshold to confirm a finding |
| `--no-publish`  | `false`                   | Skip GitHub Issues (dry run) |

Auto-excluded: `obj/`, `bin/`, `Migrations/`, `.Designer.cs`, `.g.cs`, `AssemblyInfo.cs`, `GlobalUsings.cs`.

## Archive

`archive/tot_investigation.py` — original manual ToT prototype (uses stdin prompts, no automation).

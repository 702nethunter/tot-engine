#!/usr/bin/env python3
"""
.NET code quality scanner — Tree of Thoughts + Claude CLI.

Scans a GitHub .NET repo, scores findings with ToT reasoning,
then posts each confirmed finding as a GitHub Issue and a summary issue.

Usage:
    python scanner.py \
        --target-repo  https://github.com/owner/dotnet-app \
        --issues-repo  702nethunter/tot-engine \
        [--max-files 10] [--beam-width 3] [--min-score 0.55] \
        [--no-publish]

Prerequisites:
    - `claude` CLI on PATH and authenticated
    - `gh` CLI on PATH and authenticated (repo + issues scope)
    - `git` on PATH
"""

import argparse
import json
import os
import subprocess
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional


# ─────────────────────────────────────────────────────────────
# Data model
# ─────────────────────────────────────────────────────────────

@dataclass
class ThoughtState:
    id: str
    hypothesis: str
    evidence_needed: List[str]
    depth: int
    angle_index: int = 0          # index into DotNetCodeScanner._ANGLES
    parent_id: Optional[str] = None

    state_value: float = 0.0
    vote_score: float = 0.0
    reflection_score: float = 0.0
    final_score: float = 0.0

    evidence_found: List[str] = field(default_factory=list)
    weaknesses: List[str] = field(default_factory=list)
    next_steps: List[str] = field(default_factory=list)
    rejected: bool = False
    rejected_reason: Optional[str] = None


@dataclass
class FileResult:
    path: str
    issues: List[dict]            # each dict also carries angle_index
    top_hypotheses: List[ThoughtState]
    summary: str


# ─────────────────────────────────────────────────────────────
# Scanner
# ─────────────────────────────────────────────────────────────

class DotNetCodeScanner:

    _SKIP_SUFFIXES  = {".Designer.cs", ".g.cs", ".g.i.cs"}
    _SKIP_FILENAMES = {"AssemblyInfo.cs", "GlobalUsings.cs"}
    _SKIP_DIRS      = {"obj", "bin", ".git", "node_modules", "packages", "Migrations", ".vs"}

    _ANGLES = [
        "SOLID principles and design patterns (God class, Feature Envy, SRP violations, missing abstractions)",
        "Async/await and threading (async void, sync-over-async, missing ConfigureAwait, thread safety, deadlock risk)",
        "Exception handling and resource management (empty catch, swallowed exceptions, missing using/IDisposable, unclosed streams)",
    ]

    # GitHub label for each angle (same index as _ANGLES)
    _ANGLE_LABELS = ["solid-design", "async-threading", "exception-resources"]

    _MAX_CODE_CHARS = 8_000

    # Labels created in the issues repo before posting
    _LABELS = [
        ("dotnet-scan",         "0075ca", "ToT .NET scanner finding"),
        ("critical",            "d93f0b", "Score >= 0.75 — high-confidence issue"),
        ("moderate",            "e4e669", "Score 0.55-0.74 — medium-confidence issue"),
        ("solid-design",        "5319e7", "SOLID / design-pattern smell"),
        ("async-threading",     "0052cc", "Async/await or threading anti-pattern"),
        ("exception-resources", "1d76db", "Exception handling or resource management issue"),
        ("scan-summary",        "006b75", "Top-level scan run summary"),
    ]

    def __init__(
        self,
        max_files: int = 10,
        beam_width: int = 3,
        min_final_score: float = 0.55,
    ):
        self.max_files = max_files
        self.beam_width = beam_width
        self.min_final_score = min_final_score

    # ── LLM ───────────────────────────────────

    def call_llm(self, prompt: str) -> str:
        result = subprocess.run(
            ["claude", "-p", prompt],
            capture_output=True, text=True, timeout=300,
        )
        if result.returncode != 0:
            raise RuntimeError(f"claude CLI error:\n{result.stderr[:500]}")
        return result.stdout.strip()

    def parse_json(self, text: str) -> dict:
        start = text.find("{")
        end   = text.rfind("}") + 1
        if start == -1 or end <= start:
            raise ValueError(f"No JSON in LLM output:\n{text[:300]}")
        return json.loads(text[start:end])

    # ── File collection ────────────────────────

    def collect_cs_files(self, repo_root: Path) -> List[Path]:
        files = []
        for f in repo_root.rglob("*.cs"):
            if any(part in self._SKIP_DIRS for part in f.parts):
                continue
            if f.name in self._SKIP_FILENAMES:
                continue
            if any(f.name.endswith(s) for s in self._SKIP_SUFFIXES):
                continue
            files.append(f)
        files.sort(key=lambda p: p.stat().st_size, reverse=True)
        return files[: self.max_files]

    # ── ToT steps ─────────────────────────────

    def generate_thoughts(self, code: str, file_path: str) -> List[ThoughtState]:
        angles_str = "\n".join(f"{i + 1}. {a}" for i, a in enumerate(self._ANGLES))
        prompt = f"""
You are a .NET code quality analyser using Tree of Thoughts.

File: {file_path}

Generate exactly {len(self._ANGLES)} independent code-quality hypotheses, one per angle:
{angles_str}

Describe the specific smell you suspect and the evidence you need to confirm it.

Return ONLY JSON:
{{
  "thoughts": [
    {{"hypothesis": "...", "evidence_needed": ["...", "..."]}}
  ]
}}

C# source:
{code}
"""
        data = self.parse_json(self.call_llm(prompt))
        return [
            ThoughtState(
                id=str(uuid.uuid4()),
                hypothesis=t["hypothesis"],
                evidence_needed=t.get("evidence_needed", []),
                depth=0,
                angle_index=i,
            )
            for i, t in enumerate(data["thoughts"])
        ]

    def state_value_score(self, state: ThoughtState, code: str, file_path: str) -> ThoughtState:
        prompt = f"""
You are scoring a code-quality finding for a .NET file.

File: {file_path}

Score how serious and well-supported this finding is (state_value 0.0–1.0).

Criteria:
- Is the smell actually present in the code?
- How severe is the impact (correctness > reliability > performance > maintainability)?
- Is there concrete, citable evidence?
- Specific enough for a developer to fix?

Return ONLY JSON:
{{
  "state_value": 0.0,
  "evidence_found": ["exact method names / line snippets that confirm the smell"],
  "weaknesses": ["reasons this could be a false positive"],
  "next_steps": ["concrete C# refactoring steps"]
}}

Hypothesis: {state.hypothesis}
Evidence needed: {state.evidence_needed}

C# source:
{code}
"""
        data = self.parse_json(self.call_llm(prompt))
        state.state_value  = float(data.get("state_value", 0.0))
        state.evidence_found = data.get("evidence_found", [])
        state.weaknesses     = data.get("weaknesses", [])
        state.next_steps     = data.get("next_steps", [])
        return state

    def vote_branches(self, states: List[ThoughtState], code: str, file_path: str) -> List[ThoughtState]:
        payload = [
            {"id": s.id, "hypothesis": s.hypothesis,
             "state_value": s.state_value, "evidence_found": s.evidence_found}
            for s in states
        ]
        prompt = f"""
You are voting between code-quality findings for a .NET file.

File: {file_path}

Rank findings by severity and confidence (vote_score 0.0–1.0).

Rules:
- Prefer concrete, citable evidence.
- Penalise vague or generic claims.
- Correctness/reliability outranks style.

Return ONLY JSON:
{{
  "votes": [{{"id": "...", "vote_score": 0.0, "reason": "..."}}]
}}

Findings:
{json.dumps(payload, indent=2)}

C# source:
{code}
"""
        data = self.parse_json(self.call_llm(prompt))
        vote_map = {v["id"]: float(v.get("vote_score", 0.0)) for v in data["votes"]}
        for s in states:
            s.vote_score = vote_map.get(s.id, 0.0)
        return states

    def self_reflect(self, state: ThoughtState, code: str, file_path: str) -> ThoughtState:
        prompt = f"""
You are the self-reflection stage of a .NET code scanner.

File: {file_path}

Challenge this finding aggressively:
- Evidence real or cherry-picked?
- Could this be intentional / a framework requirement?
- Simpler explanation that makes it a non-issue?
- Should it be rejected as a false positive?

Return ONLY JSON (reflection_score 0.0–1.0; higher = more confident issue is real):
{{
  "reflection_score": 0.0,
  "additional_weaknesses": ["..."],
  "rejected": false,
  "rejected_reason": null
}}

Hypothesis: {state.hypothesis}
Evidence found: {state.evidence_found}
Current weaknesses: {state.weaknesses}

C# source:
{code}
"""
        data = self.parse_json(self.call_llm(prompt))
        state.reflection_score = float(data.get("reflection_score", 0.0))
        state.weaknesses.extend(data.get("additional_weaknesses", []))
        state.rejected       = bool(data.get("rejected", False))
        state.rejected_reason = data.get("rejected_reason")
        return state

    def compute_final_score(self, state: ThoughtState) -> ThoughtState:
        state.final_score = (
            0.45 * state.state_value
            + 0.35 * state.vote_score
            + 0.20 * state.reflection_score
        )
        if state.rejected:
            state.final_score = 0.0
        return state

    # ── Per-file scan ──────────────────────────

    def scan_file(self, file_path: Path, repo_root: Path) -> FileResult:
        rel = str(file_path.relative_to(repo_root))
        print(f"  [{rel}]")

        code = file_path.read_text(encoding="utf-8", errors="replace")
        if len(code) > self._MAX_CODE_CHARS:
            code = code[: self._MAX_CODE_CHARS] + "\n\n[... file truncated ...]"

        print("    Generating thoughts …")
        thoughts = self.generate_thoughts(code, rel)

        for i, t in enumerate(thoughts):
            print(f"    Scoring branch {i + 1}/{len(thoughts)} …")
            thoughts[i] = self.state_value_score(t, code, rel)

        print("    Voting …")
        thoughts = self.vote_branches(thoughts, code, rel)

        for i, t in enumerate(thoughts):
            thoughts[i] = self.compute_final_score(t)

        top = sorted(thoughts, key=lambda s: s.final_score, reverse=True)[: self.beam_width]

        for i, t in enumerate(top):
            if t.final_score >= self.min_final_score:
                print(f"    Reflecting on finding {i + 1} …")
                top[i] = self.self_reflect(t, code, rel)
                top[i] = self.compute_final_score(top[i])

        confirmed = [t for t in top if not t.rejected and t.final_score >= self.min_final_score]

        return FileResult(
            path=rel,
            issues=[
                {
                    "hypothesis":    t.hypothesis,
                    "final_score":   round(t.final_score, 3),
                    "angle_index":   t.angle_index,
                    "evidence_found": t.evidence_found,
                    "next_steps":    t.next_steps,
                }
                for t in confirmed
            ],
            top_hypotheses=confirmed,
            summary=f"{len(confirmed)} confirmed issue(s)",
        )

    # ── Final report ───────────────────────────

    def generate_report(
        self, results: List[FileResult], target_repo_url: str, scan_time: str
    ) -> str:
        all_issues = []
        for r in results:
            for issue in r.issues:
                all_issues.append({"file": r.path, **issue})

        prompt = f"""
Write a concise, actionable .NET code quality report in Markdown.

Structure:

# .NET Code Quality Report

## Scan Summary
(repo, date, files scanned, total findings, overall risk)

## Critical Issues  (score >= 0.75)
...

## Moderate Issues  (score 0.55–0.74)
...

## Per-File Breakdown
(one subsection per file; quote exact evidence)

## Recommended Refactoring Priority
(top-5 ordered fixes with the specific C# pattern to apply)

Rules:
- Quote exact method names or snippets.
- Suggest concrete C# patterns (e.g. "replace async void with async Task").
- Note rejected false positives briefly.
- Under 1 500 words.

Repo: {target_repo_url}
Scan date: {scan_time}

Issues (JSON):
{json.dumps(all_issues, indent=2)}
"""
        return self.call_llm(prompt)

    # ── GitHub Issues ──────────────────────────

    def setup_labels(self, issues_repo: str):
        for name, color, desc in self._LABELS:
            subprocess.run(
                ["gh", "label", "create", name,
                 "--color", color, "--description", desc,
                 "--repo", issues_repo, "--force"],
                capture_output=True,
            )

    def publish_as_issues(
        self,
        results: List[FileResult],
        issues_repo: str,
        target_repo_url: str,
        scan_time: str,
        report_md: str,
    ) -> str:
        print("\nSetting up labels …")
        self.setup_labels(issues_repo)

        detail_urls: List[tuple] = []   # (file_path, short_hyp, url)

        for result in results:
            for issue in result.issues:
                score       = issue["final_score"]
                severity    = "critical" if score >= 0.75 else "moderate"
                angle_label = self._ANGLE_LABELS[issue["angle_index"]]

                evidence_md = "\n".join(f"- {e}" for e in issue["evidence_found"]) or "_No specific evidence quoted._"
                steps_md    = "\n".join(f"- {s}" for s in issue["next_steps"])     or "_No steps provided._"

                body = f"""## Finding

**File:** `{result.path}`
**Score:** `{score}` ({severity})
**Category:** {self._ANGLES[issue['angle_index']]}

## Hypothesis

{issue['hypothesis']}

## Evidence Found

{evidence_md}

## Recommended Next Steps

{steps_md}

---
_Scan `{scan_time}` · Target: {target_repo_url}_
"""
                title = f"[{severity.upper()}] {result.path}: {issue['hypothesis'][:72]}"

                proc = subprocess.run(
                    ["gh", "issue", "create",
                     "--repo",  issues_repo,
                     "--title", title,
                     "--body",  body,
                     "--label", f"dotnet-scan,{severity},{angle_label}"],
                    capture_output=True, text=True, check=True,
                )
                url = proc.stdout.strip()
                detail_urls.append((result.path, issue["hypothesis"][:70], url))
                print(f"    Issue → {url}")

        # Summary issue (created last so it can link all detail issues)
        if detail_urls:
            table_rows = "\n".join(
                f"| `{path}` | {hyp} | {url} |"
                for path, hyp, url in detail_urls
            )
            findings_table = (
                "| File | Finding | Issue |\n"
                "|------|---------|-------|\n"
                + table_rows
            )
        else:
            findings_table = "_No findings above the score threshold._"

        summary_body = f"""## .NET Code Quality Scan — Summary

| | |
|---|---|
| **Target repo** | {target_repo_url} |
| **Scan time** | `{scan_time}` |
| **Files scanned** | {len(results)} |
| **Confirmed findings** | {len(detail_urls)} |

## All Findings

{findings_table}

## Full Report

<details>
<summary>Expand Markdown report</summary>

{report_md}

</details>

---
_Generated by [tot-engine](https://github.com/702nethunter/tot-engine) — Tree of Thoughts .NET Scanner_
"""

        proc = subprocess.run(
            ["gh", "issue", "create",
             "--repo",  issues_repo,
             "--title", f"[Scan Summary] {target_repo_url.rstrip('/').split('/')[-1]} @ {scan_time}",
             "--body",  summary_body,
             "--label", "dotnet-scan,scan-summary"],
            capture_output=True, text=True, check=True,
        )
        summary_url = proc.stdout.strip()
        print(f"\nSummary issue → {summary_url}")
        return summary_url

    # ── Git helpers ────────────────────────────

    def git(self, args: List[str], cwd: str, check: bool = True) -> subprocess.CompletedProcess:
        result = subprocess.run(
            ["git"] + args, cwd=cwd, capture_output=True, text=True,
        )
        if check and result.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} failed:\n{result.stderr[:500]}")
        return result

    # ── Main ───────────────────────────────────

    def run(
        self,
        target_repo_url: str,
        issues_repo: str,
        no_publish: bool,
    ):
        scan_time = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

        with tempfile.TemporaryDirectory(prefix="dotnet_scanner_") as work_dir:
            target_dir = os.path.join(work_dir, "target_repo")
            print(f"Cloning {target_repo_url} …")
            self.git(["clone", "--depth=1", target_repo_url, target_dir], cwd=work_dir)

            cs_files = self.collect_cs_files(Path(target_dir))
            if not cs_files:
                print("No .cs files found (after skipping generated/boilerplate files).")
                return

            print(f"\nScanning {len(cs_files)} .cs file(s) (max={self.max_files}) …\n")

            results: List[FileResult] = []
            for f in cs_files:
                try:
                    results.append(self.scan_file(f, Path(target_dir)))
                except Exception as exc:
                    print(f"  ERROR on {f.name}: {exc}")

            print("\nGenerating final report …")
            report_md = self.generate_report(results, target_repo_url, scan_time)

            print("\n" + "=" * 70)
            print(report_md)
            print("=" * 70)

            if no_publish:
                print("\n[--no-publish] Skipping GitHub Issues.")
            else:
                self.publish_as_issues(
                    results=results,
                    issues_repo=issues_repo,
                    target_repo_url=target_repo_url,
                    scan_time=scan_time,
                    report_md=report_md,
                )


# ─────────────────────────────────────────────────────────────
# CLI
# ─────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description=".NET code quality scanner — Tree of Thoughts + Claude CLI",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--target-repo", required=True,
        help="GitHub URL of the .NET repo to scan",
    )
    parser.add_argument(
        "--issues-repo", default="702nethunter/tot-engine",
        help="GitHub repo (owner/name) where findings are posted as Issues",
    )
    parser.add_argument(
        "--max-files", type=int, default=10,
        help="Max .cs files to scan (largest-first)",
    )
    parser.add_argument(
        "--beam-width", type=int, default=3,
        help="Top findings kept per file",
    )
    parser.add_argument(
        "--min-score", type=float, default=0.55,
        help="Minimum final score to include a finding",
    )
    parser.add_argument(
        "--no-publish", action="store_true",
        help="Print report only; skip GitHub Issues",
    )

    args = parser.parse_args()
    scanner = DotNetCodeScanner(
        max_files=args.max_files,
        beam_width=args.beam_width,
        min_final_score=args.min_score,
    )
    scanner.run(
        target_repo_url=args.target_repo,
        issues_repo=args.issues_repo,
        no_publish=args.no_publish,
    )


if __name__ == "__main__":
    main()

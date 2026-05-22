import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import textwrap
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

import requests


APP_DIR = Path(__file__).resolve().parent
DATA_DIR = APP_DIR / "data"
REPORT_DIR = DATA_DIR / "reports"
PATCH_DIR = DATA_DIR / "patches"
PROMPT_DIR = APP_DIR / "prompts"
CONFIG_FILE = APP_DIR / "hyperparams.json"
LEARNING_FILE = DATA_DIR / "learning_memory.jsonl"
SNAPSHOT_FILE = DATA_DIR / "issues_snapshot.json"

DEFAULT_GITHUB_QUERY = 'is:issue is:open ("bounty" OR "bug bounty" OR "reward")'

FSM_STATES = ("UNDERSTAND", "COLLECT", "TRY_FIXES", "DONE")

DEFAULT_CONFIG: Dict[str, Any] = {
    "budget_control": {
        "strategy": "FULL-TRACK",
        "max_cost_limit_per_issue_usd": 2.0,
        "max_cycles_per_bug": 30,
        "force_temperature_to_one_on_reasoning_models": True,
    },
    "repetition_handling": {
        "duplicate_action_prevention": "RESTRICT",
        "max_repeated_commands_allowed": 2,
        "action_cooldown_turns": 5,
    },
    "compaction_pipeline": {
        "enable_micro_compaction": True,
        "tool_output_char_limit": 3000,
        "summarize_history_every_n_turns": 10,
    },
    "fault_localization": {
        "max_candidate_files": 5,
        "file_scan_char_limit": 20000,
        "window_lines": 100,
        "max_context_chars": 90000,
    },
    "verification_strategy": {
        "run_linter_before_commit": True,
        "require_reproduction_test_pass": True,
        "sast_check_tool": "CodeQL",
    },
}

KNOWLEDGE_BASE = """
[SPECIAL BOUNTY KNOWLEDGE]
1. Polar.sh / Svix webhook:
   - Prefer the standard header: webhook-signature.
   - Signature payload format must be: msg_id.timestamp.payload.
   - Do not invent legacy headers such as x-polar-signature unless the target repo already requires them.
2. Ethers v6 WebSocketProvider:
   - Do not forward raw listener arguments directly to users.
   - Decode event data with the ABI and return named fields when possible.
3. Production patch hygiene:
   - Remove debug console.log / print statements unless they are part of the project's logging policy.
   - Match the existing style and public API of the project.
   - Keep patches minimal and easy to review.
"""

GLOBAL_RULES = """
[GLOBAL RULES LEARNED FROM PREVIOUS FAILED PRS]
1. Never leave hallucinated garbage text at the beginning of a file.
2. Validate syntax before reporting that a patch is ready.
3. Avoid broad rewrites when a small focused fix solves the issue.
4. Read the local file context before suggesting a patch.
5. Record failures and reviewer feedback in learning_memory.jsonl.
"""


@dataclass
class BountyIssue:
    source: str
    repo: str
    number: int
    title: str
    body: str
    url: str
    labels: List[str]
    state: str = "open"


@dataclass
class IssueAnalysis:
    issue_url: str
    repo: str
    number: int
    title: str
    priority: str
    action: str
    confidence: float
    reason: str
    risks: List[str]
    next_steps: List[str]
    related_learning: List[str]


def ensure_dirs() -> None:
    for path in (DATA_DIR, REPORT_DIR, PATCH_DIR, PROMPT_DIR):
        path.mkdir(parents=True, exist_ok=True)


def load_config(path: Optional[Path] = None) -> Dict[str, Any]:
    config_path = path or CONFIG_FILE
    if not config_path.exists():
        return DEFAULT_CONFIG
    loaded = json.loads(config_path.read_text(encoding="utf-8"))
    return deep_merge(DEFAULT_CONFIG, loaded)


def deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    merged: Dict[str, Any] = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def load_system_prompt() -> str:
    prompt_path = PROMPT_DIR / "system_prompt_bounty_hunter.j2"
    if not prompt_path.exists():
        return ""
    return prompt_path.read_text(encoding="utf-8")


def github_headers() -> Dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "bounty-assistant/1.0",
    }
    token = os.getenv("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def github_get(url: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    response = requests.get(url, headers=github_headers(), params=params, timeout=30)
    response.raise_for_status()
    return response.json()


def search_github_issues(query: str, limit: int) -> List[BountyIssue]:
    issues: List[BountyIssue] = []
    per_page = min(100, max(1, limit))
    data = github_get(
        "https://api.github.com/search/issues",
        {"q": query, "sort": "updated", "order": "desc", "per_page": per_page},
    )
    for item in data.get("items", [])[:limit]:
        if "pull_request" in item:
            continue
        repo = repo_from_issue_url(item.get("repository_url", ""))
        issues.append(issue_from_github_item(item, repo))
    return issues


def fetch_repo_issues(repo: str, limit: int, labels: Optional[str]) -> List[BountyIssue]:
    params: Dict[str, Any] = {
        "state": "open",
        "sort": "updated",
        "direction": "desc",
        "per_page": min(100, max(1, limit)),
    }
    if labels:
        params["labels"] = labels
    data = github_get(f"https://api.github.com/repos/{repo}/issues", params)
    issues: List[BountyIssue] = []
    for item in data[:limit]:
        if "pull_request" in item:
            continue
        issues.append(issue_from_github_item(item, repo))
    return issues


def repo_from_issue_url(repository_url: str) -> str:
    marker = "/repos/"
    if marker not in repository_url:
        return ""
    return repository_url.split(marker, 1)[1]


def issue_from_github_item(item: Dict[str, Any], repo: str) -> BountyIssue:
    labels = [label.get("name", "") for label in item.get("labels", [])]
    return BountyIssue(
        source="github",
        repo=repo,
        number=int(item.get("number", 0)),
        title=item.get("title") or "",
        body=item.get("body") or "",
        url=item.get("html_url") or "",
        labels=[label for label in labels if label],
        state=item.get("state") or "open",
    )


def load_reddit_notes(paths: Iterable[Path]) -> str:
    chunks: List[str] = []
    for path in paths:
        if not path.exists() or not path.is_file():
            continue
        if path.suffix.lower() == ".json":
            chunks.append(json.dumps(json.loads(path.read_text(encoding="utf-8")), ensure_ascii=False)[:12000])
        else:
            chunks.append(path.read_text(encoding="utf-8")[:12000])
    return "\n\n".join(chunks).strip()


def load_learning_tail(max_lines: int = 40) -> List[str]:
    if not LEARNING_FILE.exists():
        return []
    lines = LEARNING_FILE.read_text(encoding="utf-8").splitlines()
    return lines[-max_lines:]


def ai_complete(prompt: str, preferred: str = "auto") -> str:
    if preferred in ("auto", "gemini") and os.getenv("GEMINI_API_KEY"):
        try:
            return ask_gemini(prompt)
        except Exception as exc:
            print(f"[ai] Gemini failed, falling back if possible: {exc}", file=sys.stderr)
            if preferred == "gemini":
                raise
    if preferred in ("auto", "openai") and os.getenv("OPENAI_API_KEY"):
        try:
            return ask_openai(prompt)
        except Exception as exc:
            print(f"[ai] OpenAI failed: {exc}", file=sys.stderr)
            if preferred == "openai":
                raise
    raise RuntimeError("No working AI provider. Set GEMINI_API_KEY or OPENAI_API_KEY.")


def ask_gemini(prompt: str) -> str:
    from google import genai

    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    model = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
    response = client.models.generate_content(model=model, contents=prompt)
    return (response.text or "").strip()


def ask_openai(prompt: str) -> str:
    from openai import OpenAI

    client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])
    model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
    response = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": "Return concise, valid JSON when JSON is requested."},
            {"role": "user", "content": prompt},
        ],
        temperature=0.2,
    )
    return (response.choices[0].message.content or "").strip()


def analyze_issue(
    issue: BountyIssue,
    reddit_notes: str,
    learning_tail: List[str],
    ai_provider: str,
    config: Dict[str, Any],
) -> IssueAnalysis:
    tool_budget = int(config["compaction_pipeline"]["tool_output_char_limit"])
    max_cycles = int(config["budget_control"]["max_cycles_per_bug"])
    prompt = f"""
You are a lawful open-source bounty triage assistant. Analyze only public GitHub issues
or repositories the user is allowed to contribute to. Do not propose exploitation,
credential theft, persistence, stealth, or attacks against third-party systems.

Return only JSON with this schema:
{{
  "priority": "skip|low|medium|high",
  "action": "skip|research|fix_now|wait_for_maintainer",
  "confidence": 0.0,
  "reason": "short reason",
  "risks": ["risk"],
  "next_steps": ["step"],
  "related_learning": ["lesson"]
}}

Operational state machine:
- UNDERSTAND: understand the issue and form a hypothesis.
- COLLECT: collect bounded file/function context.
- TRY_FIXES: generate minimal patch and verify syntax/tests.
- DONE: write report, learning memory, and optional patch artifact.

Runtime limits:
- Max cycles per issue: {max_cycles}
- Tool output character budget: {tool_budget}

{KNOWLEDGE_BASE}
{GLOBAL_RULES}

Recent learning memory:
{chr(10).join(learning_tail[-20:])}

Reddit notes / previous work:
{reddit_notes[:8000]}

GitHub issue:
Repo: {issue.repo}
Number: {issue.number}
Title: {issue.title}
Labels: {", ".join(issue.labels)}
URL: {issue.url}
Body:
{issue.body[:12000]}
"""
    raw = ai_complete(prompt, ai_provider)
    data = parse_json_object(raw)
    return IssueAnalysis(
        issue_url=issue.url,
        repo=issue.repo,
        number=issue.number,
        title=issue.title,
        priority=str(data.get("priority", "medium")),
        action=str(data.get("action", "research")),
        confidence=float(data.get("confidence", 0.5)),
        reason=str(data.get("reason", "")),
        risks=listify(data.get("risks")),
        next_steps=listify(data.get("next_steps")),
        related_learning=listify(data.get("related_learning")),
    )


def parse_json_object(text: str) -> Dict[str, Any]:
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
        if not match:
            raise
        return json.loads(match.group(0))


def listify(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item) for item in value]
    return [str(value)]


def collect_repo_context(repo_path: Path, issue: BountyIssue, config: Dict[str, Any]) -> str:
    if not repo_path.exists():
        raise FileNotFoundError(repo_path)

    fl_config = config["fault_localization"]
    max_files = int(fl_config["max_candidate_files"])
    max_bytes = int(fl_config["max_context_chars"])
    window_lines = int(fl_config["window_lines"])
    scan_char_limit = int(fl_config["file_scan_char_limit"])
    keywords = extract_keywords(issue.title + " " + issue.body)
    ranked_files = rank_repo_files(repo_path, keywords, max_files, scan_char_limit)
    chunks: List[str] = []
    total = 0
    for score, path, line_hits in ranked_files:
        windows = render_ranked_windows(repo_path, path, line_hits, window_lines)
        block = (
            f"\n--- CANDIDATE FILE: {path.relative_to(repo_path)} ---\n"
            f"fault_score: {score}\n"
            f"reasoning_hint: matched issue keywords {', '.join(keywords[:8])}\n"
            f"{windows}\n"
        )
        total += len(block.encode("utf-8"))
        if total > max_bytes:
            break
        chunks.append(block)
    return "\n".join(chunks)


def rank_repo_files(
    repo_path: Path,
    keywords: List[str],
    max_files: int,
    scan_char_limit: int,
) -> List[tuple[int, Path, List[int]]]:
    allowed_suffixes = {
        ".py", ".js", ".jsx", ".ts", ".tsx", ".go", ".rs", ".java", ".kt", ".rb",
        ".php", ".cs", ".c", ".cc", ".cpp", ".h", ".hpp", ".sol", ".md", ".json",
        ".yaml", ".yml", ".toml",
    }
    ignored = {".git", "node_modules", "vendor", "dist", "build", ".next", ".venv", "__pycache__"}
    candidates: List[tuple[int, Path, List[int]]] = []
    for path in repo_path.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in allowed_suffixes:
            continue
        if any(part in ignored for part in path.parts):
            continue
        rel = path.relative_to(repo_path)
        try:
            content = path.read_text(encoding="utf-8", errors="replace")[:scan_char_limit]
        except OSError:
            continue
        rel_text = str(rel).lower()
        lines = content.splitlines()
        score = 0
        line_hits: List[int] = []
        for keyword in keywords:
            if keyword in rel_text:
                score += 8
            for index, line in enumerate(lines, 1):
                if keyword in line.lower():
                    score += 1
                    if len(line_hits) < 12:
                        line_hits.append(index)
        if score > 0:
            candidates.append((score, path, sorted(set(line_hits))))

    if candidates:
        return sorted(candidates, key=lambda item: item[0], reverse=True)[:max_files]

    fallback: List[tuple[int, Path, List[int]]] = []
    for path in repo_path.rglob("*"):
        if path.is_file() and path.suffix.lower() in allowed_suffixes and not any(part in ignored for part in path.parts):
            fallback.append((0, path, [1]))
        if len(fallback) >= max_files:
            break
    return fallback


def render_ranked_windows(repo_path: Path, path: Path, line_hits: List[int], window_lines: int) -> str:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return f"ERROR_READING_FILE: {exc}"
    if not lines:
        return "EMPTY_FILE"

    centers = line_hits[:3] or [1]
    rendered: List[str] = []
    seen_ranges: set[tuple[int, int]] = set()
    half = max(1, window_lines // 2)
    for center in centers:
        start = max(1, center - half)
        end = min(len(lines), start + window_lines - 1)
        start = max(1, end - window_lines + 1)
        span = (start, end)
        if span in seen_ranges:
            continue
        seen_ranges.add(span)
        rendered.append(f"@@ window {path.relative_to(repo_path)}:{start}-{end} @@")
        for line_number in range(start, end + 1):
            rendered.append(f"{line_number:>5}: {lines[line_number - 1]}")
    return "\n".join(rendered)


def extract_keywords(text: str) -> List[str]:
    words = re.findall(r"[A-Za-z][A-Za-z0-9_-]{3,}", text.lower())
    stop = {
        "issue", "bug", "bounty", "error", "with", "from", "this", "that", "when",
        "should", "could", "would", "there", "their", "have", "into", "using",
    }
    unique: List[str] = []
    for word in words:
        if word not in stop and word not in unique:
            unique.append(word)
    return unique[:16]


def generate_patch(
    issue: BountyIssue,
    repo_path: Path,
    reddit_notes: str,
    ai_provider: str,
    config: Dict[str, Any],
) -> Path:
    context = collect_repo_context(repo_path, issue, config)
    system_prompt = load_system_prompt()
    prompt = f"""
You are preparing a lawful open-source bug-fix patch for a local repository.
Return only a unified diff. Do not wrap it in Markdown fences. Keep the patch minimal.
If there is not enough context, return a short text starting with NEED_MORE_CONTEXT:

System prompt policy:
{system_prompt[:5000]}

{KNOWLEDGE_BASE}
{GLOBAL_RULES}

FSM workflow:
1. UNDERSTAND: explain the likely bug internally.
2. COLLECT: use the bounded candidate file windows below.
3. TRY_FIXES: create the smallest unified diff.
4. DONE: stop after returning the diff.

Verification requirements:
- Prefer adding or updating a reproduction test when the existing project structure makes that clear.
- Do not touch secrets, generated files, lock files, or unrelated formatting.

Issue:
Repo: {issue.repo}
Number: {issue.number}
Title: {issue.title}
URL: {issue.url}
Body:
{issue.body[:10000]}

Reddit notes / previous work:
{reddit_notes[:6000]}

Local repo context:
{context}
"""
    diff = ai_complete(prompt, ai_provider).strip()
    diff = re.sub(r"^```(?:diff)?\s*", "", diff)
    diff = re.sub(r"\s*```$", "", diff).strip()
    patch_path = PATCH_DIR / f"{safe_name(issue.repo)}-{issue.number}.patch"
    patch_path.write_text(diff + "\n", encoding="utf-8")
    return patch_path


def maybe_apply_patch(repo_path: Path, patch_path: Path) -> None:
    subprocess.run(["git", "apply", "--check", str(patch_path)], cwd=repo_path, check=True)
    subprocess.run(["git", "apply", str(patch_path)], cwd=repo_path, check=True)


def safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", value).strip("-") or "issue"


def save_snapshot(issues: List[BountyIssue]) -> None:
    SNAPSHOT_FILE.write_text(
        json.dumps([asdict(issue) for issue in issues], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def append_learning(analyses: List[IssueAnalysis]) -> None:
    with LEARNING_FILE.open("a", encoding="utf-8") as handle:
        for analysis in analyses:
            row = asdict(analysis)
            row["created_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def write_report(analyses: List[IssueAnalysis]) -> Path:
    now = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    path = REPORT_DIR / f"bounty-report-{now}.md"
    lines = [
        "# Bounty Battlefield Report",
        "",
        f"Generated: {dt.datetime.now().isoformat(timespec='seconds')}",
        "",
        "## Recommended Queue",
        "",
    ]
    priority_rank = {"high": 0, "medium": 1, "low": 2, "skip": 3}
    sorted_items = sorted(analyses, key=lambda item: (priority_rank.get(item.priority, 9), -item.confidence))
    for item in sorted_items:
        lines.extend(
            [
                f"### {item.priority.upper()} / {item.action}: {item.repo}#{item.number}",
                "",
                f"- Title: {item.title}",
                f"- URL: {item.issue_url}",
                f"- Confidence: {item.confidence:.2f}",
                f"- Reason: {item.reason}",
                f"- Risks: {', '.join(item.risks) if item.risks else 'None noted'}",
                "- Next steps:",
            ]
        )
        for step in item.next_steps or ["Research the issue manually before coding."]:
            lines.append(f"  - {step}")
        if item.related_learning:
            lines.append("- Learning:")
            for lesson in item.related_learning:
                lines.append(f"  - {lesson}")
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Triage public GitHub bounty issues and create local learning reports.")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--query", default=None, help="GitHub search query for public issues.")
    source.add_argument("--repo", default=None, help="GitHub repo in owner/name format.")
    parser.add_argument("--labels", default=None, help="Comma-separated labels when using --repo.")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--ai", choices=["auto", "gemini", "openai"], default="auto")
    parser.add_argument("--config", default="hyperparams.json", help="Path to runtime hyperparameter JSON.")
    parser.add_argument("--reddit-notes", nargs="*", default=["data/reddit_notes.md", "data/reddit_export.json"])
    parser.add_argument("--repo-path", default=None, help="Local authorized repo path for optional patch generation.")
    parser.add_argument("--patch-issue", type=int, default=None, help="Issue number to generate a patch for.")
    parser.add_argument("--apply-patch", action="store_true", help="Apply the generated patch after git apply --check passes.")
    return parser.parse_args()


def main() -> int:
    ensure_dirs()
    args = parse_args()
    config = load_config((APP_DIR / args.config).resolve() if args.config else CONFIG_FILE)
    reddit_paths = [APP_DIR / path for path in args.reddit_notes]
    reddit_notes = load_reddit_notes(reddit_paths)
    learning_tail = load_learning_tail()

    if args.repo:
        issues = fetch_repo_issues(args.repo, args.limit, args.labels)
    else:
        issues = search_github_issues(args.query or DEFAULT_GITHUB_QUERY, args.limit)

    save_snapshot(issues)
    if not issues:
        print("No open issues found.")
        return 0

    analyses: List[IssueAnalysis] = []
    for issue in issues:
        print(f"[triage] {issue.repo}#{issue.number}: {issue.title}")
        analyses.append(analyze_issue(issue, reddit_notes, learning_tail, args.ai, config))

    append_learning(analyses)
    report_path = write_report(analyses)
    print(f"[report] {report_path}")

    if args.repo_path and args.patch_issue is not None:
        target = next((issue for issue in issues if issue.number == args.patch_issue), None)
        if not target:
            raise SystemExit(f"Issue #{args.patch_issue} was not in the fetched issue set.")
        patch_path = generate_patch(target, Path(args.repo_path).resolve(), reddit_notes, args.ai, config)
        print(f"[patch] {patch_path}")
        if args.apply_patch:
            maybe_apply_patch(Path(args.repo_path).resolve(), patch_path)
            print("[patch] applied")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

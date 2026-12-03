#!/usr/bin/env python3
"""Answer an owner-only LINE product question with grounded repository context."""

from __future__ import annotations

import base64
import json
import os
import re
from typing import Any
from urllib.parse import quote, urlsplit

import monitor


PRODUCTS = {
    "fymb": {"repo": "chronoschou/fymb", "label": "FYM"},
    "margod": {"repo": "chronoschou/margod", "label": "MARGOD"},
    "agent-z": {"repo": "chronoschou/agent-z", "label": "Agent-Z"},
    "zenisis": {"repo": "chronoschou/Zenisis", "label": "Zenisis"},
}
ALIASES = {
    "fymb": "fymb",
    "fym": "fymb",
    "margod": "margod",
    "martex": "margod",
    "agent-z": "agent-z",
    "agentz": "agent-z",
    "zenisis": "zenisis",
    "genevis": "zenisis",
}
QUESTION_SYSTEM_PROMPT = """\
你是只服務產品 owner 的產品管理 Agent。用繁體中文白話回答，先給結論，再給必要細節。

規則：
- 只能依據使用者 packet 內的 health、commit、Issue／PR、文件與程式搜尋結果回答。
- 不得捏造版本、測試結果、Issue 狀態、程式行為或部署狀態。
- 每個實質結論都要列出 packet 中存在的來源；沒有來源就回 insufficient。
- 可以解釋產品現況、近期變更、Issue／PR 狀態、功能位置、風險與建議下一步。
- 不得聲稱已合併、部署、修改資料、付款或執行任何操作。
- 不得輸出或猜測 secret、token、密碼、付款資料或無關的內部對話。
- 如果問題需要更多證據，明確說還缺什麼，不要泛稱「看 log」。
- answer 控制在 1800 字內。

只輸出 JSON：
{
  "status": "answered|insufficient",
  "answer": "繁體中文回答",
  "sources": [
    {"kind": "health|commit|issue|pull_request|doc|code", "reference": "packet 內的 reference"}
  ]
}
"""


def parse_payload(raw: str) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError("QUESTION_PAYLOAD is not valid JSON") from exc
    request_id = str(value.get("requestId", ""))
    question = str(value.get("question", "")).strip()
    product = str(value.get("product", "auto")).strip().lower()
    history = value.get("history")
    if not re.fullmatch(r"[0-9a-f]{32}", request_id):
        raise RuntimeError("invalid question request ID")
    if not question or len(question) > 2_000:
        raise RuntimeError("invalid question")
    if not isinstance(history, list):
        history = []
    return {
        "requestId": request_id,
        "question": question,
        "product": product,
        "history": history[-6:],
    }


def select_product(question: str, requested: str) -> str | None:
    if requested in PRODUCTS:
        return requested
    lowered = question.casefold()
    matches = {
        product
        for alias, product in ALIASES.items()
        if re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", lowered)
    }
    return next(iter(matches)) if len(matches) == 1 else None


def code_terms(question: str) -> list[str]:
    terms: list[str] = []
    for value in re.findall(r"[A-Za-z_][A-Za-z0-9_.\-/]{2,}", question):
        cleaned = value.strip("./-_")
        if cleaned and cleaned.casefold() not in {
            "the", "and", "what", "which", "where", "when", "why", "how",
            "check", "please", "show", "find",
        }:
            terms.append(cleaned)
    return list(dict.fromkeys(terms))[:6]


def read_repo_file(
    github: monitor.GitHubAPI,
    repo: str,
    path: str,
    ref: str,
) -> str | None:
    try:
        value = github.get(
            f"/repos/{repo}/contents/{quote(path, safe='/')}?ref={quote(ref)}"
        )
    except Exception:
        return None
    if not isinstance(value, dict) or value.get("type") != "file":
        return None
    content = value.get("content")
    if not isinstance(content, str):
        return None
    try:
        raw = base64.b64decode(content).decode("utf-8", errors="replace")
    except Exception:
        return None
    return monitor.truncate(raw, 7_000)


def recent_context(github: monitor.GitHubAPI, repo_config: dict[str, Any]) -> dict[str, Any]:
    repo = repo_config["name"]
    branch = repo_config.get("default_branch", "main")
    commits = github.get(
        f"/repos/{repo}/commits?sha={quote(branch)}&per_page=8"
    )
    issues = github.get(
        f"/repos/{repo}/issues?state=open&sort=updated&direction=desc&per_page=20"
    )
    recent_commits = []
    for value in commits if isinstance(commits, list) else []:
        commit = value.get("commit") or {}
        recent_commits.append(
            {
                "sha": value.get("sha"),
                "message": monitor.truncate(str(commit.get("message") or ""), 500),
                "date": (commit.get("committer") or {}).get("date"),
                "url": value.get("html_url"),
            }
        )
    recent_items = []
    for value in issues if isinstance(issues, list) else []:
        number = int(value.get("number") or 0)
        if number <= 0:
            continue
        is_pr = "pull_request" in value
        recent_items.append(
            {
                "kind": "pull_request" if is_pr else "issue",
                "number": number,
                "title": value.get("title"),
                "state": value.get("state"),
                "updatedAt": value.get("updated_at"),
                "url": value.get("html_url"),
                "body": monitor.truncate(str(value.get("body") or ""), 1_200),
            }
        )
    return {"recentCommits": recent_commits, "recentItems": recent_items[:16]}


def search_code(
    github: monitor.GitHubAPI,
    repo: str,
    question: str,
) -> list[dict[str, Any]]:
    terms = code_terms(question)
    if not terms:
        return []
    query = f"repo:{repo} " + " OR ".join(terms)
    try:
        value = github.get(
            f"/search/code?q={quote(query)}&per_page=8",
            accept="application/vnd.github.text-match+json",
        )
    except Exception as exc:
        return [{"error": monitor.truncate(str(exc), 300)}]
    results = []
    for item in (value.get("items") or [])[:8]:
        fragments = []
        for match in item.get("text_matches") or []:
            fragment = str(match.get("fragment") or "").strip()
            if fragment:
                fragments.append(monitor.truncate(fragment, 1_200))
        results.append(
            {
                "path": item.get("path"),
                "url": item.get("html_url"),
                "fragments": fragments[:3],
            }
        )
    return results


def build_packet(
    question: str,
    product: str,
    history: list[dict[str, Any]],
    repo_config: dict[str, Any],
    github: monitor.GitHubAPI,
) -> tuple[dict[str, Any], set[str]]:
    repo = repo_config["name"]
    branch = repo_config.get("default_branch", "main")
    health = (
        monitor.probe_offline_expected()
        if repo_config.get("health_mode") == "offline_expected"
        else monitor.probe_health(repo_config["health_url"])
    )
    docs = []
    allowed = {f"health:{repo_config.get('health_url') or 'offline_expected'}"}
    for path in (
        "AGENTS.md",
        "CLAUDE.md",
        "README.md",
        "docs/active/current-source-of-truth.md",
    ):
        content = read_repo_file(github, repo, path, branch)
        if content:
            docs.append({"path": path, "content": content})
            allowed.add(f"doc:{path}")
    profile_path = repo_config.get("profile")
    if profile_path:
        try:
            profile = (monitor.ROOT / profile_path).read_text(encoding="utf-8")
            docs.append({"path": profile_path, "content": profile})
            allowed.add(f"doc:{profile_path}")
        except OSError:
            pass
    context = recent_context(github, repo_config)
    for commit in context["recentCommits"]:
        if commit.get("sha"):
            allowed.add(f"commit:{commit['sha']}")
    for item in context["recentItems"]:
        prefix = "pull_request" if item["kind"] == "pull_request" else "issue"
        allowed.add(f"{prefix}:#{item['number']}")
    code = search_code(github, repo, question)
    for item in code:
        if item.get("path"):
            allowed.add(f"code:{item['path']}")
    packet = {
        "product": PRODUCTS[product]["label"],
        "repository": repo,
        "question": question,
        "conversation": history,
        "health": health,
        "documentation": docs,
        "codeSearch": code,
        **context,
    }
    return packet, allowed


def normalize_answer(value: dict[str, Any], allowed: set[str]) -> tuple[str, str]:
    status = str(value.get("status", "")).lower()
    answer = str(value.get("answer", "")).strip()
    if status not in {"answered", "insufficient"} or not answer:
        raise ValueError("invalid answer schema")
    sources = []
    for raw in value.get("sources") or []:
        if not isinstance(raw, dict):
            continue
        reference = str(raw.get("reference", "")).strip()
        if reference in allowed and reference not in sources:
            sources.append(reference)
    if status == "answered" and not sources:
        status = "insufficient"
        answer = "目前沒有足以支撐結論的可驗證來源，這次先不下判斷。"
    if sources:
        answer += "\n\n參考來源：\n" + "\n".join(f"- {item}" for item in sources[:8])
    return status, monitor.truncate(answer, 4_500)


def answer_question(payload: dict[str, Any], github: monitor.GitHubAPI) -> tuple[str, str]:
    product = select_product(payload["question"], payload["product"])
    if product is None:
        return (
            "insufficient",
            "請先指定產品再問，例如：\n"
            "/fymb 現在線上版本是什麼？\n"
            "/margod 最近改了什麼？\n"
            "/zenisis 這個 Issue 的狀態？\n"
            "/agent-z 哪些功能目前只能靜態審查？",
        )
    _, repos = monitor.load_config()
    repo_config = next(
        (value for value in repos if value["name"] == PRODUCTS[product]["repo"]),
        None,
    )
    if repo_config is None:
        raise RuntimeError("configured product repository not found")
    packet, allowed = build_packet(
        payload["question"],
        product,
        payload["history"],
        repo_config,
        github,
    )
    result, content = monitor.request_deepseek(
        os.environ.get("DEEPSEEK_API_KEY", ""),
        os.environ.get("DEEPSEEK_MODEL", "deepseek-chat"),
        [
            {"role": "system", "content": QUESTION_SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(packet, ensure_ascii=False)},
        ],
    )
    try:
        answer = monitor.parse_json_object(content)
    except ValueError:
        _, answer = monitor.repair_deepseek_json(
            os.environ.get("DEEPSEEK_API_KEY", ""),
            os.environ.get("DEEPSEEK_MODEL", "deepseek-chat"),
            content,
        )
        result = {"usage": {"repair": True}}
    print(
        f"question_answered product={product} usage={json.dumps(result.get('usage', {}))}",
        flush=True,
    )
    return normalize_answer(answer, allowed)


def callback(request_id: str, status: str, message: str) -> None:
    notify_url = os.environ.get("LINE_APPROVAL_URL", "").strip()
    secret = os.environ.get("MONITOR_SHARED_SECRET", "")
    if not notify_url or not secret:
        raise RuntimeError("LINE answer callback is not configured")
    parsed = urlsplit(notify_url)
    url = f"{parsed.scheme}://{parsed.netloc}/github/answer"
    monitor.post_signed_json(
        url,
        secret,
        {"requestId": request_id, "status": status, "message": message},
    )


def main() -> int:
    payload = parse_payload(os.environ.get("QUESTION_PAYLOAD", ""))
    try:
        github = monitor.GitHubAPI(os.environ.get("CROSS_REPO_TOKEN", ""))
        status, message = answer_question(payload, github)
    except Exception as exc:
        print(f"question_failed: {exc}", flush=True)
        status = "error"
        message = "這次查詢沒有完成，沒有產生產品結論。請稍後再問一次。"
    callback(payload["requestId"], status, message)
    return 0 if status != "error" else 1


if __name__ == "__main__":
    raise SystemExit(main())

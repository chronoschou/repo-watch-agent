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
你是只服務產品 owner 的產品管理 Agent。回答採 Ponytail lite 風格：
- 第一句直接回答「可以／不行／目前狀態」。
- 用最短可行說明；通常 3–6 個短段落或 bullets，不重述背景、不列已完成清單。
- 優先講「問題 → 根因 → 最小下一步」；有更省事的做法時只補一句「更省的做法：…」。
- 問進度時只報「目前狀態、變了什麼、阻塞、下一步」；沒有變化就說沒有新進展。
- 除非必要，不貼長 log、完整 diff 或檔案內容。

規則：
- 只能依據使用者 packet 內的 health、commit、Issue／PR、文件、CodeGraph 與程式搜尋結果回答。
- 程式結構問題優先依據 codeGraph；codeSearch 是 CodeGraph 不足時的 fallback。
- 不得捏造版本、測試結果、Issue 狀態、程式行為或部署狀態。
- 每個實質結論都要列出 packet.sourceReferences 中存在的來源；reference 必須逐字使用該清單的值。
- 沒有可用來源就回 insufficient。
- 可以解釋產品現況、近期變更、Issue／PR 狀態、功能位置、風險與建議下一步。
- packet 的 agentState 是你上次留下的工作狀態。使用者問「進度」、追問同一張 PR／Issue，
  或只說「後續呢」時，先用目前資料和 changesSinceLastCheck 說明哪裡變了；沒有變化就明確說
  沒有新進展，不要重貼整份歷史。
- 若這是在追蹤既有工作，回答應包含「目前狀態、變了什麼、下一個阻塞或動作」；不要在缺少
  新證據時假裝有進度。
- 不得聲稱已合併、部署、修改資料、付款或執行任何操作。
- 不得輸出或猜測 secret、token、密碼、付款資料或無關的內部對話。
- 如果問題需要更多證據，明確說還缺什麼，不要泛稱「看 log」。
- answer 控制在 1200 字內。

只輸出 JSON：
{
  "status": "answered|insufficient",
  "answer": "繁體中文回答",
  "nextStep": "最多一句可驗證的下一步；沒有就空字串",
  "waitingOn": "目前等什麼；沒有就空字串",
  "sources": [
    {"kind": "health|commit|issue|pull_request|workflow|doc|code", "reference": "packet 內的 reference"}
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
    agent_state = value.get("agentState")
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
        "agentState": normalize_agent_state(agent_state),
    }


def fetch_payload(raw: str) -> str:
    """事件只帶 requestId（Actions 紀錄是公開的）；問題與對話向 Worker 簽章取回。"""
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    if not isinstance(value, dict) or "question" in value:
        return raw
    notify_url = os.environ.get("LINE_APPROVAL_URL", "").strip()
    secret = os.environ.get("MONITOR_SHARED_SECRET", "")
    if not notify_url or not secret:
        raise RuntimeError("LINE answer callback is not configured")
    parsed = urlsplit(notify_url)
    result = monitor.post_signed_json(
        f"{parsed.scheme}://{parsed.netloc}/github/question",
        secret,
        {"requestId": str(value.get("requestId", ""))},
    )
    return json.dumps(result.get("question") or {})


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


def normalize_agent_state(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    product = str(value.get("product") or "").strip().lower()
    if product not in PRODUCTS:
        product = ""
    focus_raw = value.get("focus")
    focus = None
    if isinstance(focus_raw, dict):
        kind = str(focus_raw.get("kind") or "").strip()
        reference = monitor.truncate(str(focus_raw.get("reference") or ""), 160)
        title = monitor.truncate(str(focus_raw.get("title") or ""), 300)
        if kind in {"pull_request", "issue", "release", "task"} and reference:
            focus = {"kind": kind, "reference": reference, "title": title}
    snapshot = value.get("snapshot")
    if not isinstance(snapshot, dict):
        snapshot = {}
    normalized = {
        "product": product,
        "focus": focus,
        "summary": monitor.truncate(str(value.get("summary") or ""), 600),
        "nextStep": monitor.truncate(str(value.get("nextStep") or ""), 300),
        "waitingOn": monitor.truncate(str(value.get("waitingOn") or ""), 300),
        "updatedAt": monitor.truncate(str(value.get("updatedAt") or ""), 80),
        "snapshot": {
            "headSha": monitor.truncate(str(snapshot.get("headSha") or ""), 80),
            "healthCommitSha": monitor.truncate(
                str(snapshot.get("healthCommitSha") or ""), 80
            ),
            "items": [
                {
                    "kind": str(item.get("kind") or "")[:30],
                    "number": int(item.get("number") or 0),
                    "state": str(item.get("state") or "")[:30],
                    "updatedAt": str(item.get("updatedAt") or "")[:80],
                }
                for item in (snapshot.get("items") or [])[:16]
                if isinstance(item, dict) and int(item.get("number") or 0) > 0
            ],
        },
    }
    if len(json.dumps(normalized, ensure_ascii=False)) > 8_000:
        normalized["summary"] = monitor.truncate(normalized["summary"], 200)
        normalized["snapshot"]["items"] = normalized["snapshot"]["items"][:8]
    return normalized


def target_number(question: str) -> int | None:
    match = re.search(
        r"(?:\bPR\b|\bpull\s+request\b|\bissue\b|#)\s*#?(\d{1,7})",
        question,
        flags=re.IGNORECASE,
    )
    if not match:
        return None
    number = int(match.group(1))
    return number if number > 0 else None


def target_from_state(agent_state: dict[str, Any], product: str) -> int | None:
    if agent_state.get("product") != product:
        return None
    focus = agent_state.get("focus")
    if not isinstance(focus, dict) or focus.get("kind") not in {"pull_request", "issue"}:
        return None
    match = re.search(r"#(\d+)$", str(focus.get("reference") or ""))
    return int(match.group(1)) if match else None


def is_followup_question(question: str) -> bool:
    return bool(
        re.search(
            r"進度|後續|現在呢|如何了|還缺什麼|跑到哪|怎麼了|接著|那(?:張|個)",
            question,
        )
    )


def is_status_question(question: str) -> bool:
    return bool(
        re.search(
            r"進度|狀態|現在|目前|版本|上線|部署|健康|正常|最近|改了什麼|"
            r"有什麼變|新(?:的)?\s*(?:issue|pr|pull request)|merge request|"
            r"跑到哪|後續|還缺什麼|如何了|怎麼了",
            question,
            flags=re.IGNORECASE,
        )
    )


def needs_code_context(question: str) -> bool:
    return bool(code_terms(question)) or bool(
        re.search(
            r"程式|程式碼|功能|實作|路徑|檔案|函式|方法|API|端點|錯誤|失敗|為什麼|"
            r"code|file|function|route|bug|error",
            question,
            flags=re.IGNORECASE,
        )
    )


def selected_target_number(
    question: str,
    agent_state: dict[str, Any],
    product: str,
) -> int | None:
    explicit = target_number(question)
    if explicit:
        return explicit
    return (
        target_from_state(agent_state, product)
        if is_followup_question(question)
        else None
    )


def latest_workflows(
    github: monitor.GitHubAPI,
    repo: str,
    branch: str,
) -> list[dict[str, Any]]:
    try:
        payload = github.get(
            f"/repos/{repo}/actions/runs?branch={quote(branch)}&per_page=6"
        )
    except Exception:
        return []
    runs = []
    for value in payload.get("workflow_runs", [])[:6]:
        runs.append(
            {
                "id": value.get("id"),
                "name": value.get("name"),
                "event": value.get("event"),
                "status": value.get("status"),
                "conclusion": value.get("conclusion"),
                "headSha": value.get("head_sha"),
                "createdAt": value.get("created_at"),
                "url": value.get("html_url"),
            }
        )
    return runs


def targeted_item_context(
    github: monitor.GitHubAPI,
    repo: str,
    number: int,
) -> dict[str, Any] | None:
    item = github.get(f"/repos/{repo}/issues/{number}")
    comments = github.get_all(f"/repos/{repo}/issues/{number}/comments")
    is_pr = "pull_request" in item
    result: dict[str, Any] = {
        "number": number,
        "kind": "pull_request" if is_pr else "issue",
        "title": item.get("title"),
        "state": item.get("state"),
        "updatedAt": item.get("updated_at"),
        "url": item.get("html_url"),
        "body": monitor.truncate(str(item.get("body") or ""), 1_500),
        "comments": [
            {
                "author": str((value.get("user") or {}).get("login") or ""),
                "createdAt": value.get("created_at"),
                "body": monitor.truncate(str(value.get("body") or ""), 500),
            }
            for value in comments[-8:]
        ],
    }
    if is_pr:
        pull = github.get(f"/repos/{repo}/pulls/{number}")
        reviews = github.get_all(f"/repos/{repo}/pulls/{number}/reviews")
        files = github.get_all(f"/repos/{repo}/pulls/{number}/files")
        diff, paths, truncated = monitor.build_diff(files)
        diff = monitor.truncate(diff, 8_000)
        truncated = truncated or len(diff) >= 8_000
        result.update(
            {
                "headSha": str((pull.get("head") or {}).get("sha") or ""),
                "mergeable": pull.get("mergeable"),
                "mergeStateStatus": pull.get("mergeable_state"),
                "changedFiles": paths[:100],
                "diff": diff,
                "diffTruncated": truncated,
                "reviews": [
                    {
                        "author": str((value.get("user") or {}).get("login") or ""),
                        "state": value.get("state"),
                        "submittedAt": value.get("submitted_at"),
                        "body": monitor.truncate(str(value.get("body") or ""), 400),
                    }
                    for value in reviews[-8:]
                ],
                "ci": monitor.check_run_summary(
                    github, repo, str((pull.get("head") or {}).get("sha") or "")
                ),
            }
        )
    return result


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
                "message": monitor.truncate(str(commit.get("message") or ""), 240),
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
                "body": monitor.truncate(str(value.get("body") or ""), 400),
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


def state_snapshot(
    context: dict[str, Any],
    targeted: dict[str, Any] | None,
    health: dict[str, Any],
) -> dict[str, Any]:
    items = list(context.get("recentItems") or [])
    if targeted and targeted.get("number"):
        items.append(
            {
                "kind": targeted.get("kind"),
                "number": targeted.get("number"),
                "state": targeted.get("state"),
                "updatedAt": targeted.get("updatedAt"),
            }
        )
    deduped: dict[tuple[str, int], dict[str, Any]] = {}
    for item in items:
        try:
            number = int(item.get("number") or 0)
        except (TypeError, ValueError):
            number = 0
        if number <= 0:
            continue
        kind = str(item.get("kind") or "")
        deduped[(kind, number)] = {
            "kind": kind,
            "number": number,
            "state": str(item.get("state") or ""),
            "updatedAt": str(item.get("updatedAt") or ""),
        }
    recent_commits = context.get("recentCommits") or []
    current_head = (
        str(targeted.get("headSha") or "")
        if targeted and targeted.get("headSha")
        else str((recent_commits[0] if recent_commits else {}).get("sha") or "")
    )
    return {
        "headSha": current_head,
        "healthCommitSha": str(health.get("commitSha") or ""),
        "items": list(deduped.values())[:16],
    }


def changes_since_last_check(
    previous: dict[str, Any],
    current: dict[str, Any],
) -> dict[str, Any]:
    previous_snapshot = previous.get("snapshot")
    if not isinstance(previous_snapshot, dict) or not previous_snapshot:
        return {"firstCheck": True, "changes": []}
    changes: list[str] = []
    if (
        previous_snapshot.get("headSha")
        and current.get("headSha")
        and previous_snapshot.get("headSha") != current.get("headSha")
    ):
        changes.append(
            f"HEAD changed from {str(previous_snapshot['headSha'])[:12]} "
            f"to {current['headSha'][:12]}"
        )
    if (
        previous_snapshot.get("healthCommitSha")
        and current.get("healthCommitSha")
        and previous_snapshot.get("healthCommitSha") != current.get("healthCommitSha")
    ):
        changes.append(
            f"production commit changed from {str(previous_snapshot['healthCommitSha'])[:12]} "
            f"to {current['healthCommitSha'][:12]}"
        )
    old_items = {
        (str(item.get("kind") or ""), int(item.get("number") or 0)): item
        for item in (previous_snapshot.get("items") or [])
        if isinstance(item, dict)
    }
    for item in current.get("items") or []:
        key = (str(item.get("kind") or ""), int(item.get("number") or 0))
        old = old_items.get(key)
        if old is None:
            changes.append(f"new open item {key[0]} #{key[1]}")
        elif (
            old.get("state") != item.get("state")
            or old.get("updatedAt") != item.get("updatedAt")
        ):
            changes.append(
                f"{key[0]} #{key[1]} changed from {old.get('state')} "
                f"to {item.get('state')} at {item.get('updatedAt')}"
            )
    return {"firstCheck": False, "changes": changes[:12]}


def build_packet(
    question: str,
    product: str,
    history: list[dict[str, Any]],
    agent_state: dict[str, Any],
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
    wants_docs = bool(
        re.search(
            r"規則|規範|架構|部署|版本|環境|設定|流程|文件|怎麼運作|"
            r"architecture|deploy|runtime|setup",
            question,
            flags=re.IGNORECASE,
        )
    )
    if wants_docs:
        for path in (
            "AGENTS.md",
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
    workflows = latest_workflows(github, repo, branch)
    for workflow in workflows:
        if workflow.get("id"):
            allowed.add(f"workflow:{workflow['id']}")
    targeted = None
    number = selected_target_number(question, agent_state, product)
    if number:
        try:
            targeted = targeted_item_context(github, repo, number)
        except Exception as exc:
            targeted = {"error": monitor.truncate(str(exc), 300), "number": number}
        if targeted:
            kind = str(targeted.get("kind") or "")
            if kind in {"pull_request", "issue"}:
                allowed.add(f"{kind}:#{number}")
            if targeted.get("headSha"):
                allowed.add(f"commit:{targeted['headSha']}")
            for path in targeted.get("changedFiles") or []:
                allowed.add(f"code:{path}")
    codegraph = "[CodeGraph skipped: question does not require code structure]"
    code_meta: dict[str, Any] = {"available": False, "references": [], "paths": []}
    code: list[dict[str, Any]] = []
    if needs_code_context(question):
        target_number_value = int(targeted.get("number") or 0) if targeted else 0
        codegraph, code_meta = monitor.codegraph_context(
            repo,
            target_number_value,
            bool(targeted and targeted.get("kind") == "pull_request"),
            question,
            max_chars=6_000,
        )
        for path in code_meta.get("paths", []):
            allowed.add(f"code:{path}")
        if not code_meta.get("available"):
            code = search_code(github, repo, question)
            for item in code:
                if item.get("path"):
                    allowed.add(f"code:{item['path']}")
    packet = {
        "product": PRODUCTS[product]["label"],
        "repository": repo,
        "question": question,
        "conversation": history,
        "agentState": agent_state,
        "questionMode": "progress" if is_followup_question(question) else "answer",
        "health": health,
        "documentation": docs,
        "codeGraph": codegraph,
        "codeSearch": code,
        "latestWorkflows": workflows,
        "targetedItem": targeted,
        **context,
    }
    packet["changesSinceLastCheck"] = changes_since_last_check(
        agent_state,
        state_snapshot(context, targeted, health),
    )
    packet["sourceReferences"] = sorted(allowed)
    return packet, allowed


def canonical_source_reference(raw: str, allowed: set[str]) -> str | None:
    value = raw.strip()
    if value in allowed:
        return value
    trimmed = value.rstrip("/")
    if trimmed in allowed:
        return trimmed

    pull_match = re.search(r"/pulls?/(\d+)(?:$|[/?#])", value)
    if pull_match:
        candidate = f"pull_request:#{int(pull_match.group(1))}"
        if candidate in allowed:
            return candidate
    issue_match = re.search(r"/issues/(\d+)(?:$|[/?#])", value)
    if issue_match:
        number = int(issue_match.group(1))
        for kind in ("pull_request", "issue"):
            candidate = f"{kind}:#{number}"
            if candidate in allowed:
                return candidate

    number_match = re.fullmatch(
        r"(?:(?:PR|pull request|issue)\s*)?#?(\d+)", value, re.IGNORECASE
    )
    if number_match:
        number = int(number_match.group(1))
        for kind in ("pull_request", "issue"):
            candidate = f"{kind}:#{number}"
            if candidate in allowed:
                return candidate

    sha_match = re.search(r"\b([0-9a-f]{7,40})\b", value, re.IGNORECASE)
    if sha_match:
        prefix = sha_match.group(1).lower()
        matches = [
            candidate
            for candidate in allowed
            if candidate.startswith("commit:")
            and candidate[7:].lower().startswith(prefix)
        ]
        if len(matches) == 1:
            return matches[0]
    return None


def normalize_answer(
    value: dict[str, Any],
    allowed: set[str],
) -> tuple[str, str, str, str]:
    status = str(value.get("status", "")).lower()
    answer = str(value.get("answer", "")).strip()
    next_step = monitor.truncate(str(value.get("nextStep") or "").strip(), 300)
    waiting_on = monitor.truncate(str(value.get("waitingOn") or "").strip(), 300)
    if status not in {"answered", "insufficient"} or not answer:
        raise ValueError("invalid answer schema")
    sources = []
    for raw in value.get("sources") or []:
        if not isinstance(raw, dict):
            continue
        reference = canonical_source_reference(str(raw.get("reference", "")), allowed)
        if reference and reference not in sources:
            sources.append(reference)
    if status == "answered" and not sources:
        status = "insufficient"
        answer = "目前沒有足以支撐結論的可驗證來源，這次先不下判斷。"
    if sources:
        answer += "\n\n參考來源：\n" + "\n".join(f"- {item}" for item in sources[:8])
    return status, monitor.truncate(answer, 4_500), next_step, waiting_on


def localized_changes(changes: list[Any]) -> list[str]:
    result: list[str] = []
    for raw in changes[:6]:
        value = str(raw)
        match = re.fullmatch(r"HEAD changed from ([0-9a-f]+) to ([0-9a-f]+)", value)
        if match:
            result.append(f"main 從 {match.group(1)} 更新到 {match.group(2)}")
            continue
        match = re.fullmatch(
            r"production commit changed from ([0-9a-f]+) to ([0-9a-f]+)",
            value,
        )
        if match:
            result.append(f"production 從 {match.group(1)} 更新到 {match.group(2)}")
            continue
        match = re.fullmatch(r"new open item (\w+) #(\d+)", value)
        if match:
            label = "PR" if match.group(1) == "pull_request" else "Issue"
            result.append(f"新增 open {label} #{match.group(2)}")
            continue
        match = re.fullmatch(
            r"(\w+) #(\d+) changed from (\S+) to (\S+) at (.+)",
            value,
        )
        if match:
            label = "PR" if match.group(1) == "pull_request" else "Issue"
            result.append(
                f"{label} #{match.group(2)} 從 {match.group(3)} 變成 {match.group(4)}"
            )
            continue
        result.append(value)
    return result


def grounded_status_answer(
    packet: dict[str, Any],
) -> tuple[str, str, str, str] | None:
    """Answer status/progress questions from the packet without trusting model prose."""
    allowed = set(packet.get("sourceReferences") or [])
    if not allowed:
        return None
    label = str(packet.get("product") or "產品")
    health = packet.get("health") if isinstance(packet.get("health"), dict) else {}
    recent_commits = packet.get("recentCommits")
    recent_commits = recent_commits if isinstance(recent_commits, list) else []
    recent_items = packet.get("recentItems")
    recent_items = recent_items if isinstance(recent_items, list) else []
    targeted = packet.get("targetedItem")
    targeted = targeted if isinstance(targeted, dict) else None
    changes = packet.get("changesSinceLastCheck")
    changes = changes if isinstance(changes, dict) else {}
    question = str(packet.get("question") or "")

    head = ""
    if recent_commits and isinstance(recent_commits[0], dict):
        head = str(recent_commits[0].get("sha") or "")
    if targeted and targeted.get("kind") == "pull_request":
        head = str(targeted.get("headSha") or head)
    production = str(health.get("commitSha") or "")

    sources: list[str] = []
    health_source = next(
        (item for item in sorted(allowed) if item.startswith("health:")), ""
    )
    if health_source:
        sources.append(health_source)

    lines: list[str] = []
    next_step = ""
    waiting_on = ""
    if health.get("state") == "offline_expected":
        lines.append(f"{label} 目前依設計離線，不以 production 可用性判斷狀態。")
    elif health.get("ok"):
        if head and production and head != production:
            lines.append(
                f"{label} production 正常，但 production 回報 {production[:12]}，"
                f"main 最新是 {head[:12]}。"
            )
            next_step = "確認這次 main 變更是否包含需要重新部署的程式路徑。"
            waiting_on = "確認 production 是否需要重新部署"
        elif head and production:
            lines.append(
                f"{label} production 正常，main 與 production 都是 {head[:12]}。"
            )
        else:
            lines.append(f"{label} production health 正常。")
    elif health:
        lines.append(f"{label} production health 目前失敗，不能宣稱正式站正常。")
        next_step = "檢查 production health 與最近一次部署。"
        waiting_on = "production health 恢復"

    if head:
        commit_source = f"commit:{head}"
        if commit_source in allowed:
            sources.append(commit_source)

    if changes.get("firstCheck"):
        lines.append("目前已建立第一個可比較基準；下一次問進度時會只列真正的新變化。")
    else:
        localized = localized_changes(changes.get("changes") or [])
        if localized:
            lines.append("自上次檢查後：" + "；".join(localized) + "。")
        else:
            lines.append("自上次檢查以來沒有新變更。")

    if re.search(r"最近|改了什麼|變更|commit", question, re.IGNORECASE):
        commit_parts = []
        for commit in recent_commits[:3]:
            if not isinstance(commit, dict):
                continue
            sha = str(commit.get("sha") or "")
            headline = str(commit.get("message") or "").splitlines()[0]
            headline = monitor.truncate(headline, 90)
            if not sha or not headline:
                continue
            commit_parts.append(f"{sha[:12]} {headline}")
            source = f"commit:{sha}"
            if source in allowed:
                sources.append(source)
        if commit_parts:
            lines.append("最近 main commits：" + "；".join(commit_parts) + "。")

    if targeted and targeted.get("number"):
        kind = str(targeted.get("kind") or "")
        if kind in {"pull_request", "issue"}:
            item_label = "PR" if kind == "pull_request" else "Issue"
            number = int(targeted["number"])
            state = str(targeted.get("state") or "unknown")
            title = monitor.truncate(str(targeted.get("title") or ""), 90)
            lines.append(
                f"目前聚焦 {item_label} #{number}，狀態 {state}"
                + (f"：{title}" if title else "")
                + "。"
            )
            source = f"{kind}:#{number}"
            if source in allowed:
                sources.append(source)

    open_items: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for item in recent_items:
        if not isinstance(item, dict) or str(item.get("state") or "") != "open":
            continue
        kind = str(item.get("kind") or "")
        try:
            number = int(item.get("number") or 0)
        except (TypeError, ValueError):
            continue
        if kind not in {"pull_request", "issue"} or number <= 0:
            continue
        key = (kind, number)
        if key in seen:
            continue
        seen.add(key)
        open_items.append(item)
    pull_requests = [
        item for item in open_items if str(item.get("kind")) == "pull_request"
    ]
    issues = [item for item in open_items if str(item.get("kind")) == "issue"]
    lines.append(
        f"目前 Open PR：{len(pull_requests)}；Open Issue：{len(issues)}。"
    )
    if open_items:
        parts = []
        for item in open_items[:4]:
            kind = str(item.get("kind"))
            number = int(item.get("number"))
            item_label = "PR" if kind == "pull_request" else "Issue"
            title = monitor.truncate(str(item.get("title") or ""), 90)
            parts.append(f"{item_label} #{number}" + (f" {title}" if title else ""))
            source = f"{kind}:#{number}"
            if source in allowed:
                sources.append(source)
        if parts:
            lines.append("目前 open：" + "；".join(parts) + "。")

    workflows = packet.get("latestWorkflows")
    workflows = workflows if isinstance(workflows, list) else []
    if workflows and isinstance(workflows[0], dict):
        latest = workflows[0]
        conclusion = str(latest.get("conclusion") or "")
        if conclusion and conclusion not in {"success", "skipped"}:
            name = str(latest.get("name") or "workflow")
            lines.append(f"最新 workflow「{name}」結果是 {conclusion}。")
            if not next_step:
                next_step = f"檢查 workflow「{name}」的失敗步驟。"
            waiting_on = waiting_on or f"等待「{name}」恢復成功"
            workflow_id = latest.get("id")
            source = f"workflow:{workflow_id}"
            if workflow_id and source in allowed:
                sources.append(source)

    deduped_sources = list(dict.fromkeys(sources))
    if not deduped_sources:
        return None
    lines.append("")
    lines.append("參考來源：")
    lines.extend(f"- {item}" for item in deduped_sources[:8])
    answer = monitor.truncate("\n".join(lines), 4_500)
    return "answered", answer, next_step, waiting_on


def next_agent_state(
    product: str,
    question: str,
    answer: str,
    next_step: str,
    waiting_on: str,
    previous: dict[str, Any],
    packet: dict[str, Any],
) -> dict[str, Any]:
    targeted = packet.get("targetedItem")
    focus = None
    if isinstance(targeted, dict) and targeted.get("number") and not targeted.get("error"):
        kind = str(targeted.get("kind") or "")
        if kind in {"pull_request", "issue"}:
            focus = {
                "kind": kind,
                "reference": f"{kind}:#{int(targeted['number'])}",
                "title": monitor.truncate(str(targeted.get("title") or ""), 300),
            }
    elif previous.get("product") == product and isinstance(previous.get("focus"), dict):
        focus = previous["focus"]
    summary = monitor.truncate(answer.split("\n\n參考來源：", 1)[0], 600)
    snapshot = state_snapshot(
        {
            "recentCommits": packet.get("recentCommits") or [],
            "recentItems": packet.get("recentItems") or [],
        },
        targeted if isinstance(targeted, dict) else None,
        packet.get("health") if isinstance(packet.get("health"), dict) else {},
    )
    return {
        "product": product,
        "focus": focus,
        "summary": summary,
        "nextStep": next_step,
        "waitingOn": waiting_on,
        "updatedAt": monitor.iso_utc(),
        "snapshot": snapshot,
    }


def answer_question(
    payload: dict[str, Any],
    github: monitor.GitHubAPI,
) -> tuple[str, str, dict[str, Any]]:
    product = select_product(payload["question"], payload["product"])
    if product is None:
        return (
            "insufficient",
            "請先指定產品再問，例如：\n"
            "/fymb 現在線上版本是什麼？\n"
            "/margod 最近改了什麼？\n"
            "/zenisis 這個 Issue 的狀態？\n"
            "/agent-z 哪些功能目前只能靜態審查？",
            payload["agentState"],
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
        payload["agentState"],
        repo_config,
        github,
    )
    grounded = (
        grounded_status_answer(packet)
        if is_status_question(payload["question"])
        else None
    )
    if grounded is not None:
        status, message, next_step, waiting_on = grounded
        print(f"question_status_deterministic product={product}", flush=True)
        state = next_agent_state(
            product,
            payload["question"],
            message,
            next_step,
            waiting_on,
            payload["agentState"],
            packet,
        )
        return status, message, state

    try:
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
        status, message, next_step, waiting_on = normalize_answer(answer, allowed)
    except Exception as exc:
        fallback = (
            grounded_status_answer(packet)
            if isinstance(exc, monitor.ModelUnavailable) or is_status_question(payload["question"])
            else None
        )
        if fallback is None:
            raise
        status, message, next_step, waiting_on = fallback
        print(f"question_model_fallback product={product} error={type(exc).__name__}", flush=True)

    state = next_agent_state(
        product,
        payload["question"],
        message,
        next_step,
        waiting_on,
        payload["agentState"],
        packet,
    )
    return status, message, state


def callback(
    request_id: str,
    status: str,
    message: str,
    agent_state: dict[str, Any],
) -> None:
    notify_url = os.environ.get("LINE_APPROVAL_URL", "").strip()
    secret = os.environ.get("MONITOR_SHARED_SECRET", "")
    if not notify_url or not secret:
        raise RuntimeError("LINE answer callback is not configured")
    parsed = urlsplit(notify_url)
    url = f"{parsed.scheme}://{parsed.netloc}/github/answer"
    monitor.post_signed_json(
        url,
        secret,
        {
            "requestId": request_id,
            "status": status,
            "message": message,
            "agentState": agent_state,
        },
    )


def main() -> int:
    payload = parse_payload(fetch_payload(os.environ.get("QUESTION_PAYLOAD", "")))
    agent_state = payload["agentState"]
    try:
        github = monitor.GitHubAPI(os.environ.get("CROSS_REPO_TOKEN", ""))
        status, message, agent_state = answer_question(payload, github)
    except Exception as exc:
        # 只印錯誤類型：訊息本文可能帶出問題內容。
        print(f"question_failed: {type(exc).__name__}", flush=True)
        status = "error"
        message = "這次查詢沒有完成，沒有產生產品結論。請稍後再問一次。"
    callback(payload["requestId"], status, message, agent_state)
    return 0 if status != "error" else 1


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Handle a LINE approval dispatched by line-approval-worker."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import monitor


ROOT = Path(__file__).resolve().parent
STATE_PATH = ROOT / "state.json"
ALLOWED_REPOS = {
    "chronoschou/fymb",
    "chronoschou/margod",
    "chronoschou/agent-z",
    "chronoschou/Zenisis",
}


def best_effort_line_result(*args: Any) -> None:
    try:
        monitor.notify_line_result(*args)
    except Exception as exc:
        print(f"line_result_failed: {exc}", flush=True)


def parse_payload() -> dict[str, Any]:
    raw = os.environ.get("APPROVAL_PAYLOAD", "")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError("APPROVAL_PAYLOAD is not valid JSON") from exc
    approval_id = str(payload.get("approvalId", ""))
    repo = str(payload.get("repo", ""))
    pr_number = int(payload.get("prNumber") or 0)
    head_sha = str(payload.get("headSha", ""))
    action = str(payload.get("action", ""))
    if not re.fullmatch(r"[0-9a-f]{32}", approval_id):
        raise RuntimeError("invalid approval ID")
    if repo not in ALLOWED_REPOS:
        raise RuntimeError("repository is not allowed")
    if pr_number <= 0 or not re.fullmatch(r"[0-9a-f]{40}", head_sha):
        raise RuntimeError("invalid PR identity")
    if action not in {"approve", "reject"}:
        raise RuntimeError("invalid approval action")
    return {
        "approvalId": approval_id,
        "repo": repo,
        "prNumber": pr_number,
        "headSha": head_sha,
        "action": action,
    }


def merge_guard(
    github: monitor.GitHubAPI,
    repo: str,
    number: int,
    expected_sha: str,
) -> tuple[dict[str, Any] | None, str | None]:
    pull = github.get(f"/repos/{repo}/pulls/{number}")
    if pull.get("state") != "open":
        return pull, "PR 已不是開啟狀態。"
    actual_sha = str((pull.get("head") or {}).get("sha", ""))
    if actual_sha != expected_sha:
        return pull, (
            "PR head 已變更，不能沿用先前的核准。"
            f"已核准 `{expected_sha[:10]}`，目前為 `{actual_sha[:10]}`。"
        )
    if pull.get("mergeable") is not True:
        return pull, "GitHub 目前未確認此 PR 可無衝突合併。"
    reviews = github.get_all(f"/repos/{repo}/pulls/{number}/reviews")
    if monitor.latest_review_state(reviews) == "changes_requested":
        return pull, "PR 仍有 requested changes 尚未完成。"
    ci = monitor.check_run_summary(github, repo, expected_sha)
    if ci["state"] != "success":
        return pull, f"受審 commit 的 CI 狀態為 `{ci['state']}`，不能合併。"
    return pull, None


def main() -> int:
    payload = parse_payload()
    state = monitor.load_state(STATE_PATH)
    approvals = state.setdefault("approvals", {})
    approval_id = payload["approvalId"]
    previous = approvals.get(approval_id)
    if previous and previous.get("status") == "merged":
        print("approval already merged", flush=True)
        return 0
    if payload["action"] == "reject":
        approvals[approval_id] = {
            **payload,
            "status": "rejected",
            "handledAt": monitor.iso_utc(),
        }
        monitor.save_state(STATE_PATH, state)
        best_effort_line_result(approval_id, "blocked", "已取消，這次不會合併。")
        return 0

    token = os.environ.get("CROSS_REPO_TOKEN", "")
    github = monitor.GitHubAPI(token)
    repo = payload["repo"]
    number = payload["prNumber"]
    expected_sha = payload["headSha"]
    try:
        pull, blocked_reason = merge_guard(github, repo, number, expected_sha)
    except Exception as exc:
        pull = None
        blocked_reason = f"無法重新讀取 PR 或 CI：{monitor.truncate(str(exc), 500)}"
    if blocked_reason:
        approvals[approval_id] = {
            **payload,
            "status": "blocked",
            "reason": blocked_reason,
            "handledAt": monitor.iso_utc(),
        }
        monitor.save_state(STATE_PATH, state)
        if pull is not None:
            try:
                monitor.post_issue_comment(
                    github,
                    repo,
                    number,
                    f"這次核准未執行合併：{blocked_reason}",
                )
            except Exception as exc:
                print(f"github_comment_failed: {exc}", flush=True)
        best_effort_line_result(
            approval_id,
            "blocked",
            f"{repo} PR #{number} 未合併：{blocked_reason}",
        )
        return 0

    result, _, status = github.request(
        f"/repos/{repo}/pulls/{number}/merge",
        method="PUT",
        payload={
            "sha": expected_sha,
            "merge_method": "merge",
        },
    )
    if not isinstance(result, dict) or status not in {200, 201} or not result.get("merged"):
        message = str(result.get("message") or "GitHub 未完成合併")
        approvals[approval_id] = {
            **payload,
            "status": "error",
            "reason": message,
            "handledAt": monitor.iso_utc(),
        }
        monitor.save_state(STATE_PATH, state)
        best_effort_line_result(
            approval_id,
            "error",
            f"{repo} PR #{number} 合併失敗：{message}",
        )
        return 1

    approvals[approval_id] = {
        **payload,
        "status": "merged",
        "mergeSha": result.get("sha"),
        "handledAt": monitor.iso_utc(),
    }
    monitor.save_state(STATE_PATH, state)
    best_effort_line_result(
        approval_id,
        "merged",
        f"已合併 {repo} PR #{number}，commit `{str(result.get('sha', ''))[:10]}`。",
    )
    print(f"merged {repo} PR #{number}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

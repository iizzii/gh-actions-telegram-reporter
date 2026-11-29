#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
ACCOUNTS = ["DEVizzi", "iizzii"]
MAX_MSG_LEN = 3900


def gh_get(path: str, token: str = "") -> dict | list:
    url = f"https://api.github.com{path}"
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "gh-actions-telegram-reporter"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fmt_ist(iso_str: str) -> str:
    return datetime.fromisoformat(iso_str.replace("Z", "+00:00")).astimezone(IST).strftime("%m-%d %H:%M")


def status_icon(conclusion: str | None, status: str | None) -> str:
    if conclusion == "success":
        return "✅"
    if conclusion == "failure":
        return "❌"
    if status in ("in_progress", "queued"):
        return "⏳"
    return "⚪"


def collect_account_report(account: str, gh_token: str, hours: int = 24) -> list[str]:
    cutoff = datetime.now(IST) - timedelta(hours=hours)
    lines = [f"<b>📦 {account}</b> (last {hours}h)"]
    repos = gh_get(f"/users/{account}/repos?per_page=100", gh_token)
    found_any = False

    for repo_obj in sorted(repos, key=lambda r: r["name"].lower()):
        repo = repo_obj["name"]
        try:
            wfs = gh_get(f"/repos/{account}/{repo}/actions/workflows", gh_token).get("workflows", [])
        except urllib.error.HTTPError:
            continue

        repo_lines = []
        for wf in wfs:
            wf_name = wf["path"].split("/")[-1]
            try:
                runs = gh_get(
                    f"/repos/{account}/{repo}/actions/workflows/{wf['id']}/runs?per_page=5",
                    gh_token,
                ).get("workflow_runs", [])
            except urllib.error.HTTPError:
                continue

            for r in runs:
                dt = datetime.fromisoformat(r["created_at"].replace("Z", "+00:00")).astimezone(IST)
                if dt < cutoff:
                    continue
                icon = status_icon(r.get("conclusion"), r.get("status"))
                start_s = fmt_ist(r["created_at"])
                end_s = fmt_ist(r["updated_at"]).split(" ")[1]
                trig = r.get("event", "")
                repo_lines.append(f"  {icon} <code>{wf_name}</code> {start_s}→{end_s} ({trig})")

        if repo_lines:
            found_any = True
            lines.append(f"\n<b>• {repo}</b>")
            lines.extend(repo_lines)

    if not found_any:
        lines.append("  <i>No workflow runs in this window.</i>")
    return lines


def send_telegram(token: str, chat_id: str, text: str) -> None:
    payload = urllib.parse.urlencode(
        {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": "true"}
    ).encode("utf-8")
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=payload, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        res = json.loads(resp.read().decode("utf-8"))
        if not res.get("ok"):
            raise RuntimeError(f"Telegram API error: {res}")


def chunk_lines(lines: list[str]) -> list[str]:
    chunks, cur = [], ""
    for line in lines:
        if len(cur) + len(line) + 1 > MAX_MSG_LEN:
            chunks.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        chunks.append(cur)
    return chunks


def main() -> None:
    tg_token = os.environ["TELEGRAM_BOT_TOKEN"].strip()
    tg_chat_id = os.environ["TELEGRAM_CHAT_ID"].strip()
    gh_token = os.environ.get("GH_PAT", "").strip()
    hours = int(os.environ.get("LOOKBACK_HOURS", "24"))

    now_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M IST")
    all_lines = [f"<b>🤖 GitHub Actions Report</b> ({now_ist})"]
    for acc in ACCOUNTS:
        all_lines.append("")
        all_lines.extend(collect_account_report(acc, gh_token, hours=hours))

    for chunk in chunk_lines(all_lines):
        send_telegram(tg_token, tg_chat_id, chunk)
    print("Report sent to Telegram.")


if __name__ == "__main__":
    main()

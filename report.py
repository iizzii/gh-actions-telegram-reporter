#!/usr/bin/env python3
"""Fetch GitHub Actions analytics for DEVizzi and iizzii and send a rich summary to Telegram."""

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


def collect_account_analytics(account: str, gh_token: str, hours: int = 24) -> list[str]:
    cutoff = datetime.now(IST) - timedelta(hours=hours)
    repos = gh_get(f"/users/{account}/repos?per_page=100", gh_token)
    total_ok = total_fail = total_other = 0
    repo_blocks: list[str] = []

    for repo_obj in sorted(repos, key=lambda r: r["name"].lower()):
        repo = repo_obj["name"]
        try:
            wfs = gh_get(f"/repos/{account}/{repo}/actions/workflows", gh_token).get("workflows", [])
        except urllib.error.HTTPError:
            continue

        r_ok = r_fail = r_other = 0
        run_lines: list[str] = []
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
                concl = r.get("conclusion")
                stat = r.get("status")
                if concl == "success":
                    r_ok += 1
                elif concl == "failure":
                    r_fail += 1
                else:
                    r_other += 1
                icon = status_icon(concl, stat)
                start_s = fmt_ist(r["created_at"])
                end_s = fmt_ist(r["updated_at"]).split(" ")[1]
                trig = r.get("event", "")
                run_lines.append(f"  {icon} <code>{wf_name}</code> {start_s}→{end_s} ({trig})")

        if run_lines:
            total_ok += r_ok
            total_fail += r_fail
            total_other += r_other
            r_tot = r_ok + r_fail + r_other
            rate = int(round((r_ok / r_tot) * 100)) if r_tot else 0
            repo_blocks.append(f"\n<b>• {repo}</b> ({r_ok}/{r_tot} ok · {rate}%)")
            repo_blocks.extend(run_lines)

    tot = total_ok + total_fail + total_other
    rate = int(round((total_ok / tot) * 100)) if tot else 0
    header = [
        f"<b>📦 {account}</b> (last {hours}h)",
        f"📊 <b>{tot}</b> runs | ✅ <b>{total_ok}</b> | ❌ <b>{total_fail}</b> | ⏳ <b>{total_other}</b> | 🎯 <b>{rate}%</b>",
    ]
    if not repo_blocks:
        header.append("  <i>No workflow runs in this window.</i>")
    return header + repo_blocks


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
    all_lines = [f"<b>🤖 GitHub Actions Daily Analytics</b>\n🕒 {now_ist}"]
    for acc in ACCOUNTS:
        all_lines.append("")
        all_lines.extend(collect_account_analytics(acc, gh_token, hours=hours))

    for chunk in chunk_lines(all_lines):
        send_telegram(tg_token, tg_chat_id, chunk)
    print("Analytics report sent to Telegram.")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Fetch GitHub Actions & YouTube/Instagram publishing analytics and send a visual report to Telegram."""

from __future__ import annotations

import base64
import io
import json
import os
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

IST = timezone(timedelta(hours=5, minutes=30))
ACCOUNTS = ["DEVizzi", "iizzii"]
MAX_MSG_LEN = 3900

# Always include tracked media-publishing repos even if GitHub Actions dropped all cron runs in 24h.
TRACKED_MEDIA_REPOS = [
    "DEVizzi/comment-civilization",
    "DEVizzi/GoeSerene",
    "DEVizzi/call-it-arena",
    "DEVizzi/poeminpixels",
    "DEVizzi/toontooncastle",
    "DEVizzi/plantgram",
    "iizzii/CyberSecurity_Channel",
    "iizzii/news246",
    "iizzii/news248",
    "iizzii/auto-recap-studio",
]


# Publishing-only workflows per repo -> target platforms (used for Image 2 audit; excludes scans/updates/dummy runs).
PUBLISHING_WORKFLOWS: dict[str, dict[str, tuple[str, ...]]] = {
    "DEVizzi/comment-civilization": {"daily_civ.yml": ("YT", "IG")},
    "DEVizzi/GoeSerene": {"post.yml": ("YT", "IG")},
    "DEVizzi/toontooncastle": {"daily_episode.yml": ("YT", "IG")},
    "DEVizzi/call-it-arena": {"post.yml": ("YT", "IG")},
    "DEVizzi/poeminpixels": {"poetry_workflow.yml": ("YT", "IG")},
    "DEVizzi/plantgram": {"post.yml": ("IG",)},
    "iizzii/auto-recap-studio": {"daily_publisher.yml": ("YT", "IG", "FB")},
    "iizzii/CyberSecurity_Channel": {
        "2_render_and_publish.yml": ("YT", "IG"),
        "6_draft_longform_documentary.yml": ("YT",),
    },
    "iizzii/news246": {"daily.yml": ("YT", "IG")},
    "iizzii/news248": {"daily.yml": ("YT", "IG")},
}


@dataclass
class PublishActionEvent:
    full_name: str
    workflow: str
    run_id: int
    ts: datetime
    end_ts: datetime
    conclusion: str  # "success" | "failure" | "timed_out" | "in_progress"
    platforms: dict[str, str]  # platform -> "ok" | "fail" | "na"
    detail: str = ""


@dataclass
class PostEvent:
    platform: str  # "youtube" | "instagram"
    ts: datetime   # UTC
    label: str = ""
    url: str = ""


@dataclass
class RunEvent:
    workflow: str
    ts: datetime
    end_ts: datetime
    conclusion: str | None
    status: str | None
    event: str
    run_id: int


@dataclass
class RepoReport:
    full_name: str
    is_media_repo: bool
    media_note: str = ""
    yt_posts: list[PostEvent] = field(default_factory=list)
    ig_posts: list[PostEvent] = field(default_factory=list)
    yt_errors: list[str] = field(default_factory=list)
    ig_errors: list[str] = field(default_factory=list)
    runs: list[RunEvent] = field(default_factory=list)
    yt_token_health: str = ""
    ig_token_health: str = ""
    token_alerts: list[str] = field(default_factory=list)


def parse_iso(iso_str: str | None) -> datetime | None:
    if not iso_str:
        return None
    s = str(iso_str).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def fmt_ist_time(dt: datetime) -> str:
    return dt.astimezone(IST).strftime("%H:%M")


def fmt_ist_short(dt: datetime) -> str:
    return dt.astimezone(IST).strftime("%m-%d %H:%M")


def gh_get(path: str, token: str = "") -> Any:
    url = f"https://api.github.com{path}"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "gh-actions-telegram-reporter",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def gh_get_json_file(full_name: str, file_path: str, token: str) -> Any | None:
    try:
        obj = gh_get(f"/repos/{full_name}/contents/{file_path}", token)
        raw = base64.b64decode(obj["content"]).decode("utf-8", errors="replace")
        return json.loads(raw)
    except Exception:
        return None


def gh_get_run_jobs(full_name: str, run_id: int, token: str) -> list[dict]:
    try:
        return gh_get(f"/repos/{full_name}/actions/runs/{run_id}/jobs?per_page=50", token).get("jobs", [])
    except Exception:
        return []


_IG_SECRET_NAMES = ("IG_ACCESS_TOKEN", "INSTAGRAM_ACCESS_TOKEN", "IG_TOKEN", "META_ACCESS_TOKEN")
_YT_SECRET_NAMES = ("YT_REFRESH_TOKEN", "YOUTUBE_REFRESH_TOKEN", "YT_GLOBAL_REFRESH_TOKEN", "YT_TOKEN", "YOUTUBE_TOKEN_JSON")
_AUTH_ERR_KEYWORDS = (
    "invalid_grant", "expired", "oauthexception", "error 190", "token",
    "unauthorized", "401", "403", "revoked", "refresh", "auth",
)


def gh_get_repo_secrets(full_name: str, token: str) -> dict[str, datetime] | None:
    """Return {secret_name: updated_at_utc} via GitHub Actions Secrets metadata API, or None if inaccessible."""
    try:
        data = gh_get(f"/repos/{full_name}/actions/secrets?per_page=100", token)
        out: dict[str, datetime] = {}
        for item in data.get("secrets", []):
            name = str(item.get("name") or "").strip()
            ts = parse_iso(item.get("updated_at"))
            if name and ts:
                out[name] = ts
        return out
    except Exception:
        return None


def _has_auth_error(errors: list[str]) -> bool:
    blob = " ".join(errors).lower()
    return any(kw in blob for kw in _AUTH_ERR_KEYWORDS)


def assess_token_health(rp: RepoReport, secrets_map: dict[str, datetime] | None, now: datetime) -> None:
    """Populate YT/IG token health badges and expiry/auth alerts on *rp*."""
    # YouTube token health
    if "no yt" in rp.media_note.lower():
        rp.yt_token_health = "⚪ N/A"
    elif _has_auth_error(rp.yt_errors):
        rp.yt_token_health = "🔴 AUTH ERR"
        rp.token_alerts.append(f"• <b>{rp.full_name}</b> (YT token): auth/refresh error detected")
    elif rp.yt_posts:
        rp.yt_token_health = "🟢 OK (live)"
    elif secrets_map is not None:
        yt_ts = next((secrets_map[k] for k in _YT_SECRET_NAMES if k in secrets_map), None)
        if yt_ts is not None:
            age_d = max(0, (now - yt_ts).days)
            rp.yt_token_health = f"🟢 OK (set {age_d}d ago)"
        else:
            rp.yt_token_health = "⚪ No secret"
    else:
        rp.yt_token_health = "🟡 Unverified"

    # Instagram token health (Meta long-lived tokens expire after 60 days)
    if _has_auth_error(rp.ig_errors):
        rp.ig_token_health = "🔴 EXPIRED/ERR"
        rp.token_alerts.append(f"• <b>{rp.full_name}</b> (IG token): auth/expired error detected")
    elif secrets_map is not None:
        ig_ts = next((secrets_map[k] for k in _IG_SECRET_NAMES if k in secrets_map), None)
        if ig_ts is not None:
            age_d = max(0, (now - ig_ts).days)
            days_left = 60 - age_d
            if rp.ig_posts:
                if days_left <= 10:
                    rp.ig_token_health = f"🟡 OK (~{max(0, days_left)}d left)"
                    rp.token_alerts.append(f"• <b>{rp.full_name}</b> (IG token): refresh soon (~{max(0, days_left)}d left)")
                else:
                    rp.ig_token_health = f"🟢 OK (~{days_left}d left)"
            else:
                if days_left <= 0:
                    rp.ig_token_health = f"🔴 EXPIRED (~{-days_left}d ago)"
                    rp.token_alerts.append(f"• <b>{rp.full_name}</b> (IG token): likely expired (~{-days_left}d past 60d)")
                elif days_left <= 10:
                    rp.ig_token_health = f"🟡 EXPIRING ({days_left}d left)"
                    rp.token_alerts.append(f"• <b>{rp.full_name}</b> (IG token): expiring in ~{days_left}d")
                else:
                    rp.ig_token_health = f"🟢 OK (~{days_left}d left)"
        elif rp.ig_posts:
            rp.ig_token_health = "🟢 OK (live)"
        else:
            rp.ig_token_health = "⚪ No secret"
    elif rp.ig_posts:
        rp.ig_token_health = "🟢 OK (live)"
    else:
        rp.ig_token_health = "🟡 Unverified"


def dedupe_posts(posts: list[PostEvent], window_sec: int = 600) -> list[PostEvent]:
    ordered = sorted(posts, key=lambda p: p.ts)
    kept: list[PostEvent] = []
    for p in ordered:
        if kept and p.url and any(k.url == p.url for k in kept):
            continue
        if kept and abs((p.ts - kept[-1].ts).total_seconds()) <= window_sec and (not p.url or not kept[-1].url):
            if p.url and not kept[-1].url:
                kept[-1] = p
            continue
        kept.append(p)
    return kept


def short_error_summary(err: str) -> str:
    low = err.lower()
    if "invalidat" in low or "expired" in low or "oauth" in low or "token" in low:
        return "Token expired/invalid"
    if "quota" in low:
        return "API quota exceeded"
    return err.strip().splitlines()[0][:48]


def extract_from_job_steps(
    full_name: str,
    runs: list[RunEvent],
    cutoff: datetime,
    token: str,
    yt_posts: list[PostEvent],
    ig_posts: list[PostEvent],
) -> None:
    """Inspect job steps on successful publishing runs for exact upload timestamps."""
    skip_words = ("token", "health", "keepalive", "check", "artifact", "qa", "preview")
    for r in runs:
        if r.conclusion != "success":
            continue
        wf_low = r.workflow.lower()
        if any(w in wf_low for w in ("test", "ci", "health", "keepalive", "token", "preview", "scan")):
            continue
        jobs = gh_get_run_jobs(full_name, r.run_id, token)
        for job in jobs:
            for step in job.get("steps", []):
                if step.get("conclusion") != "success":
                    continue
                name = step.get("name", "")
                nl = name.lower()
                if any(w in nl for w in skip_words):
                    continue
                ts = parse_iso(step.get("completed_at")) or r.end_ts
                if ts < cutoff:
                    continue
                if "youtube" in nl and ("upload" in nl or "publish" in nl):
                    yt_posts.append(PostEvent("youtube", ts, label=r.workflow))
                elif "instagram" in nl and ("upload" in nl or "publish" in nl):
                    ig_posts.append(PostEvent("instagram", ts, label=r.workflow))


def extract_media_posts(
    full_name: str,
    runs: list[RunEvent],
    cutoff: datetime,
    token: str,
) -> tuple[list[PostEvent], list[PostEvent], list[str], list[str], str]:
    yt: list[PostEvent] = []
    ig: list[PostEvent] = []
    yt_err: list[str] = []
    ig_err: list[str] = []
    note = ""

    if full_name == "DEVizzi/comment-civilization":
        ws = gh_get_json_file(full_name, "state/world_state.json", token) or {}
        valid_dates = {
            cutoff.strftime("%Y-%m-%d"),
            datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            cutoff.astimezone(IST).strftime("%Y-%m-%d"),
            datetime.now(IST).strftime("%Y-%m-%d"),
        }
        pub_runs = [r for r in runs if r.conclusion == "success" and "daily" in r.workflow.lower()]
        for item in ws.get("published_videos") or []:
            item_date = str(item.get("date") or "")
            if not isinstance(item, dict) or item_date not in valid_dates:
                continue
            # Match timestamp from a live run on the same UTC date
            post_ts = None
            for r in pub_runs:
                if r.end_ts.strftime("%Y-%m-%d") != item_date and r.ts.strftime("%Y-%m-%d") != item_date:
                    continue
                for j in gh_get_run_jobs(full_name, r.run_id, token):
                    steps = {s["name"]: s for s in j.get("steps", [])}
                    if steps.get("Commit & push updated world state", {}).get("conclusion") == "success":
                        post_ts = parse_iso(steps.get("Publish episode", {}).get("completed_at")) or r.end_ts
                        break
                if post_ts:
                    break
            if post_ts is None or post_ts < cutoff:
                continue
            day = item.get("day", "?")
            if str(item.get("youtube_id") or "").strip():
                yid = item["youtube_id"].strip()
                yt.append(PostEvent("youtube", post_ts, f"Day {day}", f"https://youtu.be/{yid}"))
            if str(item.get("instagram_id") or "").strip():
                ig.append(PostEvent("instagram", post_ts, f"Day {day}"))

    elif full_name == "DEVizzi/GoeSerene":
        st = gh_get_json_file(full_name, "publish_state.json", token) or {}
        for bucket in ("recent_reels", "long_videos"):
            for item in st.get(bucket) or []:
                ts = parse_iso(item.get("published_utc") or item.get("ts"))
                if not ts or ts < cutoff:
                    continue
                title = item.get("title") or item.get("topic") or ""
                yurl = str(item.get("youtube_short_url") or item.get("youtube_url") or "").strip()
                iurl = str(item.get("instagram_url") or "").strip()
                if yurl:
                    yt.append(PostEvent("youtube", ts, title, yurl))
                if iurl:
                    ig.append(PostEvent("instagram", ts, title, iurl))

    elif full_name == "DEVizzi/call-it-arena":
        st = gh_get_json_file(full_name, "state/posted.json", token) or {}
        for item in st.get("posts") or []:
            if item.get("dry_run"):
                continue
            ts = parse_iso(item.get("timestamp_utc"))
            if not ts or ts < cutoff:
                continue
            title = item.get("youtube_title") or item.get("format") or ""
            yid = str(item.get("youtube_video_id") or "").strip()
            yurl = str(item.get("youtube_url") or (f"https://youtu.be/{yid}" if yid else "")).strip()
            iid = str(item.get("instagram_media_id") or "").strip()
            iurl = str(item.get("instagram_url") or "").strip()
            if yurl or yid:
                yt.append(PostEvent("youtube", ts, title, yurl))
            if iurl or iid:
                ig.append(PostEvent("instagram", ts, title, iurl))
        for rec in (st.get("season_recaps") or {}).values():
            ts = parse_iso(rec.get("posted_utc"))
            if ts and ts >= cutoff and (rec.get("video_id") or rec.get("url")):
                yt.append(PostEvent("youtube", ts, rec.get("title", "Recap"), rec.get("url", "")))
        for q in st.get("retry_queue") or []:
            if q.get("platform") == "instagram":
                ig_err.append(f"Pending IG retry ({q.get('seed', '')})")

    elif full_name == "DEVizzi/poeminpixels":
        st = gh_get_json_file(full_name, "data/publish_state.json", token) or {}
        for item in (st.get("items") or {}).values():
            title = item.get("title") or item.get("content_id") or ""
            y = item.get("youtube") or {}
            if y.get("status") == "published":
                ts = parse_iso(y.get("published_at"))
                if ts and ts >= cutoff:
                    yt.append(PostEvent("youtube", ts, title, y.get("url", "")))
            elif y.get("status") == "failed":
                cts = parse_iso(item.get("created_at"))
                if cts and cts >= cutoff and y.get("last_error"):
                    yt_err.append(short_error_summary(y["last_error"]))

            g = item.get("instagram") or {}
            if g.get("status") == "published":
                ts = parse_iso(g.get("published_at"))
                if ts and ts >= cutoff:
                    ig.append(PostEvent("instagram", ts, title, g.get("permalink", "")))
            elif g.get("status") == "failed":
                cts = parse_iso(item.get("created_at"))
                if cts and cts >= cutoff and g.get("last_error"):
                    ig_err.append(short_error_summary(g["last_error"]))

    elif full_name == "DEVizzi/plantgram":
        note = "IG Photo (no YT)"
        for r in runs:
            if r.conclusion != "success":
                continue
            for j in gh_get_run_jobs(full_name, r.run_id, token):
                steps = {s["name"]: s for s in j.get("steps", [])}
                commit_step = steps.get("Commit updated history.txt", {})
                if commit_step.get("conclusion") == "success":
                    ts = parse_iso(commit_step.get("completed_at")) or r.end_ts
                    if ts >= cutoff:
                        ig.append(PostEvent("instagram", ts, "Plant photo"))

    elif full_name == "DEVizzi/toontooncastle":
        eh = gh_get_json_file(full_name, "state/episode_history.json", token) or {}
        for item in eh.get("entries") or []:
            ts = parse_iso(item.get("published_utc"))
            if not ts or ts < cutoff or not item.get("published"):
                continue
            lbl = f"S{item.get('season', 1)} R{item.get('race', item.get('day', '?'))}"
            if str(item.get("youtube_id") or "").strip():
                yt.append(PostEvent("youtube", ts, lbl, f"https://youtu.be/{item['youtube_id']}"))
            if str(item.get("instagram_id") or "").strip():
                ig.append(PostEvent("instagram", ts, lbl))
        rec = gh_get_json_file(full_name, "state/recaps.json", token) or {}
        for r in (rec.get("recaps") or {}).values():
            ts = parse_iso(r.get("posted_utc"))
            if ts and ts >= cutoff and (r.get("video_id") or r.get("url")):
                yt.append(PostEvent("youtube", ts, r.get("title", "Recap"), r.get("url", "")))

    elif full_name == "iizzii/CyberSecurity_Channel":
        ep_st = gh_get_json_file(full_name, "data/published_history.json", token) or {}
        for ep in ep_st.get("episodes") or []:
            ts = parse_iso(ep.get("published_at_utc"))
            if not ts or ts < cutoff:
                continue
            title = ep.get("title") or ep.get("episode_id") or ""
            if str(ep.get("youtube_id") or "").strip():
                yt.append(PostEvent("youtube", ts, title, ep.get("youtube_url", "")))
            if str(ep.get("instagram_media_id") or "").strip():
                ig.append(PostEvent("instagram", ts, title, ep.get("instagram_permalink", "")))
        comp_st = gh_get_json_file(full_name, "data/compilations_history.json", token) or {}
        for bucket in ("compilations", "documentaries"):
            for doc in comp_st.get(bucket) or []:
                ts = parse_iso(doc.get("published_at_utc"))
                if not ts or ts < cutoff:
                    continue
                if str(doc.get("youtube_id") or "").strip():
                    yt.append(PostEvent("youtube", ts, doc.get("title", bucket), doc.get("youtube_url", "")))
        extract_from_job_steps(full_name, runs, cutoff, token, yt, ig)

    elif full_name in ("iizzii/auto-recap-studio", "iizzii/news246", "iizzii/news248"):
        if full_name == "iizzii/news246":
            g = gh_get_json_file(full_name, "state/global.json", token) or {}
            for s in g.get("stories") or []:
                ts = parse_iso(s.get("published_at"))
                vid = str(s.get("video_id") or "").strip()
                if ts and ts >= cutoff and vid:
                    yt.append(PostEvent("youtube", ts, s.get("headline", ""), f"https://youtu.be/{vid}"))
        ph = gh_get_json_file(full_name, "published_history.json", token) or {}
        for rec in ph.get("records") or []:
            plats = rec.get("platforms") or {}
            y = plats.get("youtube") or {}
            if y.get("published"):
                ts = parse_iso(y.get("published_at"))
                if ts and ts >= cutoff:
                    yt.append(PostEvent("youtube", ts, rec.get("work_title", ""), y.get("url", "")))
            g = plats.get("instagram") or {}
            if g.get("published"):
                ts = parse_iso(g.get("published_at"))
                if ts and ts >= cutoff:
                    ig.append(PostEvent("instagram", ts, rec.get("work_title", ""), g.get("url", "")))
        extract_from_job_steps(full_name, runs, cutoff, token, yt, ig)

    else:
        extract_from_job_steps(full_name, runs, cutoff, token, yt, ig)

    return dedupe_posts(yt), dedupe_posts(ig), sorted(set(yt_err)), sorted(set(ig_err)), note


def token_for_owner(owner_or_full: str, fallback: str) -> str:
    owner = owner_or_full.split("/", 1)[0].strip().lower()
    if owner == "devizzi":
        return os.environ.get("GH_PAT_DEVIZZI", "").strip() or fallback
    if owner == "iizzii":
        return os.environ.get("GH_PAT_IIZZII", "").strip() or fallback
    return fallback


def collect_reports(token: str, hours: int = 24) -> list[RepoReport]:
    now_utc = datetime.now(timezone.utc)
    cutoff = now_utc - timedelta(hours=hours)
    tracked_set = set(TRACKED_MEDIA_REPOS)
    seen_repos: set[str] = set()
    repo_names: list[str] = list(TRACKED_MEDIA_REPOS)

    for account in ACCOUNTS:
        acct_tok = token_for_owner(account, token)
        try:
            repos = gh_get(f"/users/{account}/repos?per_page=100", acct_tok)
        except urllib.error.HTTPError:
            continue
        for r in sorted(repos, key=lambda x: x["name"].lower()):
            full = f"{account}/{r['name']}"
            if full not in tracked_set:
                repo_names.append(full)

    reports: list[RepoReport] = []
    for full in repo_names:
        if full in seen_repos:
            continue
        seen_repos.add(full)
        is_media = full in tracked_set
        repo_tok = token_for_owner(full, token)
        try:
            raw_runs = gh_get(f"/repos/{full}/actions/runs?per_page=25", repo_tok).get("workflow_runs", [])
        except urllib.error.HTTPError:
            if is_media:
                reports.append(RepoReport(full_name=full, is_media_repo=True))
            continue

        runs: list[RunEvent] = []
        for r in raw_runs:
            ts = parse_iso(r.get("created_at"))
            if not ts or ts < cutoff:
                continue
            end_ts = parse_iso(r.get("updated_at")) or ts
            runs.append(
                RunEvent(
                    workflow=(r.get("path") or r.get("name") or "").split("/")[-1],
                    ts=ts,
                    end_ts=end_ts,
                    conclusion=r.get("conclusion"),
                    status=r.get("status"),
                    event=r.get("event", ""),
                    run_id=int(r["id"]),
                )
            )

        if not runs and not is_media:
            continue

        yt_posts, ig_posts, yt_err, ig_err, note = extract_media_posts(full, runs, cutoff, repo_tok)
        if yt_posts or ig_posts or yt_err or ig_err:
            is_media = True

        rp = RepoReport(
            full_name=full,
            is_media_repo=is_media,
            media_note=note,
            yt_posts=yt_posts,
            ig_posts=ig_posts,
            yt_errors=yt_err,
            ig_errors=ig_err,
            runs=runs,
        )
        if is_media:
            secrets_map = gh_get_repo_secrets(full, repo_tok)
            assess_token_health(rp, secrets_map, now_utc)
        reports.append(rp)

    # Sort: media repos with posts first, then other media repos, then non-media repos
    reports.sort(
        key=lambda rp: (
            0 if rp.is_media_repo else 1,
            0 if (rp.yt_posts or rp.ig_posts) else 1,
            -(len(rp.yt_posts) + len(rp.ig_posts)),
            rp.full_name.lower(),
        )
    )
    return reports


def load_font(size: int, bold: bool = False):
    from PIL import ImageFont

    candidates = (
        [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
            "/System/Library/Fonts/Helvetica.ttc",
        ]
        if bold
        else [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/System/Library/Fonts/Supplemental/Arial.ttf",
            "/System/Library/Fonts/Helvetica.ttc",
        ]
    )
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                pass
    return ImageFont.load_default()


def render_dashboard_png(reports: list[RepoReport], hours: int = 24) -> bytes | None:
    """Render a crisp dark-mode 24h social publishing + timeline dashboard PNG."""
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return None

    media_reports = [r for r in reports if r.is_media_repo]
    now_utc = datetime.now(timezone.utc)
    cutoff_utc = now_utc - timedelta(hours=hours)
    now_ist = now_utc.astimezone(IST)

    width = 1480
    header_h = 185
    table_head_h = 44
    row_h = 68
    footer_h = 64
    height = header_h + table_head_h + max(1, len(media_reports)) * row_h + footer_h

    # Dark Slate Semantic Palette (RED reserved strictly for errors/failures)
    bg = (11, 17, 32)             # #0B1120 canvas background
    panel = (17, 24, 39)          # #111827 card / table background
    row_even = (17, 24, 39)       # #111827 even row
    row_odd = (21, 31, 50)        # #151F32 zebra striping
    border = (30, 41, 59)         # #1E293B dividers / gridlines / timeline axis
    txt_main = (248, 250, 252)    # #F8FAFC primary text
    txt_dim = (148, 163, 184)     # #94A3B8 secondary text
    txt_muted = (100, 116, 139)   # #64748B muted text (axis labels)

    yt_cyan = (56, 189, 248)      # #38BDF8 YouTube accent
    ig_violet = (192, 132, 252)   # #C084FC Instagram accent
    ok_green = (16, 185, 129)     # #10B981 Emerald Green (KPI / healthy)
    runs_ok = (52, 211, 153)      # #34D399 100% ok runs
    runs_warn = (251, 191, 36)    # #FBBF24 partial failures (>50% and <100% ok)
    runs_fail = (248, 113, 113)   # #F87171 heavy failures (<=50% ok)
    err_red = (239, 68, 68)       # #EF4444 Signal Red (errors / failed runs only)
    mute_slate = (71, 85, 105)    # #475569 workflow run (no post) / N/A text

    img = Image.new("RGB", (width, height), bg)
    draw = ImageDraw.Draw(img)

    f_title = load_font(28, bold=True)
    f_sub = load_font(16, bold=False)
    f_kpi_val = load_font(28, bold=True)
    f_kpi_lbl = load_font(13, bold=True)
    f_head = load_font(14, bold=True)
    f_repo = load_font(17, bold=True)
    f_small = load_font(13, bold=False)
    f_pill = load_font(13, bold=True)
    f_pill_sub = load_font(13, bold=False)
    f_tick = load_font(11, bold=False)

    # Header
    draw.text((32, 22), "VIDEO PUBLISHING & GITHUB ACTIONS MONITOR", fill=txt_main, font=f_title)
    draw.text(
        (32, 58),
        f"Window: {fmt_ist_short(cutoff_utc)} -> {fmt_ist_short(now_utc)} IST  (Last {hours}h)",
        fill=txt_dim,
        font=f_sub,
    )

    # KPI Cards
    yt_total = sum(len(r.yt_posts) for r in media_reports)
    ig_total = sum(len(r.ig_posts) for r in media_reports)
    both_repos = sum(1 for r in media_reports if r.yt_posts and r.ig_posts)
    issues = sum(1 for r in media_reports if r.ig_errors or r.yt_errors or any(x.conclusion == "failure" for x in r.runs))
    cards = [
        ("TRACKED REPOS", str(len(media_reports)), txt_dim),
        ("YOUTUBE POSTS", f"{yt_total} ({sum(1 for r in media_reports if r.yt_posts)} repos)", yt_cyan),
        ("INSTAGRAM POSTS", f"{ig_total} ({sum(1 for r in media_reports if r.ig_posts)} repos)", ig_violet),
        ("DUAL POSTED", f"{both_repos} / {len(media_reports)}", ok_green),
        ("ISSUES / ERRORS", str(issues), err_red if issues else ok_green),
    ]
    card_w = (width - 64 - 16 * (len(cards) - 1)) // len(cards)
    for i, (lbl, val, accent) in enumerate(cards):
        cx = 32 + i * (card_w + 16)
        cy = 92
        draw.rounded_rectangle([cx, cy, cx + card_w, cy + 74], radius=10, fill=panel, outline=border, width=1)
        draw.rounded_rectangle([cx, cy, cx + card_w, cy + 5], radius=3, fill=accent)
        draw.text((cx + 14, cy + 14), lbl, fill=txt_dim, font=f_kpi_lbl)
        draw.text((cx + 14, cy + 36), val, fill=txt_main, font=f_kpi_val if len(val) < 8 else f_repo)

    # Table Header
    col_repo = 32
    col_yt = 365
    col_ig = 555
    col_tl = 755
    tl_w = 570
    col_runs = 1355
    ty = header_h

    draw.rectangle([24, ty, width - 24, ty + table_head_h], fill=panel)
    draw.line([24, ty + table_head_h, width - 24, ty + table_head_h], fill=border, width=1)
    draw.text((col_repo, ty + 14), "REPOSITORY", fill=txt_dim, font=f_head)
    draw.ellipse([col_yt, ty + 17, col_yt + 8, ty + 25], fill=yt_cyan)
    draw.text((col_yt + 14, ty + 14), "YOUTUBE", fill=txt_dim, font=f_head)
    draw.ellipse([col_ig, ty + 17, col_ig + 8, ty + 25], fill=ig_violet)
    draw.text((col_ig + 14, ty + 14), "INSTAGRAM", fill=txt_dim, font=f_head)
    draw.text((col_tl, ty + 14), f"24H TIMELINE (IST · ENDING {now_ist.strftime('%H:%M')})", fill=txt_dim, font=f_head)
    draw.text((col_runs, ty + 14), "RUNS", fill=txt_dim, font=f_head)

    def draw_pill(
        x: int,
        y: int,
        lead: str,
        detail: str,
        lead_fg: tuple[int, int, int],
        detail_fg: tuple[int, int, int],
        bg_c: tuple[int, int, int],
        outline_c: tuple[int, int, int],
    ) -> None:
        draw.rounded_rectangle([x, y, x + 170, y + 32], radius=7, fill=bg_c, outline=outline_c, width=1)
        draw.text((x + 10, y + 8), lead, fill=lead_fg, font=f_pill)
        if detail:
            lead_w = draw.textlength(lead + "  ", font=f_pill)
            draw.text((x + 10 + int(lead_w), y + 8), detail, fill=detail_fg, font=f_pill_sub)

    def draw_fail_cross(cx: int, cy: int, half: int = 4) -> None:
        draw.line([cx - half, cy - half, cx + half, cy + half], fill=err_red, width=2)
        draw.line([cx - half, cy + half, cx + half, cy - half], fill=err_red, width=2)

    # Rows
    for idx, rp in enumerate(media_reports):
        ry = header_h + table_head_h + idx * row_h
        rbg = row_even if idx % 2 == 0 else row_odd
        draw.rectangle([24, ry, width - 24, ry + row_h], fill=rbg)
        draw.line([24, ry + row_h, width - 24, ry + row_h], fill=border, width=1)

        # Repo name + note
        draw.text((col_repo, ry + 14), rp.full_name, fill=txt_main, font=f_repo)
        sub = rp.media_note if rp.media_note else "Video (YT + IG)"
        draw.text((col_repo, ry + 38), sub, fill=txt_dim, font=f_small)

        # YouTube pill
        if rp.yt_posts:
            times = ", ".join(fmt_ist_time(p.ts) for p in rp.yt_posts[:2])
            if len(rp.yt_posts) > 2:
                times += f" +{len(rp.yt_posts)-2}"
            draw_pill(col_yt, ry + 18, "YES", times, yt_cyan, (224, 242, 254), (12, 45, 66), (2, 132, 199))
        elif rp.yt_errors:
            draw_pill(col_yt, ry + 18, "ERR", "Failed", err_red, (254, 226, 226), (59, 18, 25), err_red)
        elif "no yt" in rp.media_note.lower():
            draw_pill(col_yt, ry + 18, "N/A", "IG Only", mute_slate, mute_slate, (15, 23, 42), border)
        else:
            draw_pill(col_yt, ry + 18, "NO", "0 posts", (203, 213, 225), txt_muted, border, (51, 65, 85))

        # Instagram pill
        if rp.ig_posts:
            times = ", ".join(fmt_ist_time(p.ts) for p in rp.ig_posts[:2])
            if len(rp.ig_posts) > 2:
                times += f" +{len(rp.ig_posts)-2}"
            draw_pill(col_ig, ry + 18, "YES", times, ig_violet, (243, 232, 255), (39, 23, 61), (147, 51, 234))
        elif rp.ig_errors:
            err_detail = "Token" if "token" in rp.ig_errors[0].lower() else "Retry/Fail"
            draw_pill(col_ig, ry + 18, "ERR", err_detail, err_red, (254, 226, 226), (59, 18, 25), err_red)
        else:
            draw_pill(col_ig, ry + 18, "NO", "0 posts", (203, 213, 225), txt_muted, border, (51, 65, 85))

        # 24h Timeline strip
        track_y = ry + 34
        draw.line([col_tl, track_y, col_tl + tl_w, track_y], fill=border, width=2)
        for h_step in range(0, hours + 1, 3):
            gx = col_tl + int((h_step / hours) * tl_w)
            draw.line([gx, ry + 16, gx, ry + 52], fill=border, width=1)
            if idx == len(media_reports) - 1:
                tick_dt = cutoff_utc + timedelta(hours=h_step)
                draw.text((gx - 14, ry + 52), fmt_ist_time(tick_dt), fill=txt_muted, font=f_tick)

        def x_for(dt: datetime) -> int:
            frac = max(0.0, min(1.0, (dt - cutoff_utc).total_seconds() / (hours * 3600)))
            return col_tl + int(frac * tl_w)

        # Workflow runs (small muted dots for non-failures, red 'x' cross for failures)
        for r in rp.runs:
            rx = x_for(r.ts)
            if r.conclusion == "failure":
                draw_fail_cross(rx, track_y, half=4)
            else:
                draw.ellipse([rx - 3, track_y - 3, rx + 3, track_y + 3], fill=mute_slate)

        # YT & IG post markers with basic timestamp label collision avoidance
        yt_sorted = sorted(rp.yt_posts, key=lambda p: p.ts)
        last_yt_right = -10**9
        for p in yt_sorted:
            px = x_for(p.ts)
            draw.ellipse([px - 7, track_y - 13, px + 7, track_y + 1], fill=yt_cyan, outline=bg, width=1)
            lbl = fmt_ist_time(p.ts)
            lw = int(draw.textlength(lbl, font=f_tick))
            lx = max(col_tl, min(px - lw // 2, col_tl + tl_w - lw))
            if lx < last_yt_right + 4:
                lx = min(last_yt_right + 4, col_tl + tl_w - lw)
            draw.text((lx, ry + 5), lbl, fill=(224, 242, 254), font=f_tick)
            last_yt_right = lx + lw

        ig_sorted = sorted(rp.ig_posts, key=lambda p: p.ts)
        last_ig_right = -10**9
        for p in ig_sorted:
            px = x_for(p.ts)
            draw.ellipse([px - 7, track_y - 1, px + 7, track_y + 13], fill=ig_violet, outline=bg, width=1)
            if not any(abs((p.ts - yp.ts).total_seconds()) < 1800 for yp in rp.yt_posts):
                lbl = fmt_ist_time(p.ts)
                lw = int(draw.textlength(lbl, font=f_tick))
                lx = max(col_tl, min(px - lw // 2, col_tl + tl_w - lw))
                if lx < last_ig_right + 4:
                    lx = min(last_ig_right + 4, col_tl + tl_w - lw)
                draw.text((lx, ry + 49), lbl, fill=(243, 232, 255), font=f_tick)
                last_ig_right = lx + lw

        # Runs column (semantic coloring)
        r_tot = len(rp.runs)
        r_ok = sum(1 for r in rp.runs if r.conclusion == "success")
        r_txt = f"{r_ok}/{r_tot} ok" if r_tot else "0 runs"
        if r_tot == 0:
            r_col = txt_muted
        elif r_ok == r_tot:
            r_col = runs_ok
        elif (r_ok / r_tot) > 0.5:
            r_col = runs_warn
        else:
            r_col = runs_fail
        draw.text((col_runs, ry + 24), r_txt, fill=r_col, font=f_pill)

    # Footer legend (color + shape separation)
    fy = height - footer_h + 22
    legend = [
        ("yt", yt_cyan, "YouTube Video Posted"),
        ("ig", ig_violet, "Instagram Posted"),
        ("run", mute_slate, "Workflow Run (No Post)"),
        ("fail", err_red, "Failed Run"),
    ]
    lx = 32
    for kind, col, label in legend:
        if kind in ("yt", "ig"):
            draw.ellipse([lx, fy + 2, lx + 12, fy + 14], fill=col, outline=bg, width=1)
        elif kind == "run":
            draw.ellipse([lx + 3, fy + 5, lx + 9, fy + 11], fill=col)
        else:
            draw_fail_cross(lx + 6, fy + 8, half=4)
        draw.text((lx + 18, fy), label, fill=txt_dim, font=f_small)
        lx += 210

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def collect_publish_actions(reports: list[RepoReport], token: str) -> list[PublishActionEvent]:
    """Filter GitHub Actions runs to ONLY live publishing runs (YT/IG/FB), ignoring dry-runs & updates."""
    import re

    dry_step_re = re.compile(
        r"commit.*state|push.*state|stage.*instagram|publish.*youtube|publish.*instagram|upload.*youtube|upload.*instagram",
        re.IGNORECASE,
    )
    actions: list[PublishActionEvent] = []

    for rp in reports:
        wf_map = PUBLISHING_WORKFLOWS.get(rp.full_name)
        if not wf_map:
            continue
        repo_tok = token_for_owner(rp.full_name, token)
        for r in rp.runs:
            targets = wf_map.get(r.workflow)
            if not targets:
                continue
            # Ignore code-push updates and cancelled runs
            if r.event == "push" or r.conclusion in ("cancelled", "skipped"):
                continue
            conc = r.conclusion or r.status or "unknown"
            if conc not in ("success", "failure", "timed_out", "in_progress", "queued"):
                continue

            jobs = gh_get_run_jobs(rp.full_name, r.run_id, repo_tok)
            steps = [s for j in jobs for s in (j.get("steps") or [])]

            # Ignore dummy / dry-run / token-check runs that succeeded by skipping live publish/commit steps
            if conc == "success" and any(
                s.get("conclusion") == "skipped" and dry_step_re.search(s.get("name") or "")
                for s in steps
            ):
                continue

            # Determine per-platform status
            plat_status: dict[str, str] = {"YT": "na", "IG": "na", "FB": "na"}
            failed_steps = [
                s.get("name", "")
                for s in steps
                if s.get("conclusion") in ("failure", "timed_out")
            ]

            for plat in targets:
                if conc == "success":
                    # Check if a matching post was recorded near this run
                    if plat == "YT":
                        matched = any(abs((p.ts - r.end_ts).total_seconds()) < 7200 for p in rp.yt_posts)
                        plat_status[plat] = "ok" if (matched or not rp.yt_errors) else "fail"
                    elif plat == "IG":
                        matched = any(abs((p.ts - r.end_ts).total_seconds()) < 7200 for p in rp.ig_posts)
                        plat_status[plat] = "ok" if (matched or not rp.ig_errors) else "fail"
                    else:
                        plat_status[plat] = "ok"
                elif conc in ("failure", "timed_out"):
                    # If a platform already succeeded before another step failed, mark it ok
                    if plat == "YT" and any(abs((p.ts - r.end_ts).total_seconds()) < 7200 for p in rp.yt_posts):
                        plat_status[plat] = "ok"
                    elif plat == "IG" and any(abs((p.ts - r.end_ts).total_seconds()) < 7200 for p in rp.ig_posts):
                        plat_status[plat] = "ok"
                    else:
                        plat_status[plat] = "fail"
                else:
                    plat_status[plat] = "ok"

            if conc in ("failure", "timed_out"):
                fail_name = failed_steps[0] if failed_steps else "Workflow failed"
                detail = f"Failed: {fail_name[:44]}"
            elif conc in ("in_progress", "queued"):
                detail = "Currently running..."
            else:
                failed_plats = [p for p in targets if plat_status[p] == "fail"]
                if failed_plats:
                    detail = f"Partial: {'/'.join(failed_plats)} error"
                else:
                    detail = f"Published ({', '.join(targets)})"

            actions.append(
                PublishActionEvent(
                    full_name=rp.full_name,
                    workflow=r.workflow,
                    run_id=r.run_id,
                    ts=r.ts,
                    end_ts=r.end_ts,
                    conclusion=conc,
                    platforms=plat_status,
                    detail=detail,
                )
            )

    # Sort newest first
    actions.sort(key=lambda a: a.ts, reverse=True)
    return actions


def render_publish_actions_png(actions: list[PublishActionEvent], hours: int = 24) -> bytes | None:
    """Render Image 2: Publishing Actions Audit (YT / IG / FB) — live publish runs only."""
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return None

    now_utc = datetime.now(timezone.utc)
    cutoff_utc = now_utc - timedelta(hours=hours)

    width = 1480
    header_h = 185
    table_head_h = 44
    row_h = 56
    footer_h = 54
    display_rows = actions[:24]
    height = header_h + table_head_h + max(1, len(display_rows)) * row_h + footer_h

    # Same Dark Slate Semantic Palette
    bg = (11, 17, 32)             # #0B1120
    panel = (17, 24, 39)          # #111827
    row_even = (17, 24, 39)       # #111827
    row_odd = (21, 31, 50)        # #151F32
    border = (30, 41, 59)         # #1E293B
    txt_main = (248, 250, 252)    # #F8FAFC
    txt_dim = (148, 163, 184)     # #94A3B8
    txt_muted = (100, 116, 139)   # #64748B
    yt_cyan = (56, 189, 248)      # #38BDF8
    ig_violet = (192, 132, 252)   # #C084FC
    fb_blue = (96, 165, 250)      # #60A5FA
    ok_green = (16, 185, 129)     # #10B981
    runs_ok = (52, 211, 153)      # #34D399
    runs_warn = (251, 191, 36)    # #FBBF24
    err_red = (239, 68, 68)       # #EF4444
    mute_slate = (71, 85, 105)    # #475569

    img = Image.new("RGB", (width, height), bg)
    draw = ImageDraw.Draw(img)

    f_title = load_font(28, bold=True)
    f_sub = load_font(16, bold=False)
    f_kpi_val = load_font(28, bold=True)
    f_kpi_lbl = load_font(13, bold=True)
    f_head = load_font(14, bold=True)
    f_repo = load_font(16, bold=True)
    f_small = load_font(13, bold=False)
    f_pill = load_font(12, bold=True)

    # Header
    draw.text((32, 22), "PUBLISHING ACTIONS AUDIT (YT · IG · FB)", fill=txt_main, font=f_title)
    draw.text(
        (32, 58),
        f"Live publishing runs only (dry-runs & updates excluded) · {fmt_ist_short(cutoff_utc)} -> {fmt_ist_short(now_utc)} IST",
        fill=txt_dim,
        font=f_sub,
    )

    # KPI Cards
    total_n = len(actions)
    ok_n = sum(1 for a in actions if a.conclusion == "success" and "fail" not in a.platforms.values())
    fail_n = sum(1 for a in actions if a.conclusion in ("failure", "timed_out") or "fail" in a.platforms.values())
    pct = int(round((ok_n / total_n) * 100)) if total_n else 0
    rate_col = runs_ok if (total_n and pct == 100) else (runs_warn if pct > 50 else err_red)

    cards = [
        ("LIVE PUBLISH RUNS", str(total_n), txt_dim),
        ("SUCCEEDED", str(ok_n), ok_green),
        ("FAILED / PARTIAL", str(fail_n), err_red if fail_n else ok_green),
        ("SUCCESS RATE", f"{pct}%" if total_n else "N/A", rate_col if total_n else txt_muted),
    ]
    card_w = (width - 64 - 16 * (len(cards) - 1)) // len(cards)
    for i, (lbl, val, accent) in enumerate(cards):
        cx = 32 + i * (card_w + 16)
        cy = 92
        draw.rounded_rectangle([cx, cy, cx + card_w, cy + 74], radius=10, fill=panel, outline=border, width=1)
        draw.rounded_rectangle([cx, cy, cx + card_w, cy + 5], radius=3, fill=accent)
        draw.text((cx + 14, cy + 14), lbl, fill=txt_dim, font=f_kpi_lbl)
        draw.text((cx + 14, cy + 36), val, fill=txt_main, font=f_kpi_val)

    # Table Header
    col_time = 36
    col_repo = 150
    col_wf = 485
    col_plat = 720
    col_stat = 980
    col_det = 1125
    ty = header_h

    draw.rectangle([24, ty, width - 24, ty + table_head_h], fill=panel)
    draw.line([24, ty + table_head_h, width - 24, ty + table_head_h], fill=border, width=1)
    draw.text((col_time, ty + 14), "TIME (IST)", fill=txt_dim, font=f_head)
    draw.text((col_repo, ty + 14), "REPOSITORY", fill=txt_dim, font=f_head)
    draw.text((col_wf, ty + 14), "WORKFLOW", fill=txt_dim, font=f_head)
    draw.text((col_plat, ty + 14), "PLATFORMS (YT · IG · FB)", fill=txt_dim, font=f_head)
    draw.text((col_stat, ty + 14), "OUTCOME", fill=txt_dim, font=f_head)
    draw.text((col_det, ty + 14), "DETAILS / FAILED STEP", fill=txt_dim, font=f_head)

    def draw_badge(x: int, y: int, w: int, text: str, fg: tuple[int, int, int], bg_c: tuple[int, int, int], out_c: tuple[int, int, int]) -> None:
        draw.rounded_rectangle([x, y, x + w, y + 26], radius=6, fill=bg_c, outline=out_c, width=1)
        tw = draw.textlength(text, font=f_pill)
        draw.text((x + (w - tw) / 2, y + 6), text, fill=fg, font=f_pill)

    if not display_rows:
        ry = header_h + table_head_h
        draw.rectangle([24, ry, width - 24, ry + row_h], fill=row_even)
        draw.text((col_time, ry + 18), "No live publishing workflow runs found in this window.", fill=txt_muted, font=f_small)
    else:
        plat_colors = {
            "YT": (yt_cyan, (12, 45, 66), (2, 132, 199)),
            "IG": (ig_violet, (39, 23, 61), (147, 51, 234)),
            "FB": (fb_blue, (18, 36, 68), (37, 99, 235)),
        }
        for idx, act in enumerate(display_rows):
            ry = header_h + table_head_h + idx * row_h
            rbg = row_even if idx % 2 == 0 else row_odd
            draw.rectangle([24, ry, width - 24, ry + row_h], fill=rbg)
            draw.line([24, ry + row_h, width - 24, ry + row_h], fill=border, width=1)

            is_fail = act.conclusion in ("failure", "timed_out") or "fail" in act.platforms.values()
            if is_fail:
                draw.rectangle([24, ry + 1, 28, ry + row_h - 1], fill=err_red)

            draw.text((col_time, ry + 19), fmt_ist_time(act.ts), fill=txt_main, font=f_repo)
            draw.text((col_repo, ry + 19), act.full_name, fill=txt_main, font=f_repo)
            draw.text((col_wf, ry + 20), act.workflow, fill=txt_dim, font=f_small)

            px = col_plat
            for plat in ("YT", "IG", "FB"):
                st = act.platforms.get(plat, "na")
                if st == "ok":
                    fg, bg_c, out_c = plat_colors[plat]
                    draw_badge(px, ry + 15, 72, f"{plat} OK", fg, bg_c, out_c)
                elif st == "fail":
                    draw_badge(px, ry + 15, 72, f"{plat} FAIL", err_red, (59, 18, 25), err_red)
                else:
                    draw_badge(px, ry + 15, 72, f"{plat} —", mute_slate, (15, 23, 42), border)
                px += 80

            if act.conclusion in ("failure", "timed_out"):
                draw_badge(col_stat, ry + 15, 115, "FAILED", err_red, (59, 18, 25), err_red)
            elif "fail" in act.platforms.values():
                draw_badge(col_stat, ry + 15, 115, "PARTIAL", runs_warn, (56, 40, 12), runs_warn)
            elif act.conclusion in ("in_progress", "queued"):
                draw_badge(col_stat, ry + 15, 115, "RUNNING", yt_cyan, (12, 45, 66), (2, 132, 199))
            else:
                draw_badge(col_stat, ry + 15, 115, "SUCCESS", runs_ok, (12, 46, 36), ok_green)

            draw.text((col_det, ry + 20), act.detail, fill=(254, 202, 202) if is_fail else txt_dim, font=f_small)

    # Footer
    fy = height - footer_h + 18
    footer_note = f"Showing {len(display_rows)} of {total_n} live publishing runs · Dry-runs, scans & maintenance updates excluded"
    draw.text((32, fy), footer_note, fill=txt_muted, font=f_small)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def format_post_times(posts: list[PostEvent]) -> str:
    if not posts:
        return "❌ No"
    parts = []
    for p in posts:
        t = fmt_ist_time(p.ts)
        parts.append(f'<a href="{p.url}">{t} IST</a>' if p.url else f"{t} IST")
    return "✅ " + ", ".join(parts)


def build_telegram_summary(reports: list[RepoReport], hours: int = 24) -> list[str]:
    now_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M IST")
    media_reports = [r for r in reports if r.is_media_repo]
    other_reports = [r for r in reports if not r.is_media_repo]

    yt_posts = sum(len(r.yt_posts) for r in media_reports)
    ig_posts = sum(len(r.ig_posts) for r in media_reports)
    yt_repos = sum(1 for r in media_reports if r.yt_posts)
    ig_repos = sum(1 for r in media_reports if r.ig_posts)

    lines = [
        f"<b>📊 Social Publishing &amp; Actions Report (Last {hours}h)</b>",
        f"🕒 {now_ist}",
        f"🎬 <b>YouTube:</b> {yt_posts} posts ({yt_repos}/{len(media_reports)} repos) | 📸 <b>Instagram:</b> {ig_posts} posts ({ig_repos}/{len(media_reports)} repos)",
        "",
        "<b>📦 Video &amp; Social Repositories</b>",
    ]

    alerts: list[str] = []
    for rp in media_reports:
        r_ok = sum(1 for r in rp.runs if r.conclusion == "success")
        r_fail = sum(1 for r in rp.runs if r.conclusion == "failure")
        r_tot = len(rp.runs)
        if rp.yt_posts and rp.ig_posts:
            badge = "🟢"
        elif rp.yt_posts or rp.ig_posts:
            badge = "🟡"
        else:
            badge = "🔴"

        note_s = f" <i>({rp.media_note})</i>" if rp.media_note else ""
        lines.append(f'\n{badge} <b><a href="https://github.com/{rp.full_name}">{rp.full_name}</a></b>{note_s}')

        if "no yt" in rp.media_note.lower():
            lines.append("  • YouTube: ⚪ N/A (IG-only repo)")
        else:
            yt_str = format_post_times(rp.yt_posts)
            if not rp.yt_posts and rp.yt_errors:
                yt_str += f" ({'; '.join(rp.yt_errors)})"
            lines.append(f"  • YouTube: {yt_str}")

        ig_str = format_post_times(rp.ig_posts)
        if not rp.ig_posts and rp.ig_errors:
            ig_str += f" ({'; '.join(rp.ig_errors)})"
        lines.append(f"  • Instagram: {ig_str}")
        if rp.yt_token_health or rp.ig_token_health:
            lines.append(f"  • Tokens: YT {rp.yt_token_health} | IG {rp.ig_token_health}")
        lines.append(f"  • Runs (24h): {r_ok}/{r_tot} ok" + (f" · ❌ {r_fail} failed" if r_fail else ""))

        if rp.ig_errors:
            alerts.append(f"• <b>{rp.full_name}</b> (IG): {'; '.join(rp.ig_errors)}")
        if rp.yt_errors:
            alerts.append(f"• <b>{rp.full_name}</b> (YT): {'; '.join(rp.yt_errors)}")
        alerts.extend(rp.token_alerts)
        if r_tot == 0:
            alerts.append(f"• <b>{rp.full_name}</b>: 0 workflow runs in last {hours}h")

    if alerts:
        lines.append("\n<b>⚠️ Attention Needed</b>")
        lines.extend(alerts)

    if other_reports:
        lines.append("\n<b>⚙️ Other Active Repos (24h)</b>")
        for rp in other_reports:
            r_ok = sum(1 for r in rp.runs if r.conclusion == "success")
            lines.append(f"  • <code>{rp.full_name}</code>: {r_ok}/{len(rp.runs)} ok")

    return lines


def send_telegram_text(token: str, chat_id: str, text: str) -> None:
    payload = urllib.parse.urlencode(
        {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
        }
    ).encode("utf-8")
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=payload, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        res = json.loads(resp.read().decode("utf-8"))
        if not res.get("ok"):
            raise RuntimeError(f"Telegram API error: {res}")


def send_telegram_photo(token: str, chat_id: str, png_bytes: bytes, caption: str) -> None:
    boundary = uuid.uuid4().hex
    parts: list[bytes] = []

    def add_field(name: str, value: str) -> None:
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode("utf-8")
        )

    add_field("chat_id", chat_id)
    add_field("caption", caption[:1024])
    add_field("parse_mode", "HTML")
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"dashboard.png\"\r\n"
        f"Content-Type: image/png\r\n\r\n".encode("utf-8")
        + png_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)

    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendPhoto",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        res = json.loads(resp.read().decode("utf-8"))
        if not res.get("ok"):
            raise RuntimeError(f"Telegram sendPhoto error: {res}")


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

    reports = collect_reports(gh_token, hours=hours)
    png_bytes = render_dashboard_png(reports, hours=hours)
    now_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M IST")
    if png_bytes:
        media = [r for r in reports if r.is_media_repo]
        yt_n = sum(len(r.yt_posts) for r in media)
        ig_n = sum(len(r.ig_posts) for r in media)
        caption = f"<b>📊 24h Video Publishing Dashboard</b> ({now_ist})\n🎬 YouTube: <b>{yt_n}</b> | 📸 Instagram: <b>{ig_n}</b>"
        send_telegram_photo(tg_token, tg_chat_id, png_bytes, caption)

    pub_actions = collect_publish_actions(reports, gh_token)
    audit_png = render_publish_actions_png(pub_actions, hours=hours)
    if audit_png:
        ok_n = sum(1 for a in pub_actions if a.conclusion == "success" and "fail" not in a.platforms.values())
        fail_n = sum(1 for a in pub_actions if a.conclusion in ("failure", "timed_out") or "fail" in a.platforms.values())
        caption2 = (
            f"<b>🚀 Publishing Actions Audit (YT · IG · FB)</b> ({now_ist})\n"
            f"✅ Succeeded: <b>{ok_n}</b> | ❌ Failed/Partial: <b>{fail_n}</b> (dry-runs & updates excluded)"
        )
        send_telegram_photo(tg_token, tg_chat_id, audit_png, caption2)

    for chunk in chunk_lines(build_telegram_summary(reports, hours=hours)):
        send_telegram_text(tg_token, tg_chat_id, chunk)
    print("Visual social & GitHub Actions report (2 images) sent to Telegram.")


if __name__ == "__main__":
    main()

"""Agent 2: Autonomous YouTube Performance & Growth Action Agent.

100% Free solution:
- Pulls metrics from YouTube Data API v3 (and YouTube Analytics API v2 when scoped),
  with a zero-cost public metadata fallback if the OAuth token lacks read scopes.
- Analyzes video velocity, engagement rate, comments, voices, and topic performance.
- Autonomously executes optimization actions:
  1. optimize_video_metadata (videos.update for stalled/underperforming videos)
  2. post_engagement_comment (commentThreads.insert to boost comment velocity)
  3. generate_and_set_thumbnail (custom 1280x720 thumbnail for underperforming long-form)
  4. queue_viral_followup (queues follow-up topics from breakouts & comments)
  5. trigger_growth_workflow (dispatches GitHub Actions workflow via free GITHUB_TOKEN)
  6. update_viral_strategy (updates agent_state/viral_strategy.json for Agent 1)
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import statistics
import sys
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from agents.llm_client import generate_json
from agents.state_store import (
    REPORT_FILE,
    load_published,
    load_strategy,
    save_published,
    save_strategy,
    utc_now_iso,
)
from agents.thumbnail import create_viral_thumbnail


def _parse_iso_dt(value: str) -> Optional[datetime]:
    if not value:
        return None
    try:
        cleaned = value.replace("Z", "+00:00")
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def _parse_iso8601_duration(dur: str) -> float:
    if not dur:
        return 0.0
    m = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", dur)
    if not m:
        return 0.0
    h = int(m.group(1) or 0)
    mins = int(m.group(2) or 0)
    s = int(m.group(3) or 0)
    return float(h * 3600 + mins * 60 + s)


def _build_youtube_clients() -> Tuple[Any, Any, List[str]]:
    """Build YouTube Data v3 and optional Analytics v2 clients from OAuth secrets."""
    client_id = os.getenv("YT_CLIENT_ID")
    client_secret = os.getenv("YT_CLIENT_SECRET")
    refresh_token = os.getenv("YT_REFRESH_TOKEN")
    if not (client_id and client_secret and refresh_token):
        return None, None, ["Missing YT_CLIENT_ID / YT_CLIENT_SECRET / YT_REFRESH_TOKEN"]

    notes: List[str] = []
    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        client_id=client_id,
        client_secret=client_secret,
        token_uri="https://oauth2.googleapis.com/token",
    )
    try:
        creds.refresh(Request())
    except Exception as exc:
        return None, None, [f"OAuth token refresh failed: {exc}"]

    yt_data = build("youtube", "v3", credentials=creds, cache_discovery=False)
    yt_analytics = None
    try:
        yt_analytics = build("youtubeAnalytics", "v2", credentials=creds, cache_discovery=False)
    except Exception as exc:
        notes.append(f"YouTube Analytics client unavailable: {exc}")
    return yt_data, yt_analytics, notes


def _fetch_public_video_metrics(video_id: str) -> Dict[str, Any]:
    """Zero-cost public fallback if OAuth token only has upload scope."""
    url = f"https://www.youtube.com/watch?v={video_id}"
    try:
        resp = requests.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
            timeout=15,
        )
        resp.raise_for_status()
        text = resp.text
        views = 0
        likes = 0
        title = ""

        m_views = re.search(r'"viewCount":"(\d+)"', text)
        if m_views:
            views = int(m_views.group(1))
        m_title = re.search(r"<title>(.*?)</title>", text, re.DOTALL)
        if m_title:
            title = html.unescape(m_title.group(1)).replace(" - YouTube", "").strip()
        m_likes = re.search(r'"label":"([\d,]+)\s+likes?"', text, re.IGNORECASE)
        if m_likes:
            likes = int(m_likes.group(1).replace(",", ""))
        return {"video_id": video_id, "views": views, "likes": likes, "comments": 0, "title": title, "source": "public_html"}
    except Exception as exc:
        print(f"[PERF-AGENT] Public fallback failed for {video_id}: {exc}", flush=True)
        return {}


def _fetch_public_rss_video_ids(channel_id: str) -> List[str]:
    if not channel_id:
        return []
    try:
        resp = requests.get(f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}", timeout=15)
        resp.raise_for_status()
        root = ET.fromstring(resp.text)
        ns = {"yt": "http://www.youtube.com/xml/schemas/2015"}
        return [el.text.strip() for el in root.findall(".//yt:videoId", ns) if el.text]
    except Exception:
        return []


def collect_metrics_and_comments(
    yt_data: Any,
    yt_analytics: Any,
    published_state: Dict[str, Any],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, List[str]], Dict[str, Any]]:
    """Collect stats for channel uploads + tracked videos, plus viewer comments."""
    diagnostics: Dict[str, Any] = {"api_read_ok": False, "api_write_possible": True, "analytics_ok": False, "warnings": []}
    tracked_ids = [v["video_id"] for v in published_state.get("videos", []) if v.get("video_id")]
    discovered_ids = list(dict.fromkeys(tracked_ids))
    channel_id = published_state.get("channel_id") or os.getenv("YT_CHANNEL_ID", "")

    video_metrics: Dict[str, Dict[str, Any]] = {}
    video_comments: Dict[str, List[str]] = {}

    if yt_data is not None:
        try:
            ch_resp = yt_data.channels().list(part="id,contentDetails,statistics", mine=True).execute()
            items = ch_resp.get("items") or []
            if items:
                diagnostics["api_read_ok"] = True
                channel_id = items[0].get("id") or channel_id
                published_state["channel_id"] = channel_id
                uploads_playlist = ((items[0].get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads")
                if uploads_playlist:
                    pl_resp = yt_data.playlistItems().list(
                        part="contentDetails",
                        playlistId=uploads_playlist,
                        maxResults=30,
                    ).execute()
                    for pl_item in pl_resp.get("items") or []:
                        vid = (pl_item.get("contentDetails") or {}).get("videoId")
                        if vid and vid not in discovered_ids:
                            discovered_ids.append(vid)
        except HttpError as exc:
            diagnostics["warnings"].append(f"Channel discovery API error ({exc.resp.status}): {exc._get_reason()}")
            if exc.resp.status in (401, 403):
                diagnostics["api_write_possible"] = False
        except Exception as exc:
            diagnostics["warnings"].append(f"Channel discovery failed: {exc}")

    if not diagnostics["api_read_ok"] and channel_id:
        for vid in _fetch_public_rss_video_ids(channel_id):
            if vid not in discovered_ids:
                discovered_ids.append(vid)

    # Query video statistics in batches of 50
    if yt_data is not None and discovered_ids:
        for i in range(0, len(discovered_ids), 50):
            batch = discovered_ids[i : i + 50]
            try:
                v_resp = yt_data.videos().list(
                    part="snippet,statistics,contentDetails,status",
                    id=",".join(batch),
                ).execute()
                diagnostics["api_read_ok"] = True
                for item in v_resp.get("items") or []:
                    vid = item["id"]
                    snip = item.get("snippet") or {}
                    stats = item.get("statistics") or {}
                    dur_sec = _parse_iso8601_duration((item.get("contentDetails") or {}).get("duration", ""))
                    video_metrics[vid] = {
                        "video_id": vid,
                        "title": snip.get("title", ""),
                        "description": snip.get("description", ""),
                        "tags": snip.get("tags") or [],
                        "category_id": snip.get("categoryId", "24"),
                        "published_at": snip.get("publishedAt", ""),
                        "duration_sec": dur_sec,
                        "views": int(stats.get("viewCount") or 0),
                        "likes": int(stats.get("likeCount") or 0),
                        "comments": int(stats.get("commentCount") or 0),
                        "privacy": (item.get("status") or {}).get("privacyStatus", "public"),
                        "source": "youtube_data_api",
                    }
            except HttpError as exc:
                diagnostics["warnings"].append(f"videos.list API error ({exc.resp.status}): {exc._get_reason()}")
                if exc.resp.status in (401, 403):
                    diagnostics["api_write_possible"] = False
                break
            except Exception as exc:
                diagnostics["warnings"].append(f"videos.list error: {exc}")
                break

    # Fallback to free public HTML metrics for any video not yet fetched
    for vid in discovered_ids[:25]:
        if vid not in video_metrics:
            pub = _fetch_public_video_metrics(vid)
            if pub:
                video_metrics[vid] = pub

    # Optional YouTube Analytics API v2 retention metrics (last 28 days)
    if yt_analytics is not None and diagnostics["api_read_ok"]:
        try:
            end_date = datetime.now(timezone.utc).date()
            start_date = end_date - timedelta(days=28)
            an_resp = yt_analytics.reports().query(
                ids="channel==MINE",
                startDate=start_date.isoformat(),
                endDate=end_date.isoformat(),
                metrics="views,estimatedMinutesWatched,averageViewDuration,averageViewPercentage,likes,comments,subscribersGained",
                dimensions="video",
                sort="-views",
                maxResults=30,
            ).execute()
            diagnostics["analytics_ok"] = True
            headers = [h["name"] for h in an_resp.get("columnHeaders") or []]
            for row in an_resp.get("rows") or []:
                row_map = dict(zip(headers, row))
                vid = row_map.get("video")
                if vid in video_metrics:
                    video_metrics[vid]["avg_view_percentage"] = row_map.get("averageViewPercentage")
                    video_metrics[vid]["avg_view_duration_sec"] = row_map.get("averageViewDuration")
                    video_metrics[vid]["subscribers_gained"] = row_map.get("subscribersGained", 0)
        except HttpError as exc:
            diagnostics["warnings"].append(
                f"YouTube Analytics API skipped ({exc.resp.status} - add yt-analytics.readonly scope to unlock retention %)"
            )
        except Exception as exc:
            diagnostics["warnings"].append(f"YouTube Analytics skipped: {exc}")

    # Mine recent comments on top/recent videos for audience demand
    if yt_data is not None and diagnostics["api_read_ok"]:
        for vid in list(video_metrics.keys())[:8]:
            if video_metrics[vid].get("comments", 0) <= 0:
                continue
            try:
                c_resp = yt_data.commentThreads().list(
                    part="snippet",
                    videoId=vid,
                    maxResults=10,
                    order="relevance",
                    textFormat="plainText",
                ).execute()
                comments = []
                for th in c_resp.get("items") or []:
                    txt = (((th.get("snippet") or {}).get("topLevelComment") or {}).get("snippet") or {}).get("textDisplay", "")
                    if txt:
                        comments.append(txt[:200])
                if comments:
                    video_comments[vid] = comments
            except Exception:
                pass

    return video_metrics, video_comments, diagnostics


def sync_and_classify_videos(
    published_state: Dict[str, Any],
    video_metrics: Dict[str, Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Merge live YouTube metrics into state and classify each video's performance tier."""
    now = datetime.now(timezone.utc)
    by_id = {v["video_id"]: v for v in published_state.get("videos", []) if v.get("video_id")}

    # Ensure discovered channel videos are also tracked
    for vid, m in video_metrics.items():
        if vid not in by_id:
            dur = float(m.get("duration_sec") or 0.0)
            inferred_format = "short" if (0 < dur <= 60 or "#shorts" in (m.get("title") or "").lower()) else "long"
            record = {
                "video_id": vid,
                "format": inferred_format,
                "title": m.get("title", ""),
                "description": m.get("description", ""),
                "tags": m.get("tags", []),
                "source_headline": m.get("title", ""),
                "source_url": "",
                "voice": "",
                "hook_style": "",
                "topic_keywords": re.findall(r"\b[A-Za-z]{4,}\b", (m.get("title") or "").lower())[:5],
                "duration_sec": dur,
                "quality_score": 0,
                "published_at": m.get("published_at") or utc_now_iso(),
                "metrics": {},
                "performance_tier": "NEW",
                "metadata_revisions": 0,
                "last_optimized_at": "",
                "engagement_comment_posted": False,
                "thumbnail_updated": False,
                "actions_taken": [],
            }
            published_state["videos"].append(record)
            by_id[vid] = record

    vph_list: List[float] = []
    views_list: List[int] = []

    for record in published_state["videos"]:
        vid = record["video_id"]
        live = video_metrics.get(vid)
        if live:
            if live.get("title"):
                record["title"] = live["title"]
            if live.get("description"):
                record["description"] = live["description"][:2000]
            if live.get("tags"):
                record["tags"] = live["tags"][:20]
            if live.get("published_at"):
                record["published_at"] = live["published_at"]
            if live.get("duration_sec"):
                record["duration_sec"] = live["duration_sec"]

            pub_dt = _parse_iso_dt(record.get("published_at") or "") or now
            age_hours = max(1.0, (now - pub_dt).total_seconds() / 3600.0)
            views = int(live.get("views", 0))
            likes = int(live.get("likes", 0))
            comments = int(live.get("comments", 0))
            vph = round(views / age_hours, 2)
            eng_rate = round((likes + comments * 3) / max(views, 1), 4)

            record["metrics"] = {
                "views": views,
                "likes": likes,
                "comments": comments,
                "age_hours": round(age_hours, 1),
                "views_per_hour": vph,
                "engagement_rate": eng_rate,
                "avg_view_percentage": live.get("avg_view_percentage"),
                "subscribers_gained": live.get("subscribers_gained", 0),
                "checked_at": utc_now_iso(),
            }
            views_list.append(views)
            vph_list.append(vph)

    median_views = statistics.median(views_list) if views_list else 0
    median_vph = statistics.median(vph_list) if vph_list else 0.0

    top_record = None
    for record in published_state["videos"]:
        m = record.get("metrics") or {}
        views = int(m.get("views") or 0)
        vph = float(m.get("views_per_hour") or 0.0)
        age = float(m.get("age_hours") or 0.0)

        if top_record is None or views > int((top_record.get("metrics") or {}).get("views") or 0):
            top_record = record

        if not m.get("checked_at"):
            record["performance_tier"] = "NEW"
        else:
            # Compare against peers (excluding self when >= 2 videos so a single breakout doesn't mask itself)
            peer_views = [v for v in views_list if v != views] if len(views_list) >= 2 else views_list
            peer_vph = [p for p in vph_list if p != vph] if len(vph_list) >= 2 else vph_list
            base_views = statistics.median(peer_views) if peer_views else median_views
            base_vph = statistics.median(peer_vph) if peer_vph else median_vph

            if (
                views >= max(300, int(base_views * 2.5))
                or (age <= 72 and vph >= max(15.0, base_vph * 2.5))
                or views >= 2500
            ):
                record["performance_tier"] = "VIRAL_BREAKOUT"
            elif views >= max(120, int(base_views * 1.4)) or vph >= max(6.0, base_vph * 1.4):
                record["performance_tier"] = "OUTPERFORMING"
            elif 6.0 <= age <= 96.0 and views < max(40, int(median_views * 0.5)):
                record["performance_tier"] = "STALLED_NEW"
            elif age > 96.0 and views < max(80, int(median_views * 0.6)):
                record["performance_tier"] = "UNDERPERFORMING"
            else:
                record["performance_tier"] = "STEADY"

    summary = {
        "total_tracked": len(published_state["videos"]),
        "median_views": int(median_views),
        "median_views_per_hour": round(float(median_vph), 2),
        "top_video_id": top_record["video_id"] if top_record else "",
        "top_video_title": top_record["title"] if top_record else "",
    }
    return published_state["videos"], summary


def _can_optimize_metadata(record: Dict[str, Any]) -> bool:
    if int(record.get("metadata_revisions") or 0) >= 3:
        return False
    last_opt = _parse_iso_dt(record.get("last_optimized_at") or "")
    if last_opt and (datetime.now(timezone.utc) - last_opt) < timedelta(hours=24):
        return False
    return True


def _generate_optimized_metadata(
    record: Dict[str, Any],
    top_video_id: str,
    strategy: Dict[str, Any],
) -> Tuple[str, str, List[str]]:
    """Generate a stronger CTR title, SEO description, and tags for an underperforming video."""
    old_title = record.get("title") or record.get("source_headline") or "Entertainment Update"
    fmt = record.get("format", "short")
    promo = f"\n\nWatch our trending story: https://www.youtube.com/watch?v={top_video_id}" if top_video_id and top_video_id != record["video_id"] else ""

    llm = generate_json(
        "You are a YouTube CTR and SEO specialist. Rewrite underperforming metadata to maximize curiosity and search discovery without clickbait lies. Return raw JSON.",
        f"""Rewrite this YouTube {fmt} video metadata that is getting low impressions/views.
Current title: {old_title}
Current description: {(record.get('description') or '')[:500]}
Winning channel keywords: {', '.join(strategy.get('winning_keywords', [])[:8])}

Rules:
- For 'short', keep core title <= 72 chars and end with ' #Shorts' (max 95 chars total).
- For 'long', keep title <= 85 chars.
- Return JSON: {{"new_title": "...", "new_description": "...", "new_tags": ["tag1", ...]}}""",
        temperature=0.75,
    )
    if llm and llm.get("new_title"):
        new_title = str(llm["new_title"]).strip()
        if fmt == "short" and "#shorts" not in new_title.lower():
            new_title = f"{new_title[:86].rstrip()} #Shorts"
        new_title = new_title[:100]
        new_desc = (str(llm.get("new_description") or record.get("description") or old_title).strip() + promo)[:4900]
        new_tags = [str(t).strip() for t in (llm.get("new_tags") or record.get("tags") or []) if str(t).strip()][:15]
        if new_title != old_title:
            return new_title, new_desc, new_tags

    # Deterministic CTR upgrade fallback
    core = re.sub(r"#shorts", "", old_title, flags=re.IGNORECASE).strip(" .:-!?")
    prefix = "Why Everyone Is Talking About: " if not core.lower().startswith("why ") else "The Truth Behind: "
    candidate = f"{prefix}{core}"[:78].rstrip()
    new_title = f"{candidate} #Shorts"[:100] if fmt == "short" else candidate[:95]
    new_desc = ((record.get("description") or core) + promo + "\n\n#GossipHub #EntertainmentNews #Viral")[:4900]
    new_tags = list(dict.fromkeys((record.get("tags") or []) + ["gossip hub", "viral", "celebrity news", "trending"]))[:15]
    return new_title, new_desc, new_tags


def _generate_engagement_comment(record: Dict[str, Any], top_video_id: str) -> str:
    title = record.get("title") or "this story"
    llm = generate_json(
        "You write short, engaging YouTube pinned comments that spark replies and debate. Return JSON: {\"comment\": \"...\"}",
        f"Write a 1-2 sentence engaging creator comment asking viewers their opinion on: {title}",
        temperature=0.8,
    )
    base = (llm or {}).get("comment") or f"Wait—whose side are you on with {title[:60]}? Drop your honest take below!"
    if top_video_id and top_video_id != record["video_id"]:
        base += f"\n\nMore trending drama: https://www.youtube.com/watch?v={top_video_id}"
    return base[:500]


def _update_strategy_from_performance(
    videos: List[Dict[str, Any]],
    video_comments: Dict[str, List[str]],
    strategy: Dict[str, Any],
    summary: Dict[str, Any],
) -> List[str]:
    """Learn from real metrics to update voices, winning keywords, avoid keywords, and follow-ups."""
    notes: List[str] = []
    strategy["channel_summary"] = summary

    # 1. Aggregate voice performance
    voice_stats: Dict[str, List[float]] = {}
    kw_scores: Dict[str, List[float]] = {}
    for v in videos:
        m = v.get("metrics") or {}
        if not m.get("checked_at"):
            continue
        score = float(m.get("views_per_hour") or 0.0) + float(m.get("engagement_rate") or 0.0) * 500.0
        voice = v.get("voice")
        if voice:
            voice_stats.setdefault(voice, []).append(score)
        for kw in v.get("topic_keywords") or []:
            kw_l = str(kw).lower().strip()
            if len(kw_l) >= 4:
                kw_scores.setdefault(kw_l, []).append(score)

    if voice_stats:
        perf_map = {}
        for voice, scores in voice_stats.items():
            perf_map[voice] = {
                "samples": len(scores),
                "avg_score": round(sum(scores) / len(scores), 2),
            }
        strategy["voice_performance"] = perf_map
        notes.append(f"Updated voice performance across {len(perf_map)} voice(s)")

    if kw_scores:
        ranked_kw = sorted(
            ((kw, sum(vals) / len(vals), len(vals)) for kw, vals in kw_scores.items()),
            key=lambda x: x[1],
            reverse=True,
        )
        winners = [kw for kw, _, _ in ranked_kw[:10]]
        if winners:
            merged = list(dict.fromkeys(winners + strategy.get("winning_keywords", [])))[:15]
            strategy["winning_keywords"] = merged
            notes.append(f"Top keywords updated: {', '.join(winners[:5])}")

    # 2. Queue viral breakout follow-ups
    existing_topics = {
        (q.get("source_video_id"), q.get("topic", "").lower())
        for q in strategy.get("queued_followups", [])
    }
    for v in videos:
        if v.get("performance_tier") == "VIRAL_BREAKOUT":
            topic = re.sub(r"#shorts", "", v.get("title") or "", flags=re.IGNORECASE).strip()
            key = (v["video_id"], topic.lower())
            if topic and key not in existing_topics:
                strategy["queued_followups"].append(
                    {
                        "id": str(uuid.uuid4())[:8],
                        "topic": topic,
                        "reason": f"VIRAL_BREAKOUT ({v['metrics'].get('views', 0)} views)",
                        "source_video_id": v["video_id"],
                        "format": "long" if v.get("format") == "short" else "short",
                        "comments_hint": (video_comments.get(v["video_id"]) or [])[:2],
                        "created_at": utc_now_iso(),
                        "consumed": False,
                    }
                )
                existing_topics.add(key)
                notes.append(f"Queued follow-up for viral breakout {v['video_id']}")

    strategy["queued_followups"] = strategy.get("queued_followups", [])[-15:]
    return notes


def _dispatch_github_workflow(workflow_file: str) -> Tuple[bool, str]:
    """Trigger a GitHub Actions workflow via free built-in GITHUB_TOKEN on viral breakouts."""
    repo = os.getenv("GITHUB_REPOSITORY")
    token = os.getenv("GITHUB_TOKEN")
    ref = os.getenv("GITHUB_REF_NAME") or "main"
    if not (repo and token):
        return False, "GITHUB_REPOSITORY or GITHUB_TOKEN not set"

    url = f"https://api.github.com/repos/{repo}/actions/workflows/{workflow_file}/dispatches"
    try:
        resp = requests.post(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            json={"ref": ref},
            timeout=15,
        )
        if resp.status_code == 204:
            return True, f"Dispatched {workflow_file} on {ref}"
        return False, f"Dispatch HTTP {resp.status_code}: {resp.text[:200]}"
    except Exception as exc:
        return False, f"Dispatch error: {exc}"


def run_performance_agent(dry_run: bool = False) -> Dict[str, Any]:
    """Run full metrics collection, analysis, and autonomous action execution."""
    print(f"[PERF-AGENT] Starting autonomous performance & growth cycle (dry_run={dry_run})...", flush=True)
    published_state = load_published()
    strategy = load_strategy()

    yt_data, yt_analytics, auth_notes = _build_youtube_clients()
    video_metrics, video_comments, diagnostics = collect_metrics_and_comments(yt_data, yt_analytics, published_state)
    diagnostics["warnings"].extend(auth_notes)

    videos, summary = sync_and_classify_videos(published_state, video_metrics)
    actions_executed: List[Dict[str, Any]] = []
    top_vid = summary.get("top_video_id", "")

    # Track quota-safe limits per run (YouTube Data API free quota = 10,000 units/day; videos.update = 50 units)
    metadata_edits_this_run = 0
    comments_posted_this_run = 0
    thumbs_updated_this_run = 0

    for record in sorted(videos, key=lambda r: float((r.get("metrics") or {}).get("age_hours") or 9999)):
        vid = record["video_id"]
        tier = record.get("performance_tier", "NEW")

        # Action 1: Optimize stalled or underperforming video metadata
        if (
            tier in ("STALLED_NEW", "UNDERPERFORMING")
            and _can_optimize_metadata(record)
            and metadata_edits_this_run < 3
            and yt_data is not None
            and diagnostics.get("api_write_possible", False)
        ):
            new_title, new_desc, new_tags = _generate_optimized_metadata(record, top_vid, strategy)
            if dry_run:
                actions_executed.append({"video_id": vid, "action": "optimize_video_metadata (dry_run)", "new_title": new_title})
                metadata_edits_this_run += 1
            else:
                try:
                    # Fetch current categoryId safely
                    cat_id = (video_metrics.get(vid) or {}).get("category_id") or "24"
                    yt_data.videos().update(
                        part="snippet",
                        body={
                            "id": vid,
                            "snippet": {
                                "title": new_title,
                                "description": new_desc,
                                "tags": new_tags,
                                "categoryId": cat_id,
                            },
                        },
                    ).execute()
                    record["title"] = new_title
                    record["description"] = new_desc[:2000]
                    record["tags"] = new_tags
                    record["metadata_revisions"] = int(record.get("metadata_revisions") or 0) + 1
                    record["last_optimized_at"] = utc_now_iso()
                    record.setdefault("actions_taken", []).append(f"{utc_now_iso()}: optimized metadata -> {new_title}")
                    actions_executed.append({"video_id": vid, "action": "optimize_video_metadata", "new_title": new_title})
                    metadata_edits_this_run += 1
                except HttpError as exc:
                    diagnostics["warnings"].append(f"videos.update failed for {vid} ({exc.resp.status}): {exc._get_reason()}")
                    if exc.resp.status in (401, 403):
                        diagnostics["api_write_possible"] = False

        # Action 2: Post creator engagement comment on recent videos lacking one
        age_hours = float((record.get("metrics") or {}).get("age_hours") or 0.0)
        if (
            not record.get("engagement_comment_posted")
            and 0 < age_hours <= 72
            and comments_posted_this_run < 2
            and yt_data is not None
            and diagnostics.get("api_write_possible", False)
        ):
            comment_text = _generate_engagement_comment(record, top_vid)
            if dry_run:
                actions_executed.append({"video_id": vid, "action": "post_engagement_comment (dry_run)", "comment": comment_text[:80]})
                comments_posted_this_run += 1
            else:
                try:
                    yt_data.commentThreads().insert(
                        part="snippet",
                        body={
                            "snippet": {
                                "videoId": vid,
                                "topLevelComment": {"snippet": {"textOriginal": comment_text}},
                            }
                        },
                    ).execute()
                    record["engagement_comment_posted"] = True
                    record.setdefault("actions_taken", []).append(f"{utc_now_iso()}: posted engagement comment")
                    actions_executed.append({"video_id": vid, "action": "post_engagement_comment", "video_id": vid})
                    comments_posted_this_run += 1
                except HttpError as exc:
                    diagnostics["warnings"].append(f"commentThreads.insert skipped for {vid}: {exc._get_reason()}")

        # Action 3: Refresh custom thumbnail for underperforming long-form videos
        if (
            record.get("format") == "long"
            and tier in ("STALLED_NEW", "UNDERPERFORMING")
            and not record.get("thumbnail_updated")
            and thumbs_updated_this_run < 1
            and yt_data is not None
            and diagnostics.get("api_write_possible", False)
        ):
            thumb_path = ROOT_DIR / "work" / f"refresh_thumb_{vid}.jpg"
            if dry_run:
                actions_executed.append({"video_id": vid, "action": "generate_and_set_thumbnail (dry_run)"})
                thumbs_updated_this_run += 1
            else:
                try:
                    create_viral_thumbnail(record.get("title") or "Trending Update", thumb_path, badge_text="MUST WATCH")
                    yt_data.thumbnails().set(
                        videoId=vid,
                        media_body=MediaFileUpload(str(thumb_path), mimetype="image/jpeg"),
                    ).execute()
                    record["thumbnail_updated"] = True
                    record.setdefault("actions_taken", []).append(f"{utc_now_iso()}: updated custom thumbnail")
                    actions_executed.append({"video_id": vid, "action": "generate_and_set_thumbnail"})
                    thumbs_updated_this_run += 1
                except HttpError as exc:
                    diagnostics["warnings"].append(f"thumbnails.set skipped for {vid}: {exc._get_reason()}")
                finally:
                    thumb_path.unlink(missing_ok=True)

    # Action 4: Learn & update viral_strategy.json
    strategy_notes = _update_strategy_from_performance(videos, video_comments, strategy, summary)
    for note in strategy_notes:
        actions_executed.append({"video_id": "CHANNEL", "action": "update_viral_strategy", "detail": note})

    # Action 5: Trigger follow-up workflow if an unconsumed viral breakout follow-up is queued
    pending_followups = [q for q in strategy.get("queued_followups", []) if not q.get("consumed")]
    last_dispatch = _parse_iso_dt(strategy.get("last_bonus_dispatch_utc") or "")
    cooldown_ok = not last_dispatch or (datetime.now(timezone.utc) - last_dispatch) >= timedelta(hours=12)
    if pending_followups and cooldown_ok:
        target_wf = "run_long.yml" if pending_followups[0].get("format") == "long" else "test1.yml"
        if dry_run:
            actions_executed.append({"video_id": pending_followups[0].get("source_video_id"), "action": f"trigger_growth_workflow ({target_wf}, dry_run)"})
        else:
            ok, msg = _dispatch_github_workflow(target_wf)
            actions_executed.append({"video_id": pending_followups[0].get("source_video_id"), "action": "trigger_growth_workflow", "ok": ok, "detail": msg})
            if ok:
                strategy["last_bonus_dispatch_utc"] = utc_now_iso()

    if not dry_run:
        save_published(published_state)
        save_strategy(strategy)

    # Write Markdown audit report
    report_lines = [
        "# Gossip Hub Autonomous Performance & Growth Report",
        f"- **Run UTC**: `{utc_now_iso()}`",
        f"- **Dry Run**: `{dry_run}`",
        f"- **Tracked Videos**: `{summary['total_tracked']}` | **Median Views**: `{summary['median_views']}` | **Median Views/hr**: `{summary['median_views_per_hour']}`",
        f"- **Top Video**: `{summary.get('top_video_id') or 'N/A'}` — {summary.get('top_video_title') or 'N/A'}",
        "",
        "## Actions Taken",
    ]
    if actions_executed:
        for act in actions_executed:
            report_lines.append(f"- `{act.get('action')}` (`{act.get('video_id')}`): {act.get('new_title') or act.get('detail') or act.get('comment') or 'completed'}")
    else:
        report_lines.append("- No direct metadata/comment mutations triggered this cycle.")

    if diagnostics["warnings"]:
        report_lines.append("\n## Diagnostics & Scope Notes")
        for w in dict.fromkeys(diagnostics["warnings"]):
            report_lines.append(f"- {w}")

    report_lines.append("\n## Recent Video Snapshots")
    for v in sorted(videos, key=lambda r: r.get("published_at") or "", reverse=True)[:10]:
        m = v.get("metrics") or {}
        report_lines.append(
            f"- `{v['video_id']}` [{v.get('performance_tier')}] **{v.get('title', '')[:70]}** — "
            f"{m.get('views', 0)} views, {m.get('likes', 0)} likes, {m.get('comments', 0)} comments ({m.get('views_per_hour', 0)} v/h)"
        )

    report_text = "\n".join(report_lines) + "\n"
    if not dry_run:
        REPORT_FILE.write_text(report_text, encoding="utf-8")
    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_path:
        try:
            with open(summary_path, "a", encoding="utf-8") as fh:
                fh.write(report_text + "\n")
        except Exception:
            pass

    print(report_text, flush=True)
    return {"summary": summary, "actions": actions_executed, "warnings": diagnostics["warnings"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run Gossip Hub YouTube Performance & Growth Agent")
    parser.add_argument("--dry-run", action="store_true", help="Analyze and plan actions without modifying YouTube or saving state")
    args = parser.parse_args()
    run_performance_agent(dry_run=args.dry_run)

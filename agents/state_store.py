"""Persistent JSON state store for the Pre-Publish and Performance agents."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

STATE_DIR = Path(__file__).resolve().parent.parent / "agent_state"
PUBLISHED_FILE = STATE_DIR / "published_videos.json"
STRATEGY_FILE = STATE_DIR / "viral_strategy.json"
REPORT_FILE = STATE_DIR / "latest_report.md"


DEFAULT_PUBLISHED: dict[str, Any] = {
    "schema_version": 1,
    "channel_id": "",
    "last_updated_utc": "",
    "videos": [],
}

DEFAULT_STRATEGY: dict[str, Any] = {
    "schema_version": 1,
    "last_updated_utc": "",
    "preferred_voices": {
        "short": [
            "en-US-AndrewMultilingualNeural",
            "en-US-AriaNeural",
            "en-US-GuyNeural",
        ],
        "long": [
            "en-US-BrianNeural",
            "en-US-JennyNeural",
            "en-US-AndrewMultilingualNeural",
        ],
    },
    "voice_rates": {"short": "+8%", "long": "+2%"},
    "voice_performance": {},
    "winning_keywords": [
        "shocking",
        "revealed",
        "secret",
        "drama",
        "viral",
        "exclusive",
        "breakup",
        "feud",
        "controversy",
    ],
    "avoid_keywords": [],
    "winning_hook_styles": ["curiosity_gap", "shock_reveal", "contrarian_twist"],
    "title_guidelines": [
        "Lead with the celebrity/entity name or shocking contrast",
        "Keep core title under 65 characters for mobile CTR; append #Shorts for Shorts",
        "Create an open curiosity loop without lying",
    ],
    "target_duration": {
        "short_min_sec": 18,
        "short_max_sec": 56,
        "long_min_sec": 65,
        "long_max_sec": 240,
    },
    "queued_followups": [],
    "best_upload_hours_utc": [1, 12, 15, 21],
    "last_bonus_dispatch_utc": "",
    "channel_summary": {
        "total_tracked": 0,
        "median_views": 0,
        "median_views_per_hour": 0.0,
        "top_video_id": "",
        "top_video_title": "",
    },
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _read_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        return json.loads(json.dumps(default))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return json.loads(json.dumps(default))


def _write_json(path: Path, data: dict[str, Any]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    data["last_updated_utc"] = utc_now_iso()
    tmp_path = path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp_path.replace(path)


def load_published() -> dict[str, Any]:
    data = _read_json(PUBLISHED_FILE, DEFAULT_PUBLISHED)
    data.setdefault("videos", [])
    return data


def save_published(data: dict[str, Any]) -> None:
    # Keep newest 250 records so the tracked JSON stays lightweight in Git.
    videos = data.get("videos", [])
    if len(videos) > 250:
        data["videos"] = videos[-250:]
    _write_json(PUBLISHED_FILE, data)


def load_strategy() -> dict[str, Any]:
    data = _read_json(STRATEGY_FILE, DEFAULT_STRATEGY)
    for key, val in DEFAULT_STRATEGY.items():
        data.setdefault(key, json.loads(json.dumps(val)))
    return data


def save_strategy(data: dict[str, Any]) -> None:
    _write_json(STRATEGY_FILE, data)


def _normalize_tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]{4,}", (text or "").lower())
    stop = {"with", "from", "that", "this", "what", "about", "after", "into", "over", "news", "update", "shorts"}
    return {w for w in words if w not in stop}


def is_story_already_published(headline: str, source_url: str = "") -> bool:
    """Check persistent Git-tracked history to prevent duplicate stories across runners."""
    data = load_published()
    norm_url = (source_url or "").strip().rstrip("/").lower()
    cand_norm = re.sub(r"\s+", " ", (headline or "").strip().lower())
    cand_tokens = _normalize_tokens(headline)

    for item in data.get("videos", []):
        existing_url = (item.get("source_url") or "").strip().rstrip("/").lower()
        if norm_url and existing_url and norm_url == existing_url:
            return True
        existing_headline = re.sub(r"\s+", " ", (item.get("source_headline") or "").strip().lower())
        existing_title = re.sub(r"\s+", " ", (item.get("title") or "").strip().lower())
        if cand_norm and (cand_norm == existing_headline or cand_norm == existing_title):
            return True
        existing_tokens = _normalize_tokens(item.get("source_headline") or item.get("title") or "")
        if cand_tokens and existing_tokens:
            overlap = len(cand_tokens & existing_tokens) / max(len(cand_tokens), 1)
            if overlap >= 0.72:
                return True
    return False


def record_published_video(
    *,
    video_id: str,
    video_format: str,
    title: str,
    description: str,
    tags: list[str],
    source_headline: str,
    source_url: str = "",
    voice: str = "",
    hook_style: str = "",
    topic_keywords: list[str] | None = None,
    duration_sec: float = 0.0,
    quality_score: int = 0,
    script_lines: list[str] | None = None,
    followup_id: str = "",
) -> None:
    """Persist metadata about a newly uploaded YouTube video for Agent 2 tracking."""
    if not video_id:
        return
    data = load_published()
    videos = data.get("videos", [])
    for existing in videos:
        if existing.get("video_id") == video_id:
            return

    record = {
        "video_id": video_id,
        "format": video_format,
        "title": title,
        "description": description[:2000],
        "tags": tags[:20],
        "source_headline": source_headline,
        "source_url": source_url,
        "voice": voice,
        "hook_style": hook_style,
        "topic_keywords": topic_keywords or [],
        "duration_sec": round(float(duration_sec or 0.0), 2),
        "quality_score": int(quality_score),
        "script_preview": " | ".join((script_lines or [])[:3])[:400],
        "published_at": utc_now_iso(),
        "metrics": {
            "views": 0,
            "likes": 0,
            "comments": 0,
            "views_per_hour": 0.0,
            "engagement_rate": 0.0,
            "avg_view_percentage": None,
            "checked_at": "",
        },
        "performance_tier": "NEW",
        "metadata_revisions": 0,
        "last_optimized_at": "",
        "engagement_comment_posted": False,
        "thumbnail_updated": False,
        "actions_taken": [],
    }
    videos.append(record)
    data["videos"] = videos
    save_published(data)

    if followup_id:
        strategy = load_strategy()
        for item in strategy.get("queued_followups", []):
            if item.get("id") == followup_id:
                item["consumed"] = True
                item["consumed_video_id"] = video_id
                item["consumed_at"] = utc_now_iso()
        save_strategy(strategy)

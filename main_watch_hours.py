"""Dedicated Watch-Hours Long-Form YouTube Pipeline (8-12 min High-Retention Format).

Designed specifically to accelerate reaching 4,000 YouTube watch hours within a year:
- Cold-open pattern-interrupt hook (first 15-20s) + open retention loop
- Multi-story deep-dive roundup (default: 4 stories) OR single-story deep dive
- Mid-video curiosity bridges, progress bar, chapter cards, and engagement prompts
- Auto-generated YouTube Chapters (computed from exact measured audio durations)
- High-CTR SEO title, keyword-rich description above the fold, 15 tags, and hashtags
- Dynamic Ken Burns alternating motion + real photos + neural TTS + ducked BGM
- Pre-Publish QA gate + persistent tracking in agent_state/ for viral_growth_agent
"""

from __future__ import annotations

import argparse
import html
import json
import os
import random
import re
import shutil
import subprocess
import textwrap
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

from agents.image_fetcher import fetch_real_image_bytes
from agents.llm_client import generate_json
from agents.pre_publish_agent import (
    audit_and_repair_video,
    clean_text,
    fetch_google_news_rss,
    rank_candidate_articles,
    select_voice_profile,
)
from agents.state_store import load_strategy, record_published_video
from agents.thumbnail import create_viral_thumbnail
from agents.voice_engine import clean_speech_text, synthesize_line

# ---------------- CONFIG ----------------
NEWS_API_KEY = os.getenv("NEWS_API_KEY")
GNEWS_API_KEY = os.getenv("GNEWS_API_KEY")
PEXELS_API_KEY = os.getenv("PEXELS_API_KEY")

YT_CLIENT_ID = os.getenv("YT_CLIENT_ID")
YT_CLIENT_SECRET = os.getenv("YT_CLIENT_SECRET")
YT_REFRESH_TOKEN = os.getenv("YT_REFRESH_TOKEN")

WORKDIR = Path("work_watch_hours")
WORKDIR.mkdir(exist_ok=True)
LAST_FILE = WORKDIR / "last_watch_hours_titles.txt"
SUMMARY_FILE = WORKDIR / "watch_hours_summary.json"

VIDEO_W, VIDEO_H = 1920, 1080
FPS = 24
TARGET_MIN_WORDS = 1150  # ~8 min at ~145 wpm
TARGET_MAX_WORDS = 1750  # ~12 min at ~145 wpm
COMMON_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".gif")


def log(*args: Any) -> None:
    print("[WATCH-HOURS]", *args, flush=True)


# ---------------- Duplicate Filter ----------------
def _has_uploaded_local(title: str) -> bool:
    if not LAST_FILE.exists():
        return False
    try:
        content = LAST_FILE.read_text(encoding="utf-8").lower()
        return title.strip().lower() in content
    except Exception:
        return False


def _save_uploaded_local(titles: List[str]) -> None:
    with open(LAST_FILE, "a", encoding="utf-8") as f:
        for t in titles:
            f.write(t.strip() + "\n")


# ---------------- News Fetching ----------------
def _fetch_newsapi() -> List[Dict[str, Any]]:
    if not NEWS_API_KEY:
        return []
    try:
        url = f"https://newsapi.org/v2/top-headlines?category=entertainment&pageSize=25&apiKey={NEWS_API_KEY}"
        r = requests.get(url, timeout=20)
        r.raise_for_status()
        return r.json().get("articles", [])
    except Exception as exc:
        log(f"NewsAPI fetch failed: {exc}")
        return []


def _fetch_gnews() -> List[Dict[str, Any]]:
    if not GNEWS_API_KEY:
        return []
    try:
        url = f"https://gnews.io/api/v4/top-headlines?topic=entertainment&lang=en&max=20&token={GNEWS_API_KEY}"
        r = requests.get(url, timeout=20)
        r.raise_for_status()
        return r.json().get("articles", [])
    except Exception as exc:
        log(f"GNews fetch failed: {exc}")
        return []


def _fetch_article_lead(url: str) -> str:
    if not url or not url.startswith(("http://", "https://")):
        return ""
    try:
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            )
        }
        r = requests.get(url, headers=headers, timeout=10)
        r.raise_for_status()
        for pat in (
            r'og:description["\']\s*content=["\']([^"\']+)["\']',
            r'<meta\s+name=["\']description["\']\s+content=["\']([^"\']+)["\']',
        ):
            m = re.search(pat, r.text, re.IGNORECASE)
            if m:
                return clean_text(html.unescape(m.group(1)))
    except Exception:
        pass
    return ""


def _valid_image_url(url: str) -> bool:
    if not url:
        return False
    low = url.lower()
    if any(low.endswith(ext) for ext in COMMON_IMAGE_EXTENSIONS):
        return True
    return any(p in low for p in ("/image/", "/images/", "/photo/", "/photos/", "/img/", "image.", "photo."))


def collect_top_stories(count: int = 4) -> List[Dict[str, Any]]:
    """Fetch, deduplicate, and rank the top viral entertainment stories."""
    raw: List[Dict[str, Any]] = []
    raw.extend(_fetch_newsapi())
    raw.extend(_fetch_gnews())
    raw.extend(fetch_google_news_rss(limit=20))

    if not raw:
        raise RuntimeError("No entertainment articles fetched from any source.")

    ranked = rank_candidate_articles(raw, extra_duplicate_fn=_has_uploaded_local, require_image=True)
    if len(ranked) < count:
        # Backfill with ranked articles that may lack a direct image URL (image fetcher handles fallback)
        seen_titles = {clean_text(a.get("title") or "").lower() for a in ranked}
        fallback_ranked = rank_candidate_articles(raw, extra_duplicate_fn=_has_uploaded_local, require_image=False)
        for art in fallback_ranked:
            t_low = clean_text(art.get("title") or "").lower()
            if t_low not in seen_titles:
                ranked.append(art)
                seen_titles.add(t_low)

    selected: List[Dict[str, Any]] = []
    used_tokens: List[set[str]] = []

    for art in ranked:
        if len(selected) >= count:
            break
        title = clean_text(art.get("title") or "")
        if not title or len(title) < 18:
            continue
        # Ensure stories inside the same roundup are distinct topics
        tokens = set(re.findall(r"[a-z0-9]{4,}", title.lower()))
        if any(len(tokens & prev) / max(len(tokens), 1) >= 0.5 for prev in used_tokens if prev):
            continue

        img_url = art.get("urlToImage") or art.get("image") or ""
        if img_url and not _valid_image_url(img_url):
            img_url = ""
        url = clean_text(art.get("url") or art.get("link") or "")
        desc = clean_text(art.get("description") or "")
        lead = _fetch_article_lead(url)
        if lead:
            time.sleep(0.25)

        selected.append(
            {
                "title": title,
                "description": desc,
                "lead": lead,
                "url": url,
                "img_url": img_url,
                "viral_score": art.get("_viral_score", 0),
                "followup_id": art.get("_followup_id", ""),
            }
        )
        used_tokens.append(tokens)

    if not selected:
        raise RuntimeError("No fresh, un-uploaded entertainment stories available.")

    log(f"Selected {len(selected)} ranked stories for watch-hours deep dive:")
    for i, s in enumerate(selected, 1):
        log(f"  #{i} (score={s['viral_score']}): {s['title'][:75]}")
    return selected


# ---------------- Script & SEO Package Generation ----------------
def _format_timestamp(seconds: float) -> str:
    total = max(0, int(seconds))
    mins, secs = divmod(total, 60)
    hrs, mins = divmod(mins, 60)
    if hrs > 0:
        return f"{hrs}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def _build_fallback_package(stories: List[Dict[str, Any]], mode: str) -> Dict[str, Any]:
    """Guaranteed high-retention fallback package if LLM APIs are unavailable."""
    lead_story = stories[0]
    lead_name = lead_story["title"][:48].rstrip(" .,;:!?")
    if mode == "roundup" and len(stories) >= 2:
        title = f"{lead_name}... & {len(stories)-1} Biggest Celebrity Stories Today"[:72]
    else:
        title = f"The FULL Truth Behind: {lead_name} (Deep Dive)"[:72]

    segments: List[Dict[str, Any]] = []
    # Cold-open hook
    segments.append(
        {
            "chapter_label": "HOOK",
            "chapter_title": "The Biggest Twist Today",
            "story_index": 0,
            "narration": (
                f"Everything Hollywood thought it knew just flipped upside down. "
                f"Starting with {lead_story['title']}, insiders are rushing to explain what really happened behind closed doors. "
                f"Stay until the very end, because the final story in today's breakdown has fans completely split in the comments."
            ),
            "image_source": "article",
            "search_query": lead_story["title"][:40],
            "caption": f"TODAY: {lead_story['title'][:65]}",
        }
    )

    for idx, st in enumerate(stories, start=1):
        body = st["lead"] or st["description"] or "Multiple insiders are pointing to sudden developments behind the scenes."
        segments.append(
            {
                "chapter_label": f"STORY {idx} OF {len(stories)}",
                "chapter_title": st["title"][:45].rstrip(".,;:"),
                "story_index": idx - 1,
                "narration": (
                    f"Number {idx}: {st['title']}. "
                    f"{body} "
                    f"Here is why this matters so much right now. Whenever a story like this breaks, "
                    f"social media splits into two camps almost instantly, and the details that came out next caught everyone off guard. "
                    f"Keep watching because the timeline tells a much bigger story than a single headline."
                ),
                "image_source": "article",
                "search_query": st["title"][:40],
                "caption": st["title"][:85],
            }
        )
        segments.append(
            {
                "chapter_label": f"STORY {idx} REACTION",
                "chapter_title": f"Fan Fallout: {st['title'][:32]}",
                "story_index": idx - 1,
                "narration": (
                    f"Fans across social media are flooding every thread with theories about what happens next. "
                    f"If you are enjoying these deep-dive breakdowns instead of rushed clips, hit that like button and subscribe "
                    f"so you never miss tomorrow's full report. Now let's move on — because the next update gets even wilder."
                    if idx < len(stories)
                    else f"Fans are debating whether this changes everything going forward. Drop your honest take in the comments right now."
                ),
                "image_source": "pexels",
                "search_query": random.choice(["red carpet paparazzi", "hollywood crowd lights", "entertainment studio"]),
                "caption": "Fan Reactions & What Happens Next",
            }
        )

    segments.append(
        {
            "chapter_label": "FINAL VERDICT",
            "chapter_title": "Your Turn to Decide",
            "story_index": 0,
            "narration": (
                "That wraps up today's full Gossip Hub breakdown. "
                "Which story shocked you the most today? Type your number and your opinion in the comments — I read and reply to as many as I can. "
                "Smash that like button if you made it all the way to the end, subscribe for daily deep dives, and I will see you in the next one."
            ),
            "image_source": "pexels",
            "search_query": "cinema lights microphone",
            "caption": "Comment Your Verdict & Subscribe!",
        }
    )

    tags = [
        "celebrity news",
        "entertainment news",
        "hollywood gossip",
        "gossip hub",
        "celebrity drama",
        "trending news today",
        "pop culture breakdown",
        "breaking celebrity news",
        "viral entertainment",
        "daily gossip roundup",
    ]
    for st in stories[:3]:
        words = [w for w in re.findall(r"[A-Za-z0-9']+", st["title"]) if len(w) >= 4][:2]
        if words:
            tags.append(" ".join(words).lower())

    return {
        "title": title,
        "hook_style": "curiosity_gap",
        "thumbnail_hook": "FULL TRUTH REVEALED",
        "description_intro": (
            f"Today's full celebrity news breakdown covers {lead_story['title']} "
            f"plus the biggest Hollywood developments fans are arguing about right now."
        ),
        "pinned_comment": (
            "Which story shocked you the most today — Story 1, Story 2, Story 3, or the final twist? "
            "Drop your number below and tell me why!"
        ),
        "tags": list(dict.fromkeys(tags))[:15],
        "topic_keywords": [w.lower() for w in re.findall(r"[a-z]{5,}", lead_story["title"])][:6],
        "segments": segments,
    }


def generate_watch_hours_package(
    stories: List[Dict[str, Any]],
    mode: str,
    strategy: Dict[str, Any],
) -> Dict[str, Any]:
    """Use Groq/Gemini free tier to craft a pro 8-12 min YouTube script + SEO package."""
    winning_kws = ", ".join((strategy.get("winning_keywords") or [])[:10])
    hook_styles = ", ".join((strategy.get("winning_hook_styles") or ["curiosity_gap", "shock_reveal"])[:4])
    stories_blob = json.dumps(
        [
            {
                "story_number": i + 1,
                "headline": s["title"],
                "description": s["description"][:400],
                "lead": s["lead"][:600],
            }
            for i, s in enumerate(stories)
        ],
        ensure_ascii=False,
        indent=2,
    )

    if mode == "roundup" and len(stories) >= 2:
        format_instructions = f"""
Create a MULTI-STORY DEEP-DIVE ROUNDUP covering all {len(stories)} stories below.
Structure the video for maximum Average View Duration (target 1,250 to 1,600 spoken words total -> 8.5 to 11 minutes!):
- Segment 1 (HOOK, 70-95 words): Cold-open pattern-interrupt hook starting with the MOST shocking fact. NO "Hey guys welcome back" fluff! Tease the final story with an open curiosity loop ("Stay until story #{len(stories)}, because that's the one nobody saw coming...").
- For EACH story (use 3 segments per story = Context/Hook, Deep Breakdown & Backstory, Social Media Fallout & Curiosity Bridge to the next story). Each segment should be 85-130 words of engaging, conversational, human-sounding commentary.
- Around 30% through the video, weave in one subtle, natural subscribe CTA ("If you'd rather get the full story instead of rushed 30-second clips, hit subscribe...").
- Around 65% through the video, include a direct comment-trigger question ("Pause for a second and tell me in the comments which side you're on...").
- Final segment (FINAL VERDICT, 80-110 words): Wrap-up synthesis, ask a specific debate question to drive comments, tease tomorrow's deep dive, and CTA to like + subscribe.
"""
    else:
        format_instructions = """
Create a SINGLE-STORY INVESTIGATIVE DEEP DIVE on Story #1 below (using any other stories only if clearly related, otherwise focus deeply on Story #1).
Target 1,200 to 1,550 spoken words total -> 8.5 to 10.5 minutes across 10 to 12 segments:
- Segment 1 (HOOK, 70-95 words): Cold-open shock/curiosity hook. NO slow intro! Open a loop that only closes in the final third.
- Segments 2-10 (85-135 words each): The breaking facts, timeline breakdown, what insiders noticed, why it matters, public/fan reaction, two competing theories, media industry angle, and what happens next.
- Weave in 1 natural subscribe CTA around segment 4 and 1 comment debate question around segment 7.
- Final segment (80-110 words): Strong takeaway, debate comment prompt, like + subscribe CTA.
"""

    system_prompt = (
        "You are a top 1% YouTube producer and scriptwriter specializing in celebrity/entertainment "
        "long-form videos that hit 4,000+ watch hours fast, achieve 50%+ average view duration, rank in "
        "YouTube Search & Suggested, and spark hundreds of comments and likes. "
        "Always write strictly factual-feeling, engaging commentary based on the provided news without "
        "fabricating harmful legal accusations or defamation. Never output markdown fences — return raw JSON only."
    )

    user_prompt = f"""
Channel: Gossip Hub
Goal: 4,000 watch hours (target 8.5 - 11 minutes), high CTR, high comments/likes, subscriber conversion.
Top-performing channel keywords: {winning_kws or "hollywood, celebrity drama, revealed, secret"}
Preferred hook styles: {hook_styles}

Source stories:
{stories_blob}

{format_instructions}

Return strictly valid JSON with this exact schema:
{{
  "title": "High-CTR SEO title under 70 characters, lead with strongest celebrity/hook, NO clickbait lies",
  "hook_style": "curiosity_gap | shock_reveal | contrarian_twist | insider_timeline",
  "thumbnail_hook": "2-4 ALL-CAPS words for thumbnail (e.g. 'FULL TRUTH REVEALED', 'WHO IS RIGHT?')",
  "description_intro": "2-3 keyword-rich, hooky sentences for above the fold in the YouTube description (under 300 chars)",
  "pinned_comment": "A short, debate-sparking question to pin under the video to trigger replies and likes",
  "tags": ["15 SEO tags mixing broad and long-tail search terms"],
  "topic_keywords": ["5-8 core topic/celebrity keywords"],
  "segments": [
    {{
      "chapter_label": "Short badge like 'HOOK', 'STORY 1 OF 4', 'BACKSTORY', 'FAN FALLOUT', 'FINAL VERDICT'",
      "chapter_title": "Short YouTube chapter title (3-6 words, SEO friendly)",
      "story_index": 0,
      "narration": "Engaging spoken narration text (NO stage directions, NO markdown, NO emojis)",
      "image_source": "article or pexels",
      "search_query": "2-3 word clean visual search query if pexels, else main celebrity/topic name",
      "caption": "Punchy on-screen lower-third headline (max 80 chars)"
    }}
  ]
}}
"""
    parsed = generate_json(system_prompt, user_prompt, temperature=0.72)
    if not parsed or not isinstance(parsed.get("segments"), list) or len(parsed["segments"]) < 6:
        log("LLM unavailable or returned too few segments; using structured fallback script.")
        return _build_fallback_package(stories, mode)

    # Validate & sanitize segments
    cleaned_segments: List[Dict[str, Any]] = []
    for i, seg in enumerate(parsed["segments"], start=1):
        narr = clean_speech_text(str(seg.get("narration") or ""))
        if not narr or len(narr.split()) < 12:
            continue
        story_idx = seg.get("story_index", 0)
        try:
            story_idx = max(0, min(len(stories) - 1, int(story_idx)))
        except Exception:
            story_idx = 0
        cleaned_segments.append(
            {
                "segment_index": i,
                "chapter_label": clean_text(str(seg.get("chapter_label") or f"PART {i}"))[:22].upper(),
                "chapter_title": clean_text(str(seg.get("chapter_title") or f"Part {i}"))[:55],
                "story_index": story_idx,
                "narration": narr,
                "image_source": "pexels" if str(seg.get("image_source") or "").lower() == "pexels" else "article",
                "search_query": clean_text(str(seg.get("search_query") or stories[story_idx]["title"][:35]))[:45],
                "caption": clean_text(str(seg.get("caption") or stories[story_idx]["title"][:75]))[:85],
            }
        )

    total_words = sum(len(s["narration"].split()) for s in cleaned_segments)
    log(f"Generated LLM package: '{parsed.get('title')}' | {len(cleaned_segments)} segments | {total_words} words")

    if len(cleaned_segments) < 5 or total_words < 450:
        log("LLM script too short for watch-hours target; falling back to structured deep-dive script.")
        return _build_fallback_package(stories, mode)

    title = clean_text(str(parsed.get("title") or stories[0]["title"]))[:95]
    tags = [clean_text(str(t)) for t in (parsed.get("tags") or []) if clean_text(str(t))]
    if len(tags) < 8:
        tags.extend(["celebrity news", "entertainment news", "hollywood gossip", "gossip hub", "pop culture", "viral news"])

    return {
        "title": title,
        "hook_style": clean_text(str(parsed.get("hook_style") or "curiosity_gap")),
        "thumbnail_hook": clean_text(str(parsed.get("thumbnail_hook") or "FULL BREAKDOWN"))[:28].upper(),
        "description_intro": clean_text(str(parsed.get("description_intro") or title))[:350],
        "pinned_comment": clean_text(
            str(parsed.get("pinned_comment") or "Which story surprised you the most? Drop your take below!")
        )[:400],
        "tags": list(dict.fromkeys(tags))[:15],
        "topic_keywords": [clean_text(str(k)).lower() for k in (parsed.get("topic_keywords") or []) if clean_text(str(k))][:8],
        "segments": cleaned_segments,
    }


def build_seo_description(
    package: Dict[str, Any],
    stories: List[Dict[str, Any]],
    chapter_timestamps: List[Tuple[float, str]],
) -> str:
    """Build a search- and retention-optimized YouTube description with exact chapter timestamps."""
    lines: List[str] = [
        package["description_intro"],
        "",
        "💬 JOIN THE DEBATE: " + package["pinned_comment"],
        "🔔 Subscribe to Gossip Hub for daily deep-dive celebrity & entertainment breakdowns!",
        "",
        "⏱️ CHAPTERS:",
    ]

    # YouTube requires chapters to start at 00:00 and have at least 3 entries >= 10s apart
    dedup_chapters: List[Tuple[float, str]] = []
    last_ts = -999.0
    for ts, label in chapter_timestamps:
        if not dedup_chapters:
            dedup_chapters.append((0.0, label))
            last_ts = 0.0
        elif ts - last_ts >= 12.0:
            dedup_chapters.append((ts, label))
            last_ts = ts

    for ts, label in dedup_chapters[:15]:
        lines.append(f"{_format_timestamp(ts)} {label}")

    lines.extend(["", "📰 STORIES COVERED:"])
    for i, st in enumerate(stories, 1):
        lines.append(f"{i}. {st['title']}")

    hashtags = ["#CelebrityNews", "#EntertainmentNews", "#GossipHub", "#HollywoodNews", "#PopCulture"]
    lines.extend(["", " ".join(hashtags)])
    return "\n".join(lines)[:4900]


# ---------------- Visual & Overlay Helpers ----------------
def _load_font(size: int) -> ImageFont.ImageFont:
    candidates = [
        "C:\\Windows\\Fonts\\arialbd.ttf",
        "C:\\Windows\\Fonts\\segoeuib.ttf",
        "C:\\Windows\\Fonts\\tahomabd.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/ubuntu/Ubuntu-B.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    return ImageFont.load_default()


def _fetch_pexels_landscape(query: str, index: int) -> str:
    if not PEXELS_API_KEY or not query:
        return ""
    try:
        r = requests.get(
            f"https://api.pexels.com/v1/search?query={requests.utils.quote(query)}&per_page=6&orientation=landscape",
            headers={"Authorization": PEXELS_API_KEY},
            timeout=15,
        )
        r.raise_for_status()
        photos = r.json().get("photos", [])
        if not photos:
            return ""
        chosen = random.choice(photos[: min(len(photos), 4)])
        img_url = chosen.get("src", {}).get("large2x") or chosen.get("src", {}).get("large")
        if not img_url:
            return ""
        img_r = requests.get(img_url, timeout=15)
        img_r.raise_for_status()
        out = WORKDIR / f"pexels_{index}.jpg"
        out.write_bytes(img_r.content)
        return str(out)
    except Exception as exc:
        log(f"Pexels fetch skipped ({query}): {exc}")
        return ""


def _get_segment_photo(seg: Dict[str, Any], story: Dict[str, Any], index: int) -> str:
    query = seg.get("search_query") or story["title"][:35]
    if seg.get("image_source") == "pexels" and PEXELS_API_KEY:
        pexels_path = _fetch_pexels_landscape(query, index)
        if pexels_path and Path(pexels_path).exists():
            return pexels_path

    img_bytes, _ = fetch_real_image_bytes(
        primary_url=(story.get("img_url") or "") if seg.get("image_source") == "article" else "",
        article_url=story.get("url") or "",
        headline=story.get("title") or query,
        search_query=query,
        orientation="landscape",
    )
    out = WORKDIR / f"seg_img_{index}.jpg"
    out.write_bytes(img_bytes)
    return str(out)


def _compose_landscape_slide(image_path: str) -> str:
    """Create a 1920x1080 frame with blurred backdrop + crisp centered foreground."""
    img = Image.open(image_path).convert("RGB")
    bg = img.resize((VIDEO_W, VIDEO_H), Image.LANCZOS).filter(ImageFilter.GaussianBlur(28))

    ratio = img.width / max(img.height, 1)
    target_ratio = VIDEO_W / VIDEO_H
    if ratio > target_ratio:
        fg_w = VIDEO_W
        fg_h = int(fg_w / ratio)
    else:
        fg_h = VIDEO_H
        fg_w = int(fg_h * ratio)
    fg = img.resize((fg_w, fg_h), Image.LANCZOS)
    bg.paste(fg, ((VIDEO_W - fg_w) // 2, (VIDEO_H - fg_h) // 2))

    out = WORKDIR / f"composed_{Path(image_path).name}"
    bg.save(out, quality=92)
    return str(out)


def _create_broadcast_overlay(
    caption: str,
    chapter_label: str,
    progress_ratio: float,
    index: int,
) -> str:
    """Draw glassmorphic lower-third, chapter badge, channel watermark, and progress bar."""
    overlay = Image.new("RGBA", (VIDEO_W, VIDEO_H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    # Top-left live chapter pill
    font_pill = _load_font(22)
    pill_text = f"  {chapter_label}  "
    try:
        bb = draw.textbbox((0, 0), pill_text, font=font_pill)
        pw = max(170, (bb[2] - bb[0]) + 28)
    except AttributeError:
        pw = max(180, len(pill_text) * 14)
    draw.rounded_rectangle([(56, 42), (56 + pw, 92)], radius=10, fill=(225, 16, 36, 235))
    draw.text((70, 54), pill_text.strip(), font=font_pill, fill=(255, 255, 255, 255))

    # Top-right subtle brand tag
    font_brand = _load_font(20)
    brand_text = "GOSSIP HUB • FULL BREAKDOWN"
    try:
        bbb = draw.textbbox((0, 0), brand_text, font=font_brand)
        bw = (bbb[2] - bbb[0]) + 32
    except AttributeError:
        bw = 320
    bx = VIDEO_W - bw - 56
    draw.rounded_rectangle([(bx, 42), (bx + bw, 90)], radius=10, fill=(14, 14, 22, 195))
    draw.text((bx + 16, 54), brand_text, font=font_brand, fill=(255, 215, 0, 255))

    # Lower-third glassmorphic card
    card_w, card_h = 1808, 185
    card_x = (VIDEO_W - card_w) // 2
    card_y = VIDEO_H - card_h - 46
    draw.rounded_rectangle(
        [(card_x, card_y), (card_x + card_w, card_y + card_h)],
        radius=16,
        fill=(12, 12, 20, 225),
    )
    draw.rounded_rectangle(
        [(card_x, card_y), (card_x + 12, card_y + card_h)],
        radius=16,
        fill=(235, 16, 36, 255),
    )
    draw.rectangle([(card_x + 6, card_y), (card_x + 12, card_y + card_h)], fill=(235, 16, 36, 255))

    # Caption text
    font_main = _load_font(38)
    wrapped = textwrap.wrap(caption, width=78)[:2]
    ty = card_y + (52 if len(wrapped) == 1 else 36)
    for line in wrapped:
        draw.text((card_x + 48, ty + 2), line, font=font_main, fill=(0, 0, 0, 255))
        draw.text((card_x + 46, ty), line, font=font_main, fill=(255, 255, 255, 255))
        ty += 52

    # Bottom retention progress bar
    bar_x1, bar_x2 = 0, VIDEO_W
    bar_y1, bar_y2 = VIDEO_H - 12, VIDEO_H
    draw.rectangle([(bar_x1, bar_y1), (bar_x2, bar_y2)], fill=(255, 255, 255, 55))
    fill_w = int(VIDEO_W * max(0.02, min(1.0, progress_ratio)))
    draw.rectangle([(bar_x1, bar_y1), (fill_w, bar_y2)], fill=(235, 16, 36, 255))

    out = WORKDIR / f"overlay_{index}.png"
    overlay.save(out)
    return str(out)


def _download_bgm() -> str:
    music_path = WORKDIR / "background_music.mp3"
    if music_path.exists() and music_path.stat().st_size > 100_000:
        return str(music_path)
    music_url = os.getenv("MUSIC_URL") or "https://www.soundhelix.com/examples/mp3/SoundHelix-Song-8.mp3"
    try:
        log(f"Downloading BGM from {music_url}...")
        r = requests.get(music_url, timeout=30)
        r.raise_for_status()
        music_path.write_bytes(r.content)
        return str(music_path)
    except Exception as exc:
        log(f"BGM download skipped: {exc}")
        return ""


def _get_ffmpeg_bin() -> str:
    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin:
        return ffmpeg_bin
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as exc:
        raise RuntimeError(f"FFmpeg binary not found (install ffmpeg or imageio-ffmpeg): {exc}") from exc


def _run_ffmpeg(cmd: List[str], label: str, timeout: int = 300) -> None:
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        tail = (proc.stderr or "")[-800:]
        raise RuntimeError(f"FFmpeg failed during {label}: {tail}")


def _prepare_outro_segment(ffmpeg_bin: str, out_path: Path) -> Optional[Path]:
    outro_dir = Path("Outtro")
    if not outro_dir.exists():
        return None
    vids = list(outro_dir.glob("*.mp4"))
    if not vids:
        return None
    src = random.choice(vids)
    try:
        cmd = [
            ffmpeg_bin,
            "-y",
            "-i",
            str(src),
            "-vf",
            f"scale={VIDEO_W}:{VIDEO_H}:force_original_aspect_ratio=decrease,"
            f"pad={VIDEO_W}:{VIDEO_H}:(ow-iw)/2:(oh-ih)/2,fps={FPS},format=yuv420p",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            "44100",
            "-ac",
            "2",
            str(out_path),
        ]
        _run_ffmpeg(cmd, f"outro normalize ({src.name})", timeout=120)
        return out_path if out_path.exists() and out_path.stat().st_size > 10_000 else None
    except Exception as exc:
        log(f"Outro clip skipped: {exc}")
        return None


# ---------------- Video Compiler (Native FFmpeg C Pipeline) ----------------
def build_watch_hours_video(
    package: Dict[str, Any],
    stories: List[Dict[str, Any]],
    output_path: Path,
    voice: str,
    voice_rate: str,
) -> Tuple[Optional[Path], float, List[Tuple[float, str]]]:
    """Render 1080p high-retention video via native FFmpeg (15-30x faster than MoviePy)."""
    ffmpeg_bin = _get_ffmpeg_bin()
    segments = package["segments"]
    total_segs = len(segments)
    chapter_timestamps: List[Tuple[float, str]] = []
    segment_files: List[Path] = []
    hero_img: Optional[Path] = None
    running_time = 0.0
    t_start = time.time()

    for i, seg in enumerate(segments):
        idx = i + 1
        story = stories[seg.get("story_index", 0)]
        tts_path = WORKDIR / f"tts_{idx}.mp3"

        ok, engine, clip_dur = synthesize_line(seg["narration"], tts_path, voice=voice, rate=voice_rate)
        if not ok:
            raise RuntimeError(f"TTS synthesis failed on segment {idx}")
        dur = round(max(1.5, clip_dur + 0.35), 3)
        frames = max(1, int(round(dur * FPS)))
        log(f"Seg {idx}/{total_segs} [{seg['chapter_label']}] voiced via {engine} ({clip_dur:.1f}s)")

        # Record YouTube chapter marker when chapter_label starts a new distinct block
        chapter_title = seg.get("chapter_title") or seg["chapter_label"].title()
        if not chapter_timestamps or seg["chapter_label"] != segments[i - 1]["chapter_label"]:
            chapter_timestamps.append((running_time, chapter_title))

        raw_img = _get_segment_photo(seg, story, idx)
        if hero_img is None and raw_img and Path(raw_img).exists():
            hero_img = Path(raw_img)
        composed = _compose_landscape_slide(raw_img)
        overlay_path = _create_broadcast_overlay(
            caption=seg["caption"],
            chapter_label=seg["chapter_label"],
            progress_ratio=idx / total_segs,
            index=idx,
        )

        # Native FFmpeg zoompan + alpha overlay in C (no per-frame Python resize!)
        zoom_step = 0.05 / max(frames, 1)
        if idx % 2 == 1:
            zoom_expr = f"min(1.0+{zoom_step:.7f}*on,1.05)"
        else:
            zoom_expr = f"max(1.05-{zoom_step:.7f}*on,1.0)"

        filter_complex = (
            f"[0:v]scale=2016:1134,"
            f"zoompan=z='{zoom_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
            f"d={frames}:s={VIDEO_W}x{VIDEO_H}:fps={FPS},format=yuv420p[bg];"
            f"[bg][1:v]overlay=0:0:format=auto[v];"
            f"[2:a]aresample=44100,aformat=channel_layouts=stereo,apad=whole_dur={dur:.3f}[a]"
        )

        seg_mp4 = WORKDIR / f"seg_video_{idx:02d}.mp4"
        cmd = [
            ffmpeg_bin,
            "-y",
            "-i",
            str(composed),
            "-loop",
            "1",
            "-i",
            str(overlay_path),
            "-i",
            str(tts_path),
            "-filter_complex",
            filter_complex,
            "-map",
            "[v]",
            "-map",
            "[a]",
            "-t",
            f"{dur:.3f}",
            "-r",
            str(FPS),
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            "44100",
            "-ac",
            "2",
            "-threads",
            "0",
            str(seg_mp4),
        ]
        seg_t0 = time.time()
        _run_ffmpeg(cmd, f"segment {idx}/{total_segs}", timeout=240)
        log(f"  Rendered seg {idx}/{total_segs} ({dur:.1f}s) in {time.time() - seg_t0:.1f}s")
        segment_files.append(seg_mp4)
        running_time += dur

    # Optional normalized outro clip
    outro_norm = _prepare_outro_segment(ffmpeg_bin, WORKDIR / "seg_outro.mp4")
    if outro_norm:
        log("Appending normalized Outro clip.")
        segment_files.append(outro_norm)

    # Stream-copy concatenate all segments (near-instant, no re-encode)
    concat_list = WORKDIR / "concat_list.txt"
    concat_lines = [f"file '{p.resolve().as_posix()}'" for p in segment_files]
    concat_list.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")

    concat_mp4 = WORKDIR / "concat_watch_hours.mp4"
    _run_ffmpeg(
        [
            ffmpeg_bin,
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_list),
            "-c",
            "copy",
            str(concat_mp4),
        ],
        "segment concat",
        timeout=180,
    )

    # Mix looped ducked background music WITHOUT re-encoding video (-c:v copy)
    bgm_path = _download_bgm()
    if bgm_path and Path(bgm_path).exists():
        try:
            log("Mixing soft looped background music (video stream copy)...")
            _run_ffmpeg(
                [
                    ffmpeg_bin,
                    "-y",
                    "-i",
                    str(concat_mp4),
                    "-stream_loop",
                    "-1",
                    "-i",
                    str(bgm_path),
                    "-filter_complex",
                    "[0:a]volume=1.0[vo];[1:a]aresample=44100,aformat=channel_layouts=stereo,volume=0.10[bgm];"
                    "[vo][bgm]amix=inputs=2:duration=first:dropout_transition=2:normalize=0[a]",
                    "-map",
                    "0:v",
                    "-map",
                    "[a]",
                    "-c:v",
                    "copy",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "192k",
                    "-ar",
                    "44100",
                    "-ac",
                    "2",
                    "-movflags",
                    "+faststart",
                    str(output_path),
                ],
                "BGM mix",
                timeout=180,
            )
        except Exception as exc:
            log(f"BGM mix failed ({exc}); using voiceover only.")
            concat_mp4.replace(output_path)
    else:
        concat_mp4.replace(output_path)

    final_duration = running_time
    elapsed = time.time() - t_start
    log(
        f"Native FFmpeg render complete! Duration={final_duration/60:.2f} min | "
        f"Total build time={elapsed/60:.2f} min -> {output_path}"
    )
    return hero_img, final_duration, chapter_timestamps


# ---------------- YouTube Upload & Engagement Comment ----------------
def _build_youtube_client(scopes: List[str]):
    creds = Credentials(
        token=None,
        refresh_token=YT_REFRESH_TOKEN,
        client_id=YT_CLIENT_ID,
        client_secret=YT_CLIENT_SECRET,
        token_uri="https://oauth2.googleapis.com/token",
        scopes=scopes,
    )
    creds.refresh(Request())
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def upload_watch_hours_video(
    video_path: Path,
    title: str,
    description: str,
    tags: List[str],
    thumbnail_path: Optional[Path],
    pinned_comment: str = "",
) -> str:
    approved, qa_report = audit_and_repair_video(video_path, video_format="long")
    if not approved:
        raise RuntimeError(f"Pre-Publish QA blocked upload: {qa_report.get('failures')}")

    if not YT_REFRESH_TOKEN:
        log("YT_REFRESH_TOKEN missing; skipping YouTube upload.")
        return ""

    youtube = _build_youtube_client(["https://www.googleapis.com/auth/youtube.upload"])
    body = {
        "snippet": {
            "title": title[:100],
            "description": description[:4900],
            "tags": tags[:15],
            "categoryId": "24",
            "defaultLanguage": "en",
            "defaultAudioLanguage": "en",
        },
        "status": {
            "privacyStatus": "public",
            "selfDeclaredMadeForKids": False,
        },
    }

    media = MediaFileUpload(str(video_path), chunksize=4 * 1024 * 1024, resumable=True)
    req = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    log(f"Uploading '{title}' to YouTube...")
    response = None
    while response is None:
        status, response = req.next_chunk()
        if status:
            log(f"Upload progress: {int(status.progress() * 100)}%")

    video_id = response.get("id", "")
    log(f"Upload complete! Video ID: {video_id}")

    if video_id and thumbnail_path and thumbnail_path.exists():
        try:
            youtube.thumbnails().set(
                videoId=video_id,
                media_body=MediaFileUpload(str(thumbnail_path), mimetype="image/jpeg"),
            ).execute()
            log("Custom high-CTR thumbnail uploaded.")
        except Exception as exc:
            log(f"Thumbnail upload skipped (best-effort): {exc}")

    # Best-effort top-level discussion comment (requires youtube.force-ssl scope)
    if video_id and pinned_comment:
        try:
            yt_comment = _build_youtube_client(["https://www.googleapis.com/auth/youtube.force-ssl"])
            yt_comment.commentThreads().insert(
                part="snippet",
                body={
                    "snippet": {
                        "videoId": video_id,
                        "topLevelComment": {"snippet": {"textOriginal": pinned_comment[:500]}},
                    }
                },
            ).execute()
            log("Engagement discussion comment posted successfully.")
        except Exception as exc:
            log(f"Discussion comment skipped (token scope or quota): {exc}")

    return video_id


def cleanup_temp_files() -> None:
    for pattern in (
        "tts_*.mp3",
        "overlay_*.png",
        "pexels_*.jpg",
        "seg_img_*.jpg",
        "composed_*.jpg",
        "seg_video_*.mp4",
        "seg_outro.mp4",
        "concat_list.txt",
        "concat_watch_hours.mp4",
    ):
        for path in WORKDIR.glob(pattern):
            try:
                path.unlink()
            except Exception:
                pass


# ---------------- MAIN ----------------
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Gossip Hub 4K Watch-Hours Long-Form Video Pipeline")
    parser.add_argument(
        "--mode",
        choices=("roundup", "single_deep_dive"),
        default=os.getenv("WH_MODE", "roundup"),
        help="Video format: multi-story 'roundup' (default) or 'single_deep_dive'",
    )
    parser.add_argument(
        "--story-count",
        type=int,
        default=int(os.getenv("WH_STORY_COUNT", "4")),
        help="Number of stories in roundup mode (default: 4)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Generate script, SEO package, and summary without rendering/uploading if desired (renders disabled in dry-run).",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    story_count = 1 if args.mode == "single_deep_dive" else max(2, min(5, args.story_count))
    log(f"Starting Watch-Hours Long-Form Pipeline | mode={args.mode} | stories={story_count} | dry_run={args.dry_run}")

    try:
        strategy = load_strategy()
        voice, voice_rate = select_voice_profile("long", strategy=strategy)
        stories = collect_top_stories(count=story_count)
        package = generate_watch_hours_package(stories, mode=args.mode, strategy=strategy)

        total_words = sum(len(s["narration"].split()) for s in package["segments"])
        summary: Dict[str, Any] = {
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
            "mode": args.mode,
            "title": package["title"],
            "hook_style": package["hook_style"],
            "thumbnail_hook": package["thumbnail_hook"],
            "pinned_comment": package["pinned_comment"],
            "voice": voice,
            "voice_rate": voice_rate,
            "segment_count": len(package["segments"]),
            "total_words": total_words,
            "est_minutes": round(total_words / 145.0, 2),
            "stories": [s["title"] for s in stories],
            "tags": package["tags"],
            "dry_run": args.dry_run,
        }

        if args.dry_run:
            SUMMARY_FILE.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
            log(f"DRY RUN complete. Summary written to {SUMMARY_FILE}")
            return

        out_video = WORKDIR / "final_watch_hours.mp4"
        hero_img, duration_sec, chapters = build_watch_hours_video(
            package=package,
            stories=stories,
            output_path=out_video,
            voice=voice,
            voice_rate=voice_rate,
        )

        description = build_seo_description(package, stories, chapters)

        thumb_path = WORKDIR / "thumb_watch_hours.jpg"
        create_viral_thumbnail(
            package["thumbnail_hook"] or package["title"],
            thumb_path,
            bg_image_path=hero_img,
            badge_text="FULL REPORT",
        )

        video_id = upload_watch_hours_video(
            video_path=out_video,
            title=package["title"],
            description=description,
            tags=package["tags"],
            thumbnail_path=thumb_path,
            pinned_comment=package["pinned_comment"],
        )

        video_url = f"https://www.youtube.com/watch?v={video_id}" if video_id else ""
        summary.update(
            {
                "video_id": video_id,
                "video_url": video_url,
                "duration_sec": round(duration_sec, 2),
                "duration_min": round(duration_sec / 60.0, 2),
                "chapters": [{"time": _format_timestamp(ts), "label": lbl} for ts, lbl in chapters],
            }
        )
        SUMMARY_FILE.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")

        step_summary_path = os.getenv("GITHUB_STEP_SUMMARY")
        if step_summary_path:
            try:
                lines = [
                    "## YouTube Watch-Hours Video Published",
                    f"- **Title**: {package['title']}",
                    f"- **Link**: {video_url or '_upload skipped_'}",
                    f"- **Duration**: {duration_sec/60:.2f} min ({len(package['segments'])} segments)",
                    f"- **Mode**: `{args.mode}`",
                    f"- **Voice**: `{voice}` ({voice_rate})",
                ]
                with open(step_summary_path, "a", encoding="utf-8") as sf:
                    sf.write("\n".join(lines) + "\n")
            except Exception as exc:
                log(f"Could not write GITHUB_STEP_SUMMARY: {exc}")

        record_published_video(
            video_id=video_id,
            video_format="long",
            title=package["title"],
            description=description,
            tags=package["tags"],
            source_headline=stories[0]["title"],
            source_url=stories[0]["url"],
            voice=voice,
            hook_style=package["hook_style"],
            topic_keywords=package["topic_keywords"],
            duration_sec=duration_sec,
            quality_score=90 if duration_sec >= 480 else 80,
            script_lines=[s["narration"] for s in package["segments"][:3]],
            followup_id=stories[0].get("followup_id", ""),
        )
        _save_uploaded_local([s["title"] for s in stories])
        log(
            f"Watch-hours pipeline succeeded! Video ID={video_id} | "
            f"URL={video_url or 'N/A'} | Duration={duration_sec/60:.2f} min"
        )
    except Exception as exc:
        log(f"Pipeline failed: {exc}")
        raise
    finally:
        cleanup_temp_files()


if __name__ == "__main__":
    main()

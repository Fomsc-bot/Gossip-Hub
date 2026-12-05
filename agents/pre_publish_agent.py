"""Agent 1: Pre-Publish Viral Quality & Production Agent.

Ensures every video published to YouTube is viral-optimized and verified across:
- Story selection (guided by Agent 2's viral_strategy.json + free multi-source feeds)
- High-CTR titles, SEO descriptions, and tags
- High-retention spoken scripts (hook -> escalation -> open loop -> comment CTA)
- Free neural voices (edge-tts with gTTS fallback)
- Full rendered MP4 integrity, Shorts duration compliance, loudness, and visual frame checks
"""

from __future__ import annotations

import html
import json
import os
import random
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests
from PIL import Image, ImageStat

from agents.llm_client import generate_json
from agents.state_store import is_story_already_published, load_strategy
from agents.voice_engine import VOICE_PROFILES, clean_speech_text

VIRAL_TRIGGER_WORDS = {
    "shocking": 10,
    "shocked": 10,
    "exposed": 12,
    "scandal": 12,
    "feud": 11,
    "drama": 10,
    "breakup": 10,
    "split": 9,
    "divorce": 10,
    "secret": 11,
    "arrest": 12,
    "lawsuit": 10,
    "controversy": 11,
    "viral": 8,
    "exclusive": 9,
    "revealed": 10,
    "confession": 10,
    "banned": 11,
    "fired": 11,
    "trailer": 7,
    "record": 7,
    "death": 8,
    "tribute": 6,
    "wedding": 7,
    "engaged": 7,
}


def _find_ffmpeg_bins() -> Tuple[Optional[str], Optional[str]]:
    ffmpeg_bin = shutil.which("ffmpeg")
    ffprobe_bin = shutil.which("ffprobe")
    if not ffmpeg_bin:
        try:
            import imageio_ffmpeg

            ffmpeg_bin = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            ffmpeg_bin = None
    if not ffprobe_bin and ffmpeg_bin:
        candidate = Path(ffmpeg_bin).with_name("ffprobe" + Path(ffmpeg_bin).suffix)
        if candidate.exists():
            ffprobe_bin = str(candidate)
    return ffmpeg_bin, ffprobe_bin


def clean_text(text: str) -> str:
    if not text:
        return ""
    text = html.unescape(str(text))
    text = re.sub(r"\[\+\d+\s*chars\]", "", text, flags=re.IGNORECASE)
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip(" \"'\n")


def fetch_google_news_rss(limit: int = 12) -> List[Dict[str, Any]]:
    """Fetch free unlimited entertainment headlines via Google News RSS as a supplement."""
    url = "https://news.google.com/rss/headlines/section/topic/ENTERTAINMENT?hl=en-US&gl=US&ceid=US:en"
    articles: List[Dict[str, Any]] = []
    try:
        resp = requests.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; GossipHubBot/1.0)"},
            timeout=15,
        )
        resp.raise_for_status()
        root = ET.fromstring(resp.text)
        for item in root.findall("./channel/item")[:limit]:
            raw_title = clean_text(item.findtext("title") or "")
            link = clean_text(item.findtext("link") or "")
            desc_html = item.findtext("description") or ""
            desc_plain = clean_text(re.sub(r"<[^>]+>", " ", desc_html))
            if raw_title and link:
                # Strip trailing publisher suffix like " - Variety"
                title_clean = re.sub(r"\s+-\s+[^-]{2,40}$", "", raw_title).strip()
                articles.append(
                    {
                        "title": title_clean or raw_title,
                        "description": desc_plain,
                        "url": link,
                        "urlToImage": "",
                        "source": {"name": "Google News Entertainment"},
                    }
                )
    except Exception as exc:
        print(f"[PRE-AGENT] Google News RSS supplement skipped: {exc}", flush=True)
    return articles


def _score_article(article: Dict[str, Any], strategy: Dict[str, Any]) -> Tuple[float, str]:
    title = clean_text(article.get("title") or "")
    desc = clean_text(article.get("description") or "")
    combined = f"{title} {desc}".lower()
    score = 0.0
    matched_followup_id = ""

    for word, pts in VIRAL_TRIGGER_WORDS.items():
        if word in combined:
            score += pts

    for kw in strategy.get("winning_keywords", []):
        if kw and str(kw).lower() in combined:
            score += 8.0

    for kw in strategy.get("avoid_keywords", []):
        if kw and str(kw).lower() in combined:
            score -= 12.0

    for followup in strategy.get("queued_followups", []):
        if followup.get("consumed"):
            continue
        topic_words = [w for w in re.findall(r"[a-z0-9]{4,}", (followup.get("topic") or "").lower())]
        if topic_words and any(w in combined for w in topic_words[:4]):
            score += 50.0
            matched_followup_id = followup.get("id", "")
            break

    img = article.get("urlToImage") or article.get("image") or ""
    if img:
        score += 12.0
    if len(desc) >= 60:
        score += 6.0
    if 35 <= len(title) <= 110:
        score += 5.0
    # Add small jitter among similarly scored top candidates for variety
    score += random.uniform(0.0, 4.0)
    return score, matched_followup_id


def rank_candidate_articles(
    articles: List[Dict[str, Any]],
    extra_duplicate_fn: Optional[Callable[[str], bool]] = None,
    require_image: bool = True,
) -> List[Dict[str, Any]]:
    """Filter out already-published stories and rank remaining stories by viral potential."""
    strategy = load_strategy()
    ranked: List[Tuple[float, Dict[str, Any]]] = []

    for art in articles:
        title = clean_text(art.get("title") or "")
        url = clean_text(art.get("url") or art.get("link") or "")
        img = art.get("urlToImage") or art.get("image") or ""
        if not title or len(title) < 15:
            continue
        if require_image and not img:
            continue
        if is_story_already_published(title, url):
            continue
        if extra_duplicate_fn and extra_duplicate_fn(title):
            continue

        score, followup_id = _score_article(art, strategy)
        enriched = dict(art)
        enriched["_viral_score"] = round(score, 2)
        enriched["_followup_id"] = followup_id
        ranked.append((score, enriched))

    ranked.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in ranked]


def select_voice_profile(video_format: str, strategy: Optional[Dict[str, Any]] = None) -> Tuple[str, str]:
    """Choose the best voice and speaking rate informed by Agent 2's performance data."""
    strategy = strategy or load_strategy()
    fmt = "short" if video_format == "short" else "long"
    pool = strategy.get("preferred_voices", {}).get(fmt) or list(VOICE_PROFILES.keys())
    perf = strategy.get("voice_performance", {})

    # Epsilon-greedy: 75% pick highest-scoring / top preferred voice, 25% explore another voice
    if random.random() < 0.75 or not len(pool) > 1:
        scored = sorted(pool, key=lambda v: float((perf.get(v) or {}).get("avg_score", 0.0)), reverse=True)
        chosen = scored[0]
    else:
        chosen = random.choice(pool)

    rate = (strategy.get("voice_rates") or {}).get(fmt, "+8%" if fmt == "short" else "+2%")
    return chosen, rate


def _fallback_viral_package(
    headline: str,
    description: str,
    lead: str,
    source_url: str,
    video_format: str,
    voice: str,
    rate: str,
    strategy: Dict[str, Any],
) -> Dict[str, Any]:
    clean_head = clean_text(headline)
    clean_desc = clean_text(description or lead)
    # Remove publisher suffix if present
    clean_head = re.sub(r"\s+-\s+[^-]{2,35}$", "", clean_head).strip()

    lower_h = clean_head.lower()
    if any(w in lower_h for w in ("shock", "exposed", "scandal", "secret", "leak")):
        hook = "Wait until you hear what just leaked about this story."
        hook_style = "shock_reveal"
    elif any(w in lower_h for w in ("split", "breakup", "divorce", "feud")):
        hook = "Nobody saw this celebrity twist coming."
        hook_style = "contrarian_twist"
    elif any(w in lower_h for w in ("arrest", "lawsuit", "court", "fired", "banned")):
        hook = "Things just escalated fast, and here is the part everyone missed."
        hook_style = "curiosity_gap"
    else:
        hook = "Everyone is talking about this right now, and for good reason."
        hook_style = "breaking_insider"

    detail_line = clean_desc if clean_desc and clean_desc.lower() != clean_head.lower() else (
        "Insiders say this sudden update completely changes what fans thought was happening."
    )
    if len(detail_line) > 220:
        detail_line = detail_line[:217].rsplit(" ", 1)[0].rstrip(".,;:") + "."

    core_title = clean_head[:65].rstrip(".,;:!? ")
    if video_format == "short":
        title = f"{core_title}?! #Shorts"[:100]
        segments = [
            {"segment_index": 1, "narration": hook, "image_source": "article", "search_query": "", "caption": hook},
            {"segment_index": 2, "narration": clean_head, "image_source": "article", "search_query": "", "caption": clean_head[:90]},
            {"segment_index": 3, "narration": detail_line, "image_source": "article", "search_query": "", "caption": detail_line[:90]},
            {
                "segment_index": 4,
                "narration": "Do you think this was fair, or did things go too far? Drop your take in the comments and subscribe!",
                "image_source": "article",
                "search_query": "",
                "caption": "Comment Your Take & Subscribe!",
            },
        ]
    else:
        title = f"{core_title} — The Untold Story"[:95]
        segments = [
            {
                "segment_index": 1,
                "narration": f"{hook} Today on Gossip Hub, we are breaking down why {clean_head}.",
                "image_source": "article",
                "search_query": "",
                "caption": "Breaking Entertainment Story",
            },
            {
                "segment_index": 2,
                "narration": detail_line,
                "image_source": "article",
                "search_query": "",
                "caption": clean_head[:85],
            },
            {
                "segment_index": 3,
                "narration": "Fans across social media immediately started connecting the dots, pointing out how fast this situation escalated behind the scenes.",
                "image_source": "pexels",
                "search_query": "paparazzi camera crowd",
                "caption": "Fans React Online",
            },
            {
                "segment_index": 4,
                "narration": "What happens next could reshape everything we thought we knew about this story, especially as more insiders speak out.",
                "image_source": "pexels",
                "search_query": "hollywood spotlight stage",
                "caption": "What Happens Next?",
            },
            {
                "segment_index": 5,
                "narration": "Whose side are you on here? Tell us in the comments below, hit like, and subscribe to Gossip Hub for daily updates!",
                "image_source": "pexels",
                "search_query": "cinema neon lights",
                "caption": "Comment Below & Subscribe!",
            },
        ]

    keywords = list(dict.fromkeys(re.findall(r"\b[A-Za-z]{4,}\b", clean_head)))[:6]
    top_vid = (strategy.get("channel_summary") or {}).get("top_video_id")
    promo_line = f"\nWatch our trending video: https://www.youtube.com/watch?v={top_vid}" if top_vid else ""
    hashtags = "#Shorts #GossipHub #CelebrityNews #EntertainmentNews #Viral" if video_format == "short" else "#GossipHub #CelebrityNews #EntertainmentNews #Hollywood"
    desc = f"{clean_head}\n\n{clean_desc}{promo_line}\n\nSource: {source_url}\n\n{hashtags}".strip()

    tags = list(dict.fromkeys([w.lower() for w in keywords] + ["gossip hub", "celebrity news", "entertainment", "viral", "shorts" if video_format == "short" else "news update"]))

    return {
        "title_candidates": [title],
        "title": title,
        "hook_style": hook_style,
        "segments": segments,
        "description": desc,
        "tags": tags[:15],
        "topic_keywords": keywords,
        "voice": voice,
        "voice_rate": rate,
        "generator": "heuristic_fallback",
    }


def create_viral_package(
    *,
    headline: str,
    description: str,
    lead: str,
    source_url: str = "",
    video_format: str = "short",
) -> Dict[str, Any]:
    """Generate a strategy-aligned, viral-optimized script, title, tags, description, and voice selection."""
    strategy = load_strategy()
    voice, rate = select_voice_profile(video_format, strategy)

    winning_kw = ", ".join(strategy.get("winning_keywords", [])[:8])
    avoid_kw = ", ".join(strategy.get("avoid_keywords", [])[:6]) or "none"
    hook_styles = ", ".join(strategy.get("winning_hook_styles", [])[:4])
    top_vid = (strategy.get("channel_summary") or {}).get("top_video_id")

    if video_format == "short":
        format_rules = (
            "- Format: YouTube Short (9:16 vertical, strictly 20-48 seconds spoken).\n"
            "- Write 4 to 5 ultra-punchy spoken segments totaling 65 to 115 words total.\n"
            "- Segment 1 MUST be a 1-sentence scroll-stopping pattern-interrupt hook (NEVER start with 'Welcome back' or 'Today we').\n"
            "- Segments 2-3 deliver the juicy core story with an open loop.\n"
            "- Final segment MUST ask a quick polarizing/curiosity question for comments + quick follow CTA.\n"
            "- Title: <= 75 chars core + ' #Shorts' at the end (total <= 95 chars). Use high-CTR curiosity without lying."
        )
    else:
        format_rules = (
            "- Format: Long-form YouTube video (16:9 landscape, 90-180 seconds spoken).\n"
            "- Write 5 to 6 engaging narrative segments totaling 240 to 340 words.\n"
            "- Segment 1 MUST open with a dramatic hook that states why this matters right now.\n"
            "- For each segment include image_source ('article' for celebrity/main story moments, 'pexels' for contextual scenes) and a 1-3 word search_query when 'pexels'.\n"
            "- Final segment MUST invite debate in comments + like/subscribe CTA.\n"
            "- Title: <= 85 chars, high-CTR curiosity-gap title."
        )

    system_prompt = (
        "You are an elite viral YouTube producer and retention strategist for Gossip Hub. "
        "Stay faithful to the provided facts without fabricating quotes or fake events, while maximizing curiosity, pacing, and viewer retention. "
        "Return ONLY valid JSON."
    )
    user_prompt = f"""Create a complete viral production package for this entertainment story.

Story headline: {clean_text(headline)}
Story description: {clean_text(description)}
Additional context: {clean_text(lead)}
Source URL: {source_url}

Channel Intelligence (learned from past video metrics):
- Winning keywords/themes: {winning_kw}
- Avoid repeating weak patterns: {avoid_kw}
- Best-performing hook styles: {hook_styles}

{format_rules}

Return a raw JSON object with this exact schema:
{{
  "title_candidates": ["Title Option 1", "Title Option 2", "Title Option 3"],
  "selected_title": "Best chosen title",
  "hook_style": "curiosity_gap | shock_reveal | contrarian_twist | breaking_insider",
  "topic_keywords": ["keyword1", "keyword2", "keyword3", "keyword4"],
  "description": "2-3 sentence SEO YouTube description with hashtags",
  "tags": ["tag1", "tag2", "tag3", "tag4", "tag5", "tag6", "tag7", "tag8"],
  "segments": [
    {{
      "segment_index": 1,
      "narration": "Spoken voiceover sentence(s) with zero URLs or hashtags",
      "image_source": "article",
      "search_query": "",
      "caption": "Short punchy on-screen caption (max 12 words)"
    }}
  ]
}}"""

    llm_data = generate_json(system_prompt, user_prompt, temperature=0.7)
    if llm_data and isinstance(llm_data.get("segments"), list) and len(llm_data["segments"]) >= 3:
        raw_title = clean_text(llm_data.get("selected_title") or (llm_data.get("title_candidates") or [headline])[0])
        if video_format == "short" and "#shorts" not in raw_title.lower():
            raw_title = f"{raw_title[:88].rstrip()} #Shorts"
        raw_title = raw_title[:100]

        segments = []
        for idx, seg in enumerate(llm_data["segments"], start=1):
            if not isinstance(seg, dict):
                continue
            narr = clean_speech_text(str(seg.get("narration") or ""))
            cap = clean_text(str(seg.get("caption") or narr))[:95]
            if not narr:
                continue
            src = str(seg.get("image_source") or "article").lower()
            if src not in ("article", "pexels"):
                src = "article"
            segments.append(
                {
                    "segment_index": idx,
                    "narration": narr,
                    "image_source": src,
                    "search_query": clean_text(str(seg.get("search_query") or "")) if src == "pexels" else "",
                    "caption": cap or narr[:85],
                }
            )

        if len(segments) >= 3:
            desc = clean_text(str(llm_data.get("description") or description or headline))
            if top_vid:
                desc += f"\n\nWatch next: https://www.youtube.com/watch?v={top_vid}"
            if source_url:
                desc += f"\n\nSource: {source_url}"
            tags = [clean_text(str(t)) for t in (llm_data.get("tags") or []) if clean_text(str(t))][:15]
            if video_format == "short" and "shorts" not in [t.lower() for t in tags]:
                tags.insert(0, "shorts")
            keywords = [clean_text(str(k)).lower() for k in (llm_data.get("topic_keywords") or []) if clean_text(str(k))][:6]
            package = {
                "title_candidates": [clean_text(str(t)) for t in (llm_data.get("title_candidates") or [raw_title])][:3],
                "title": raw_title,
                "hook_style": clean_text(str(llm_data.get("hook_style") or "curiosity_gap")),
                "segments": segments,
                "description": desc,
                "tags": tags or ["gossip hub", "celebrity news", "entertainment", "viral"],
                "topic_keywords": keywords,
                "voice": voice,
                "voice_rate": rate,
                "generator": "llm",
            }
            return audit_and_repair_package(package, video_format=video_format)

    package = _fallback_viral_package(headline, description, lead, source_url, video_format, voice, rate, strategy)
    return audit_and_repair_package(package, video_format=video_format)


def audit_and_repair_package(package: Dict[str, Any], video_format: str = "short") -> Dict[str, Any]:
    """Pre-publish quality gate for Title, Script, Description, Tags, and Voice settings."""
    issues: List[str] = []
    score = 100

    # 1. Title audit & repair
    title = clean_text(package.get("title") or "")
    title = re.sub(r"\[\+\d+\s*chars\]", "", title, flags=re.IGNORECASE).strip()
    if len(title) < 15:
        issues.append("title_too_short")
        score -= 15
        title = (title + " — Breaking Celebrity Update").strip()
    if video_format == "short" and "#shorts" not in title.lower():
        title = f"{title[:88].rstrip()} #Shorts"
    if len(title) > 100:
        title = title[:97].rstrip() + "..."
        if video_format == "short" and "#shorts" not in title.lower():
            title = f"{title[:88].rstrip()} #Shorts"
    package["title"] = title

    # 2. Script audit & repair
    segments = package.get("segments") or []
    cleaned_segments = []
    for idx, seg in enumerate(segments, start=1):
        narr = clean_speech_text(seg.get("narration") or "")
        if not narr:
            continue
        cap = clean_text(seg.get("caption") or narr)[:95]
        cleaned_segments.append(
            {
                "segment_index": idx,
                "narration": narr,
                "image_source": seg.get("image_source", "article"),
                "search_query": seg.get("search_query", ""),
                "caption": cap,
            }
        )

    total_words = sum(len(s["narration"].split()) for s in cleaned_segments)
    if video_format == "short":
        if total_words > 140:
            issues.append("short_script_too_long")
            score -= 10
            # Trim middle segments proportionally so Short stays under 58s
            trimmed = []
            running = 0
            for s in cleaned_segments:
                words = s["narration"].split()
                if running + len(words) <= 125 or len(trimmed) < 2:
                    trimmed.append(s)
                    running += len(words)
            cleaned_segments = trimmed
        elif total_words < 35:
            issues.append("short_script_too_short")
            score -= 10
            cleaned_segments.append(
                {
                    "segment_index": len(cleaned_segments) + 1,
                    "narration": "Fans are divided in the comments right now. What do you think happened behind the scenes? Subscribe for more!",
                    "image_source": "article",
                    "search_query": "",
                    "caption": "What Do You Think? Subscribe!",
                }
            )
    else:
        if total_words < 120:
            issues.append("long_script_short")
            score -= 10

    # Ensure final segment has an engagement CTA
    if cleaned_segments:
        last_lower = cleaned_segments[-1]["narration"].lower()
        if not any(w in last_lower for w in ("comment", "subscribe", "think", "opinion", "follow")):
            cleaned_segments[-1]["narration"] += " What is your take? Let us know in the comments and subscribe!"

    for idx, seg in enumerate(cleaned_segments, start=1):
        seg["segment_index"] = idx
    package["segments"] = cleaned_segments

    # 3. Description & tags audit
    desc = clean_text(package.get("description") or title)
    if len(desc) < 30:
        desc = f"{title}\n\nSubscribe to Gossip Hub for breaking celebrity news and viral updates!"
        score -= 5
    package["description"] = desc[:4900]

    tags = [clean_text(t) for t in (package.get("tags") or []) if clean_text(t)]
    if len(tags) < 4:
        tags.extend(["gossip hub", "celebrity news", "entertainment", "viral"])
    package["tags"] = list(dict.fromkeys(tags))[:15]

    # 4. Voice audit
    voice = package.get("voice") or "en-US-AndrewMultilingualNeural"
    if voice not in VOICE_PROFILES:
        voice = "en-US-AndrewMultilingualNeural"
    package["voice"] = voice
    package["quality_score"] = max(50, min(100, score))
    package["audit_issues"] = issues
    print(
        f"[PRE-AGENT] Creative audit score={package['quality_score']}/100 | "
        f"Title='{package['title']}' | Words={sum(len(s['narration'].split()) for s in cleaned_segments)} | Voice={voice}",
        flush=True,
    )
    return package


def _probe_video(video_path: Path) -> Dict[str, Any]:
    """Inspect video streams, dimensions, duration, and audio loudness using ffprobe/ffmpeg."""
    ffmpeg_bin, ffprobe_bin = _find_ffmpeg_bins()
    info: Dict[str, Any] = {
        "exists": video_path.exists(),
        "size_bytes": video_path.stat().st_size if video_path.exists() else 0,
        "width": 0,
        "height": 0,
        "duration_sec": 0.0,
        "has_video": False,
        "has_audio": False,
        "mean_volume_db": None,
        "visual_std_dev": None,
    }
    if not info["exists"] or info["size_bytes"] == 0:
        return info

    if ffprobe_bin:
        try:
            proc = subprocess.run(
                [
                    ffprobe_bin,
                    "-v",
                    "quiet",
                    "-print_format",
                    "json",
                    "-show_streams",
                    "-show_format",
                    str(video_path),
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                meta = json.loads(proc.stdout)
                info["duration_sec"] = float((meta.get("format") or {}).get("duration") or 0.0)
                for stream in meta.get("streams") or []:
                    if stream.get("codec_type") == "video" and not info["has_video"]:
                        info["has_video"] = True
                        info["width"] = int(stream.get("width") or 0)
                        info["height"] = int(stream.get("height") or 0)
                        if not info["duration_sec"] and stream.get("duration"):
                            info["duration_sec"] = float(stream["duration"])
                    elif stream.get("codec_type") == "audio" and not info["has_audio"]:
                        info["has_audio"] = True
        except Exception as exc:
            print(f"[PRE-AGENT] ffprobe warning: {exc}", flush=True)

    # Fallback probe with MoviePy if ffprobe wasn't present
    if not info["has_video"]:
        try:
            from moviepy.editor import VideoFileClip

            clip = VideoFileClip(str(video_path))
            info["has_video"] = True
            info["width"], info["height"] = clip.size
            info["duration_sec"] = float(clip.duration or 0.0)
            info["has_audio"] = clip.audio is not None
            clip.close()
        except Exception as exc:
            print(f"[PRE-AGENT] MoviePy probe fallback failed: {exc}", flush=True)

    if ffmpeg_bin and info["has_audio"]:
        try:
            proc = subprocess.run(
                [ffmpeg_bin, "-i", str(video_path), "-af", "volumedetect", "-f", "null", os.devnull],
                capture_output=True,
                text=True,
                timeout=45,
            )
            match = re.search(r"mean_volume:\s*([-\d.]+)\s*dB", proc.stderr or "")
            if match:
                info["mean_volume_db"] = float(match.group(1))
        except Exception as exc:
            print(f"[PRE-AGENT] Volume check warning: {exc}", flush=True)

    # Sample frame visual check (not blank/all-black)
    if ffmpeg_bin and info["has_video"] and info["duration_sec"] > 1.0:
        try:
            sample_frame = video_path.with_name(f"_qa_frame_{video_path.stem}.jpg")
            seek = round(info["duration_sec"] * 0.45, 2)
            subprocess.run(
                [
                    ffmpeg_bin,
                    "-y",
                    "-ss",
                    str(seek),
                    "-i",
                    str(video_path),
                    "-frames:v",
                    "1",
                    str(sample_frame),
                ],
                capture_output=True,
                timeout=20,
            )
            if sample_frame.exists():
                with Image.open(sample_frame) as im:
                    stat = ImageStat.Stat(im.convert("RGB"))
                    info["visual_std_dev"] = round(sum(stat.stddev) / 3.0, 2)
                sample_frame.unlink(missing_ok=True)
        except Exception as exc:
            print(f"[PRE-AGENT] Frame sanity check warning: {exc}", flush=True)

    return info


def _auto_repair_video(video_path: Path, video_format: str, info: Dict[str, Any]) -> Dict[str, Any]:
    """Automatically repair Shorts duration > 58.5s or quiet audio before YouTube upload."""
    ffmpeg_bin, _ = _find_ffmpeg_bins()
    if not ffmpeg_bin:
        return info

    dur = float(info.get("duration_sec") or 0.0)
    needs_speedup = video_format == "short" and dur > 58.5
    mean_db = info.get("mean_volume_db")
    needs_loudnorm = mean_db is not None and mean_db < -30.0

    if not needs_speedup and not needs_loudnorm:
        return info

    repaired_path = video_path.with_name(f"_repaired_{video_path.name}")
    vf_filters = []
    af_filters = []

    if needs_speedup:
        # Speed up gently so Short fits comfortably under YouTube's 60s Short threshold
        factor = min(1.45, max(1.02, dur / 56.0))
        print(f"[PRE-AGENT] Auto-repairing Short duration {dur:.1f}s -> ~{dur/factor:.1f}s (factor={factor:.2f})", flush=True)
        vf_filters.append(f"setpts=PTS/{factor:.4f}")
        af_filters.append(f"atempo={factor:.4f}")

    if needs_loudnorm:
        print(f"[PRE-AGENT] Auto-normalizing quiet audio (mean={mean_db} dB)...", flush=True)
        af_filters.append("loudnorm=I=-16:TP=-1.5:LRA=11")

    cmd = [ffmpeg_bin, "-y", "-i", str(video_path)]
    if vf_filters:
        cmd.extend(["-vf", ",".join(vf_filters)])
    else:
        cmd.extend(["-c:v", "copy"])

    if af_filters:
        cmd.extend(["-af", ",".join(af_filters), "-c:a", "aac", "-b:a", "192k"])
    else:
        cmd.extend(["-c:a", "copy"])

    if vf_filters:
        cmd.extend(["-c:v", "libx264", "-preset", "medium", "-crf", "23", "-pix_fmt", "yuv420p"])

    cmd.append(str(repaired_path))
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if proc.returncode == 0 and repaired_path.exists() and repaired_path.stat().st_size > 50_000:
            repaired_path.replace(video_path)
            return _probe_video(video_path)
        print(f"[PRE-AGENT] Auto-repair ffmpeg failed: {(proc.stderr or '')[-300:]}", flush=True)
    except Exception as exc:
        print(f"[PRE-AGENT] Auto-repair error: {exc}", flush=True)
    finally:
        repaired_path.unlink(missing_ok=True)
    return info


def audit_and_repair_video(video_path: Path, video_format: str = "short") -> Tuple[bool, Dict[str, Any]]:
    """Verify the entire rendered MP4 meets YouTube quality & format standards before upload."""
    info = _probe_video(video_path)
    if not info["exists"] or info["size_bytes"] < 10_000 or not info["has_video"]:
        early_failures = []
        if not info["exists"]:
            early_failures.append("file_missing")
        elif info["size_bytes"] < 10_000:
            early_failures.append(f"file_too_small:{info['size_bytes']}B")
        if not info["has_video"]:
            early_failures.append("missing_video_stream")
        if not info["has_audio"]:
            early_failures.append("missing_audio_stream")
        return False, {"approved": False, "failures": early_failures, "reason": "Video file missing, corrupt, or has no video stream", **info}

    info = _auto_repair_video(video_path, video_format, info)

    expected_w, expected_h = (1080, 1920) if video_format == "short" else (1920, 1080)
    failures: List[str] = []

    if info["width"] != expected_w or info["height"] != expected_h:
        failures.append(f"unexpected_resolution:{info['width']}x{info['height']}!=expected_{expected_w}x{expected_h}")
    if not info["has_audio"]:
        failures.append("missing_audio_stream")
    if video_format == "short":
        if info["duration_sec"] < 8.0 or info["duration_sec"] > 59.8:
            failures.append(f"short_duration_out_of_bounds:{info['duration_sec']:.2f}s")
    else:
        if info["duration_sec"] < 20.0:
            failures.append(f"long_duration_too_short:{info['duration_sec']:.2f}s")

    if info.get("mean_volume_db") is not None and info["mean_volume_db"] < -55.0:
        failures.append(f"audio_nearly_silent:{info['mean_volume_db']}dB")

    if info.get("visual_std_dev") is not None and info["visual_std_dev"] < 3.0:
        failures.append(f"blank_or_solid_frame:stddev={info['visual_std_dev']}")

    approved = len(failures) == 0
    report = {**info, "approved": approved, "failures": failures, "format": video_format}
    print(f"[PRE-AGENT] Video QA report: {json.dumps(report)}", flush=True)
    return approved, report

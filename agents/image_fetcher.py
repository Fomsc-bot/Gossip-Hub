"""100% Free Real-Photo Fetcher (Zero Gradient Fallback).

Guarantees videos and thumbnails always use real photographs from:
1. Primary article image URL
2. Article webpage og:image / twitter:image metadata
3. Wikipedia / Wikimedia Commons public API (no API key required)
4. Pexels free stock photo API (when PEXELS_API_KEY is set)
"""

from __future__ import annotations

import html
import os
import random
import re
import time
from io import BytesIO
from typing import List, Optional, Tuple

import requests
from PIL import Image

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

ENTERTAINMENT_QUERIES = [
    "celebrity red carpet",
    "paparazzi cameras flash",
    "hollywood premiere",
    "concert spotlight stage",
    "podcast microphone studio",
]


def download_verified_image(
    url: str,
    timeout: int = 20,
    retries: int = 2,
    min_width: int = 250,
    min_height: int = 180,
) -> bytes:
    """Download and verify that bytes decode to a sufficiently large real image."""
    if not url or not url.startswith(("http://", "https://")):
        raise ValueError("Invalid image URL")

    last_err: Exception = RuntimeError("Download failed")
    for attempt in range(retries):
        headers = dict(BROWSER_HEADERS)
        if attempt == 0:
            headers["Referer"] = "https://www.google.com/"
        try:
            resp = requests.get(url, headers=headers, timeout=timeout)
            resp.raise_for_status()
            img_bytes = resp.content
            with Image.open(BytesIO(img_bytes)) as im:
                im.verify()
            with Image.open(BytesIO(img_bytes)) as im2:
                w, h = im2.size
                if w < min_width or h < min_height:
                    raise RuntimeError(f"Image too small ({w}x{h})")
            return img_bytes
        except Exception as exc:
            last_err = exc
            if attempt < retries - 1:
                time.sleep(1.0)
    raise RuntimeError(f"Failed to fetch valid image from {url}: {last_err}")


def extract_og_image_from_article(article_url: str) -> str:
    """Scrape og:image or twitter:image from the source article HTML."""
    if not article_url or not article_url.startswith(("http://", "https://")):
        return ""
    try:
        resp = requests.get(
            article_url,
            headers={
                "User-Agent": BROWSER_HEADERS["User-Agent"],
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
            timeout=12,
        )
        resp.raise_for_status()
        patterns = [
            r'<meta[^>]+property=["\']og:image(?::secure_url)?["\'][^>]+content=["\']([^"\']+)["\']',
            r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image(?::secure_url)?["\']',
            r'<meta[^>]+name=["\']twitter:image(?::src)?["\'][^>]+content=["\']([^"\']+)["\']',
            r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']twitter:image(?::src)?["\']',
        ]
        for pattern in patterns:
            m = re.search(pattern, resp.text, re.IGNORECASE)
            if m:
                candidate = html.unescape(m.group(1)).strip()
                if candidate.startswith("//"):
                    candidate = "https:" + candidate
                if candidate.startswith(("http://", "https://")):
                    return candidate
    except Exception:
        pass
    return ""


def _extract_subject_queries(headline: str, search_query: str = "") -> List[str]:
    queries: List[str] = []
    if search_query and search_query.strip():
        queries.append(search_query.strip())
    if headline:
        # Capitalized entity phrases (e.g. "Taylor Swift", "Alexa Bliss", "Survivor Series")
        entities = re.findall(r"\b[A-Z][a-zA-Z0-9']+(?:\s+[A-Z][a-zA-Z0-9']+){1,2}\b", headline)
        for ent in entities[:3]:
            if ent.lower() not in {"the", "new", "breaking"}:
                queries.append(ent)
        words = [w for w in re.findall(r"\b[A-Za-z]{4,}\b", headline) if w.lower() not in {"calls", "says", "after", "with", "about", "from", "shocking", "toxic", "response"}]
        if words:
            queries.append(" ".join(words[:3]))
    return list(dict.fromkeys(queries))


def search_pexels_image_urls(query: str, orientation: str = "portrait") -> List[str]:
    api_key = (os.getenv("PEXELS_API_KEY") or "").strip()
    if not api_key or not query:
        return []
    try:
        resp = requests.get(
            "https://api.pexels.com/v1/search",
            params={"query": query, "per_page": 5, "orientation": orientation},
            headers={"Authorization": api_key},
            timeout=15,
        )
        resp.raise_for_status()
        photos = resp.json().get("photos") or []
        urls: List[str] = []
        for photo in photos[:4]:
            src = photo.get("src") or {}
            u = src.get("large2x") or src.get("large") or src.get("original")
            if u:
                urls.append(u)
        random.shuffle(urls)
        return urls
    except Exception:
        return []


def search_wikimedia_image_urls(query: str) -> List[str]:
    """Search free Wikipedia pageimages and Wikimedia Commons photos (no API key required)."""
    if not query:
        return []
    urls: List[str] = []
    headers = {"User-Agent": "GossipHubBot/1.0 (https://github.com/Fomsc-bot/Gossip-Hub)"}

    # 1. Wikipedia pageimages (great for celebrities, movies, shows, bands)
    try:
        resp = requests.get(
            "https://en.wikipedia.org/w/api.php",
            params={
                "action": "query",
                "generator": "search",
                "gsrsearch": query,
                "gsrlimit": 5,
                "prop": "pageimages",
                "piprop": "thumbnail|original",
                "pithumbsize": 1280,
                "format": "json",
            },
            headers=headers,
            timeout=12,
        )
        resp.raise_for_status()
        pages = ((resp.json().get("query") or {}).get("pages") or {}).values()
        for page in pages:
            thumb = (page.get("thumbnail") or {}).get("source")
            orig = (page.get("original") or {}).get("source")
            for candidate in (thumb, orig):
                if candidate and not candidate.lower().endswith((".svg", ".pdf")):
                    urls.append(candidate)
                    break
    except Exception:
        pass

    # 2. Wikimedia Commons file search fallback
    if not urls:
        try:
            resp = requests.get(
                "https://commons.wikimedia.org/w/api.php",
                params={
                    "action": "query",
                    "generator": "search",
                    "gsrnamespace": 6,
                    "gsrsearch": query,
                    "gsrlimit": 5,
                    "prop": "imageinfo",
                    "iiprop": "url|mime",
                    "iiurlwidth": 1280,
                    "format": "json",
                },
                headers=headers,
                timeout=12,
            )
            resp.raise_for_status()
            pages = ((resp.json().get("query") or {}).get("pages") or {}).values()
            for page in pages:
                info_list = page.get("imageinfo") or []
                if not info_list:
                    continue
                info = info_list[0]
                mime = (info.get("mime") or "").lower()
                if mime not in ("image/jpeg", "image/png", "image/webp"):
                    continue
                u = info.get("thumburl") or info.get("url")
                if u:
                    urls.append(u)
        except Exception:
            pass

    return list(dict.fromkeys(urls))


def fetch_real_image_bytes(
    *,
    primary_url: str = "",
    article_url: str = "",
    headline: str = "",
    search_query: str = "",
    orientation: str = "portrait",
) -> Tuple[bytes, str]:
    """Fetch a verified real photograph from multiple free sources. Never returns a gradient."""
    candidate_urls: List[str] = []
    if primary_url:
        candidate_urls.append(primary_url)

    # Try primary URL immediately before hitting other sources
    for u in candidate_urls:
        try:
            return download_verified_image(u), u
        except Exception:
            pass

    # Try article og:image / twitter:image
    if article_url:
        og_url = extract_og_image_from_article(article_url)
        if og_url and og_url != primary_url:
            try:
                return download_verified_image(og_url), og_url
            except Exception:
                pass

    # Build real-photo search queries from subject/headline + entertainment stock fallback
    queries = _extract_subject_queries(headline, search_query)
    queries.extend(ENTERTAINMENT_QUERIES)

    for q in queries:
        for pex_url in search_pexels_image_urls(q, orientation=orientation):
            try:
                return download_verified_image(pex_url), pex_url
            except Exception:
                continue

        for wiki_url in search_wikimedia_image_urls(q):
            try:
                return download_verified_image(wiki_url), wiki_url
            except Exception:
                continue

    raise RuntimeError(
        "Unable to fetch any real photograph from article, og:image, Pexels, or Wikimedia. "
        "Refusing to generate a plain gradient video."
    )

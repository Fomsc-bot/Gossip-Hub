"""Publish an entertainment news article to Blogger.

This publisher creates a public Blogger article and shares it to YouTube and
Facebook using credentials supplied through environment variables.
"""

from __future__ import annotations

import html
from html.parser import HTMLParser
import json
import os
import random
import re
import time
from typing import Any
from urllib.parse import urlparse

import requests
from google.auth.transport.requests import Request
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build


BLOGGER_SCOPE = "https://www.googleapis.com/auth/blogger"
USER_AGENT = "GossipHubBloggerPublisher/1.0 (editorial automation)"


def social_hashtags(title: str, labels: list[str]) -> str:
    """Build a short, relevant hashtag list from the article title and labels."""
    candidates = [*labels, *re.findall(r"[A-Za-z0-9]+", title)]
    tags: list[str] = ["#GossipHub", "#EntertainmentNews"]
    for candidate in candidates:
        words = re.findall(r"[A-Za-z0-9]+", candidate)
        if not words:
            continue
        tag = "#" + "".join(word[:1].upper() + word[1:] for word in words)
        if tag.lower() not in {item.lower() for item in tags}:
            tags.append(tag)
        if len(tags) >= 6:
            break
    return " ".join(tags)


def social_caption(title: str, summary: str, labels: list[str], post_url: str) -> str:
    excerpt = summary.strip()
    if len(excerpt) > 220:
        excerpt = excerpt[:217].rsplit(" ", 1)[0].rstrip(".,;:") + "..."
    parts = [title.strip()]
    if excerpt and excerpt.casefold() != title.strip().casefold():
        parts.append(excerpt)
    parts.extend((f"Read the full story: {post_url}", social_hashtags(title, labels)))
    return "\n\n".join(parts)


def publish_facebook_page_post(caption: str) -> None:
    """Publish the article link and caption as a Facebook Page feed post."""
    page_id = os.getenv("FB_PAGE_ID")
    access_token = os.getenv("FB_PAGE_ACCESS_TOKEN")
    if not page_id or not access_token:
        missing = [name for name, value in (("FB_PAGE_ID", page_id), ("FB_PAGE_ACCESS_TOKEN", access_token)) if not value]
        raise RuntimeError("Missing GitHub Actions secrets: " + ", ".join(missing))
    api_version = os.getenv("FB_GRAPH_API_VERSION", "v21.0")
    response = requests.post(
        f"https://graph.facebook.com/{api_version}/{page_id}/feed",
        data={"message": caption, "access_token": access_token},
        timeout=30,
    )
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if not response.ok or payload.get("error"):
        raise RuntimeError(f"Facebook Page post failed (HTTP {response.status_code}): {payload.get('error', response.text[:500])}")
    print(f"Facebook Page post published (post {payload.get('id', 'unknown')}).", flush=True)


def publish_facebook_reel(video_path, title: str, caption: str) -> None:
    """Upload the rendered short to the Facebook Page through the Graph API."""
    page_id = os.getenv("FB_PAGE_ID")
    access_token = os.getenv("FB_PAGE_ACCESS_TOKEN")
    missing = [name for name, value in (("FB_PAGE_ID", page_id), ("FB_PAGE_ACCESS_TOKEN", access_token)) if not value]
    if missing:
        raise RuntimeError("Missing GitHub Actions secrets: " + ", ".join(missing))

    api_version = os.getenv("FB_GRAPH_API_VERSION", "v21.0")
    url = f"https://graph.facebook.com/{api_version}/{page_id}/videos"
    with open(video_path, "rb") as video_file:
        response = requests.post(
            url,
            data={"access_token": access_token, "title": title[:100], "description": caption[:5000]},
            files={"source": ("blogger_article_short.mp4", video_file, "video/mp4")},
            timeout=(30, 600),
        )
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if not response.ok or payload.get("error") or not payload.get("id"):
        detail = payload.get("error", response.text[:500])
        raise RuntimeError(f"Facebook Graph API video upload failed (HTTP {response.status_code}): {detail}")
    print(f"Facebook Reel uploaded through Graph API (video {payload['id']}).", flush=True)


def render_article_short(title: str, summary: str, image_url: str):
    """Render a short using the selected Blogger story rather than fetching another story."""
    try:
        import main3
    except ImportError as exc:
        raise RuntimeError("Video rendering dependencies are unavailable; install requirements.txt.") from exc

    main3.WORKDIR.mkdir(parents=True, exist_ok=True)
    # Keep the narration to a teaser and direct viewers to the post description
    # for the full story; never read the article summary in the voiceover.
    yt_title, lines = main3.generate_script(title, "", "")
    lines = [line for line in lines if line != "Follow for more entertainment updates!"]
    lines.append("Want the full story? Tap the link in the description to read it.")
    background_path = main3.fetch_and_prepare_bg(image_url)
    tts_paths, durations = main3.create_tts(lines)
    video_path = main3.WORKDIR / "blogger_article_short.mp4"
    main3.build_video(background_path, lines, tts_paths, durations, video_path)
    return main3, video_path, yt_title


def publish_youtube_short(main3, video_path, title: str, summary: str, caption: str) -> None:
    """Upload the rendered article short with its Blogger permalink in the description."""
    missing = [name for name in ("YT_CLIENT_ID", "YT_CLIENT_SECRET", "YT_REFRESH_TOKEN") if not os.getenv(name)]
    if missing:
        raise RuntimeError("Missing GitHub Actions secrets: " + ", ".join(missing))
    title_with_short_tag = f"{title[:90].rstrip()} #Shorts"
    description = f"{summary.strip()}\n\n{caption}".strip()
    main3.YT_CLIENT_ID = os.environ["YT_CLIENT_ID"]
    main3.YT_CLIENT_SECRET = os.environ["YT_CLIENT_SECRET"]
    main3.YT_REFRESH_TOKEN = os.environ["YT_REFRESH_TOKEN"]
    video_id = main3.upload_to_youtube(video_path, title_with_short_tag, description)
    if video_id:
        try:
            from agents.state_store import record_published_video

            record_published_video(
                video_id=video_id,
                video_format="short",
                title=title_with_short_tag,
                description=description,
                tags=["shorts", "gossiphub", "entertainment", "celebrity"],
                source_headline=title,
            )
        except Exception as exc:
            print(f"Warning: could not record Blogger YouTube Short state: {exc}", flush=True)


def publish_social_posts(title: str, summary: str, labels: list[str], post_url: str, image_url: str) -> None:
    caption = social_caption(title, summary, labels, post_url)
    main3, video_path, short_title = render_article_short(title, summary, image_url)
    print("Publishing article short to YouTube...", flush=True)
    publish_youtube_short(main3, video_path, short_title, summary, caption)
    print("Publishing article short to Facebook Reels...", flush=True)
    reel_description = f"{caption}\n\n#Reels"[:5000]
    publish_facebook_reel(video_path, title, reel_description)
    main3.cleanup()
    print("Publishing article link to Facebook Page...", flush=True)
    publish_facebook_page_post(caption)


def clean(value: Any) -> str:
    text = html.unescape(str(value or ""))
    return re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f\x7f-\x9f]", "", text)).strip()


def get_news() -> list[dict[str, Any]]:
    articles: list[dict[str, Any]] = []
    news_key = os.getenv("NEWS_API_KEY")
    gnews_key = os.getenv("GNEWS_API_KEY")
    if news_key:
        print("Fetching entertainment headlines from NewsAPI...", flush=True)
        response = requests.get(
            "https://newsapi.org/v2/top-headlines",
            params={"category": "entertainment", "pageSize": 20, "apiKey": news_key},
            timeout=25,
        )
        response.raise_for_status()
        articles.extend(response.json().get("articles", []))
    if gnews_key:
        print("Fetching entertainment headlines from GNews...", flush=True)
        response = requests.get(
            "https://gnews.io/api/v4/top-headlines",
            params={"topic": "entertainment", "lang": "en", "max": 20, "token": gnews_key},
            timeout=25,
        )
        response.raise_for_status()
        articles.extend(response.json().get("articles", []))
    if not articles:
        raise RuntimeError("Set NEWS_API_KEY and/or GNEWS_API_KEY in repository Actions secrets.")
    random.shuffle(articles)
    for item in articles:
        title = clean(item.get("title"))
        url = clean(item.get("url") or item.get("link"))
        description = clean(item.get("description") or item.get("content"))
        if title and url.startswith(("https://", "http://")) and description:
            source = clean((item.get("source") or {}).get("name"))
            source_text = fetch_source_text(url)
            # A headline and a one-line feed teaser are not enough research for
            # an original article. Skip the candidate instead of padding it.
            if len(source_text.split()) < 350:
                print(f"Skipping {url}: source page yielded fewer than 350 usable words.", flush=True)
                continue
            return [{"title": title, "url": url, "description": description,
                     "source_text": source_text, "source": source,
                     "image": clean(item.get("urlToImage") or item.get("image"))}]
    raise RuntimeError("The news feeds returned no usable articles with source links and descriptions.")


class _ArticleTextParser(HTMLParser):
    """Collect readable paragraph text from article/main regions without a dependency."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.region_depth = 0
        self.paragraph_depth = 0
        self.current: list[str] = []
        self.paragraphs: list[tuple[bool, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_map = dict(attrs)
        if tag in {"article", "main"} or attrs_map.get("role") == "main":
            self.region_depth += 1
        if tag == "p":
            self.paragraph_depth += 1
            if self.paragraph_depth == 1:
                self.current = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "p" and self.paragraph_depth:
            self.paragraph_depth -= 1
            if not self.paragraph_depth:
                text = clean(" ".join(self.current))
                if text:
                    self.paragraphs.append((self.region_depth > 0, text))
        elif tag in {"article", "main"} and self.region_depth:
            self.region_depth -= 1

    def handle_data(self, data: str) -> None:
        if self.paragraph_depth:
            self.current.append(data)


def fetch_source_text(url: str) -> str:
    """Fetch the linked reporting so article generation can add grounded context."""
    try:
        response = requests.get(
            url,
            headers={"User-Agent": USER_AGENT, "Accept": "text/html"},
            timeout=(10, 25),
        )
        response.raise_for_status()
        if "html" not in response.headers.get("Content-Type", "").lower():
            return ""
        parser = _ArticleTextParser()
        parser.feed(response.text[:2_000_000])
        preferred = [text for in_region, text in parser.paragraphs if in_region]
        paragraphs = preferred or [text for _, text in parser.paragraphs]
        # Avoid boilerplate and tiny fragments; cap prompt size while keeping
        # enough of the reporting to support a useful, specific explanation.
        paragraphs = [p for p in paragraphs if len(p.split()) >= 8]
        return "\n\n".join(paragraphs)[:24000]
    except (requests.RequestException, ValueError) as exc:
        print(f"Could not retrieve source article {url}: {type(exc).__name__}.", flush=True)
        return ""


def article_completeness(data: dict[str, Any]) -> tuple[int, int, int]:
    """Count usable sections, paragraphs, and words in common Groq response shapes."""
    sections = data.get("sections") or []
    usable: list[list[str]] = []
    if isinstance(sections, list):
        for section in sections:
            paragraph_data = section
            if isinstance(section, dict):
                paragraph_data = (
                    section.get("paragraphs") or section.get("body")
                    or section.get("content") or section.get("text") or []
                )
            if isinstance(paragraph_data, str):
                paragraphs = [clean(p) for p in re.split(r"\n\s*\n", paragraph_data) if clean(p)]
                if not paragraphs and clean(paragraph_data):
                    paragraphs = [clean(paragraph_data)]
            elif isinstance(paragraph_data, list):
                paragraphs = [clean(p) for p in paragraph_data if clean(p)]
            else:
                paragraphs = []
            if paragraphs:
                usable.append(paragraphs)

    if len(usable) < 3:
        flat = data.get("paragraphs") or data.get("body") or []
        if isinstance(flat, str):
            flat = [p for p in re.split(r"\n\s*\n", flat) if clean(p)]
        if isinstance(flat, list):
            flat = [clean(p) for p in flat if clean(p)]
            if len(flat) >= 3:
                usable = [flat[0::3], flat[1::3], flat[2::3]]

    paragraph_count = sum(len(group) for group in usable)
    word_count = sum(len(paragraph.split()) for group in usable for paragraph in group)
    return len(usable), paragraph_count, word_count


def generate_article(story: dict[str, str]) -> tuple[str, str, list[str], str]:
    """Return article title, body HTML, and labels using Groq."""
    groq_key = os.getenv("GROQ_API_KEY")
    if not groq_key:
        raise RuntimeError("GROQ_API_KEY is missing from GitHub Actions secrets.")
    prompt = f"""Write an original, reader-first entertainment article that helps a reader understand this specific report.
Use the source reporting as factual evidence, but do not copy its wording or reproduce long passages. Attribute claims and distinguish confirmed details from speculation. Do not invent quotes, facts, dates, motives, reactions, legal outcomes, or confirmation.
Explain the event, the relevant context present in the source, why it matters to readers, and what remains unknown. Include concrete details from the reporting throughout. If the available evidence cannot support a useful article, return a JSON object with an empty title and explain that in an empty sections array so publication is blocked. Avoid generic filler, repeated points, and keyword stuffing.
Return only valid JSON with these keys: title, dek, meta_description, sections, labels.
title: descriptive, accurate, concise (about 50-65 characters, never misleading).
dek: one short introductory summary.
meta_description: accurate search snippet, 140-160 characters.
sections: array of 4 or 5 objects, each with a story-specific heading and 2-3 substantive paragraphs. Each paragraph should contribute a distinct, evidence-based point. Total article body must be at least 450 words, excluding headings, dek, and summary.
labels: array of 3-5 concise Blogger labels.

Source headline: {story['title']}
Source summary: {story['description']}
Source reporting (use as facts, not text to paraphrase sentence by sentence):
{story.get('source_text', '')}
Publisher: {story['source'] or urlparse(story['url']).netloc}
Source URL: {story['url']}
"""
    retryable_statuses = {408, 429, 500, 502, 503, 504}
    groq_model = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b").strip()
    last_error = "unknown Groq API error"
    data = None
    for attempt, delay in enumerate((0, 4, 10, 18), start=1):
        if delay:
            print(f"Groq retry {attempt}/4 after {delay}s.", flush=True)
            time.sleep(delay)
        try:
            print(f"Requesting article generation from Groq model {groq_model} (attempt {attempt}/4)...", flush=True)
            response = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {groq_key}"},
                json={
                    "model": groq_model,
                    "messages": [
                        {"role": "system", "content": "Return a valid JSON object only. Follow the user's instructions and do not invent facts."},
                        {
                            "role": "user",
                            "content": prompt + (
                                "\nThe last draft did not meet the article length or structure requirement. "
                                "Return valid JSON with 4 story-specific sections and 2 substantive paragraphs per section. "
                                "Make the body at least 450 words, with distinct details and no repetition."
                                if attempt > 1 else ""
                            ),
                        },
                    ],
                    "response_format": {"type": "json_object"},
                    "temperature": 0.5,
                    # GPT-OSS may spend a substantial portion of its completion
                    # budget reasoning before emitting the JSON body.
                    "max_completion_tokens": 8000,
                },
                timeout=90,
            )
            # Groq's JSON-constrained output can intermittently reject a
            # completion from GPT-OSS with json_validate_failed. Treat that
            # provider validation error as retryable, just like throttling.
            if response.status_code in retryable_statuses or (
                response.status_code == 400 and "json_validate_failed" in response.text
            ):
                last_error = f"Groq HTTP {response.status_code}: {' '.join(response.text.split())[:500]}"
                print(f"Groq response was not complete ({last_error}); retrying with a fresh completion.", flush=True)
                continue
            response.raise_for_status()
            raw = response.json()["choices"][0]["message"]["content"]
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise TypeError("Groq response JSON was not an object")
            section_count, paragraph_count, word_count = article_completeness(data)
            if not data.get("title") or section_count < 4 or paragraph_count < 8 or word_count < 450:
                last_error = (
                    f"incomplete article ({section_count} sections, {paragraph_count} paragraphs, "
                    f"{word_count} words)"
                )
                print(f"Groq returned {last_error}; requesting a complete article on retry.", flush=True)
                data = None
                continue
            print(f"Groq article generation succeeded with {groq_model}.", flush=True)
            break
        except (requests.Timeout, requests.ConnectionError) as exc:
            last_error = f"Groq temporary network error: {type(exc).__name__}"
        except (requests.HTTPError, KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
            if isinstance(exc, requests.HTTPError):
                code = exc.response.status_code if exc.response is not None else "unknown"
                detail = " ".join(exc.response.text.split())[:500] if exc.response is not None else str(exc)
                raise RuntimeError(f"Groq request failed (HTTP {code}) for {groq_model}: {detail}") from exc
            last_error = f"invalid Groq response: {type(exc).__name__}"
            break
    if data is None:
        raise RuntimeError(
            f"Groq article generation failed after 4 attempts for {groq_model}. "
            f"Last error: {last_error}. No Blogger post was created."
        )
    title = clean(data.get("title") or data.get("headline") or story["title"])[:100]
    sections = data.get("sections", [])
    dek = clean(data.get("dek") or data.get("intro"))
    meta_description = clean(data.get("meta_description") or data.get("description") or dek)[:160]
    valid_sections = []
    for section in sections:
        if isinstance(section, dict):
            heading = clean(section.get("heading") or section.get("title") or section.get("h2"))
            paragraph_data = section.get("paragraphs") or section.get("body") or section.get("content") or section.get("text") or []
        else:
            heading, paragraph_data = "", section
        if isinstance(paragraph_data, str):
            paragraphs = [clean(p) for p in re.split(r"\n\s*\n", paragraph_data) if clean(p)]
        elif isinstance(paragraph_data, list):
            paragraphs = [clean(p) for p in paragraph_data if clean(p)]
        else:
            paragraphs = []
        if paragraphs:
            valid_sections.append((heading, paragraphs[:4]))

    # Groq models sometimes return the requested prose as a flat paragraph list.
    # Regroup that valid prose into three article sections instead of rejecting it.
    if len(valid_sections) < 3:
        flat_paragraphs = data.get("paragraphs") or data.get("body") or []
        if isinstance(flat_paragraphs, str):
            flat_paragraphs = [p.strip() for p in re.split(r"\n\s*\n", flat_paragraphs) if p.strip()]
        if isinstance(flat_paragraphs, list):
            flat_paragraphs = [clean(p) for p in flat_paragraphs if clean(p)]
            if len(flat_paragraphs) >= 3:
                headings = data.get("section_headings") or []
                fallback_headings = ["What the report says", "Why this story matters", "What remains unclear"]
                valid_sections = []
                groups = [flat_paragraphs[0::3], flat_paragraphs[1::3], flat_paragraphs[2::3]]
                for index, paragraphs in enumerate(groups):
                    heading = clean(headings[index]) if isinstance(headings, list) and index < len(headings) else ""
                    valid_sections.append((heading or fallback_headings[index], paragraphs))

    paragraph_count = sum(len(paragraphs) for _, paragraphs in valid_sections)
    article_word_count = sum(len(paragraph.split()) for _, paragraphs in valid_sections for paragraph in paragraphs)
    fallback_headings = ["What happened", "What the report says", "What happens next"]
    valid_sections = [
        (heading or fallback_headings[index % len(fallback_headings)], paragraphs)
        for index, (heading, paragraphs) in enumerate(valid_sections)
    ]
    if not title or len(valid_sections) < 4 or paragraph_count < 8 or article_word_count < 450:
        raise RuntimeError(
            f"Groq returned an article that is too incomplete to publish "
            f"({len(valid_sections)} sections, {paragraph_count} paragraphs, {article_word_count} words). "
            "Nothing was published; retry the workflow."
        )

    body = []
    if dek:
        body.append(f'<p class="article-dek"><strong>{html.escape(dek)}</strong></p>')
    if meta_description:
        body.append(f'<p class="article-summary"><strong>Summary:</strong> {html.escape(meta_description)}</p>')
    image = story.get("image")
    if image.startswith("https://"):
        alt_text = f"Related image accompanying the report: {title}"
        publisher = story["source"] or urlparse(story["url"]).netloc
        caption = f"Image accompanying the report from {publisher}."
        body.append(
            '<figure style="width:100%;max-width:900px;margin:20px auto;text-align:center;">'
            '<div style="width:100%;aspect-ratio:16/9;overflow:hidden;background:#f2f2f2;">'
            f'<img src="{html.escape(image, quote=True)}" '
            f'alt="{html.escape(alt_text, quote=True)}" '
            'loading="lazy" referrerpolicy="no-referrer" '
            'style="display:block;width:100%;height:100%;object-fit:contain;margin:0 auto;" />'
            '</div>'
            + (f'<figcaption style="font-size:0.9em;color:#555;margin-top:6px;">{html.escape(caption)}</figcaption>' if caption else '')
            + '</figure>'
        )
    for heading, paragraphs in valid_sections:
        body.append(f"<h2>{html.escape(heading)}</h2>")
        body.extend(f"<p>{html.escape(paragraph)}</p>" for paragraph in paragraphs)
    publisher = story["source"] or urlparse(story["url"]).netloc
    body.append(
        '<p><strong>Source:</strong> '
        f'<a href="{html.escape(story["url"], quote=True)}" rel="nofollow noopener">'
        f"{html.escape(publisher)}</a></p>"
    )
    labels = [clean(label)[:40] for label in data.get("labels", []) if clean(label)]
    return title, "\n".join(body), labels, meta_description


def blogger_service():
    required = ("BLOGGER_CLIENT_ID", "BLOGGER_CLIENT_SECRET", "BLOGGER_REFRESH_TOKEN")
    missing = [name for name in required if not os.getenv(name)]
    if missing:
        raise RuntimeError("Missing GitHub Actions secrets: " + ", ".join(missing))
    blog_id = os.getenv("BLOGGER_BLOG_ID")
    if not blog_id:
        raise RuntimeError(
            "BLOGGER_BLOG_ID is empty. Add your numeric Blogger blog ID as a repository "
            "Actions secret named BLOGGER_BLOG_ID, then rerun this workflow."
        )
    print("Refreshing Blogger authorization...", flush=True)
    credentials = Credentials(
        token=None,
        refresh_token=os.environ["BLOGGER_REFRESH_TOKEN"],
        token_uri="https://oauth2.googleapis.com/token",
        client_id=os.environ["BLOGGER_CLIENT_ID"],
        client_secret=os.environ["BLOGGER_CLIENT_SECRET"],
        scopes=[BLOGGER_SCOPE],
    )
    try:
        credentials.refresh(Request())
    except RefreshError as exc:
        message = str(exc).lower()
        if "invalid_grant" in message or "expired or revoked" in message:
            raise RuntimeError(
                "Blogger OAuth refresh failed: BLOGGER_REFRESH_TOKEN has expired, was revoked, "
                "or does not match the configured OAuth client. Re-authorize the Blogger account "
                "with the Blogger API scope, then replace the BLOGGER_REFRESH_TOKEN repository "
                "Actions secret (and verify BLOGGER_CLIENT_ID/SECRET belong to that same OAuth client)."
            ) from exc
        raise RuntimeError(f"Blogger OAuth refresh failed: {exc}") from exc
    print("Blogger authorization ready.", flush=True)
    return build("blogger", "v3", credentials=credentials, cache_discovery=False), blog_id


def already_posted(service, blog_id: str, candidate: str, source_url: str = "") -> bool:
    """Skip stories whose source URL or title already appears in a live post or draft."""
    normalized = re.sub(r"[^a-z0-9]+", " ", candidate.lower()).strip()
    token_set = {word for word in normalized.split() if len(word) > 3}
    normalized_url = html.unescape(source_url).rstrip("/")
    for status in ("LIVE", "DRAFT", "SCHEDULED"):
        page_token = None
        while True:
            result = service.posts().list(
                blogId=blog_id,
                status=status,
                fetchBodies=bool(normalized_url),
                maxResults=100,
                pageToken=page_token,
            ).execute()
            for post in result.get("items", []):
                existing_content = html.unescape(post.get("content") or "")
                if normalized_url and normalized_url in existing_content:
                    print("This source URL already appears in a Blogger post; skipping duplicate story.", flush=True)
                    return True
                existing = re.sub(r"[^a-z0-9]+", " ", clean(post.get("title")).lower()).strip()
                existing_tokens = {word for word in existing.split() if len(word) > 3}
                if normalized == existing or (token_set and len(token_set & existing_tokens) / len(token_set) >= 0.8):
                    print("A post with a matching title already exists; skipping this story.", flush=True)
                    return True
            page_token = result.get("nextPageToken")
            if not page_token:
                break


def main() -> None:
    print("Checking Blogger configuration before contacting news or Groq...", flush=True)
    service, blog_id = blogger_service()
    print("Blogger settings validated. Starting news lookup.", flush=True)
    story = get_news()[0]
    print(f"Selected story: {story['title']}", flush=True)
    if already_posted(service, blog_id, story["title"], story["url"]):
        return
    title, content, labels, meta_description = generate_article(story)
    print("Publishing Blogger post...", flush=True)
    result = service.posts().insert(
        blogId=blog_id,
        isDraft=False,
        body={"kind": "blogger#post", "title": title, "content": content, "labels": labels},
    ).execute()
    print("Blogger post published.", flush=True)
    print(f"Published title: {title}", flush=True)
    post_url = clean(result.get("url"))
    print(f"Post URL: {post_url or '(URL not returned)'}", flush=True)
    if not post_url.startswith(("https://", "http://")):
        raise RuntimeError("Blogger published the article but returned no valid post URL; social posts were not attempted.")
    publish_social_posts(title, meta_description or story["description"], labels, post_url, story.get("image", ""))
    if meta_description:
        print(f"Suggested Blogger search description (add in post Settings): {meta_description}", flush=True)


if __name__ == "__main__":
    main()

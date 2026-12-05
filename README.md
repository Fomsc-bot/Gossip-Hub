# Gossip Hub

Gossip Hub automates entertainment-news content creation. It gathers a story, prepares a script and voice-over, renders a video, and publishes it through the configured platform workflow.

[![Test workflow status](https://github.com/Fomsc-bot/Gossip-Hub/actions/workflows/test1.yml/badge.svg)](https://github.com/Fomsc-bot/Gossip-Hub/actions/workflows/test1.yml)

The badge shows the latest status for the **Test** workflow (`test1.yml`). Click it to open that workflow's runs. GitHub's badge editor may also offer optional branch or event filters; this README uses no extra filters.

## GitHub Actions workflows

These are the workflows documented here:

| Workflow | Purpose | Runs |
|---|---|---|
| [Test (`test1.yml`)](https://github.com/Fomsc-bot/Gossip-Hub/actions/workflows/test1.yml) | Runs `main3.py` with the Pre-Publish Agent to create, audit, and upload a YouTube Short. | Scheduled and manual (`workflow_dispatch`) |
| [Blogger (`publish_blogger.yml`)](https://github.com/Fomsc-bot/Gossip-Hub/actions/workflows/publish_blogger.yml) | Publishes a Blogger article and shares related content to connected social platforms. | Scheduled and manual |
| [Long-form video (`run_long.yml`)](https://github.com/Fomsc-bot/Gossip-Hub/actions/workflows/run_long.yml) | Runs `main_long.py` with the Pre-Publish Agent to create, audit, and upload a long-form YouTube video. | Scheduled and manual |
| [Performance & Growth Agent (`viral_growth_agent.yml`)](https://github.com/Fomsc-bot/Gossip-Hub/actions/workflows/viral_growth_agent.yml) | Runs `agents/performance_agent.py` to pull YouTube metrics, optimize underperforming metadata/comments/thumbnails, queue viral follow-ups, and update `agent_state/viral_strategy.json`. | Every 6 hours and manual (`dry_run` supported) |

To run one manually, open its workflow page, choose **Run workflow**, select the branch, and start the run. Automated schedules use UTC in the workflow files.

## How content is made

The Python pipeline uses NewsAPI, GNews, and Google News RSS to find entertainment stories, runs two **100% free autonomous AI agents** (`agents/pre_publish_agent.py` and `agents/performance_agent.py`) powered by free-tier Groq/Gemini LLMs, free `edge-tts` neural voices (with `gTTS` fallback), and `ffmpeg`/`ffprobe` quality gates, and shares persistent learning memory via `agent_state/`.

The main entry points are:

- `main3.py` — YouTube Shorts pipeline used by `test1.yml` (integrated with the Pre-Publish Agent).
- `main_long.py` — long-form YouTube video pipeline used by `run_long.yml` (integrated with the Pre-Publish Agent).
- `blogger_publisher.py` — Blogger article and related social publishing.
- `agents/pre_publish_agent.py` — Pre-Publish Viral Quality & Production Agent (ranks viral stories, crafts CTR titles/scripts/tags, synthesizes neural voices, and runs full MP4/audio/frame QA before upload).
- `agents/performance_agent.py` — Autonomous Performance & Growth Agent (tracks YouTube metrics/comments, updates underperforming titles/descriptions/tags/thumbnails, posts engagement comments, queues viral breakouts, and dispatches follow-up workflows).
- `scripts/authorize_youtube_agent.py` — Optional one-time local helper if your `YT_REFRESH_TOKEN` only has `youtube.upload` scope and needs `youtube.force-ssl` + `yt-analytics.readonly` to unlock live YouTube edits and analytics.

Generated and intermediate files are stored under `work/` and are excluded from Git.

## Configure GitHub Actions secrets

Add credentials under **Repository → Settings → Secrets and variables → Actions**. Never commit API keys, OAuth tokens, Facebook cookies, or client-secret files.

| Secret | Used by | Purpose |
|---|---|---|
| `NEWS_API_KEY` | All four workflows | NewsAPI access. |
| `GNEWS_API_KEY` | Facebook Reels, Blogger, Long-form | GNews access/fallback. |
| `YT_CLIENT_ID`, `YT_CLIENT_SECRET`, `YT_REFRESH_TOKEN` | Test, Blogger, Long-form | YouTube OAuth credentials. |
| `FB_COOKIES_JSON` | Facebook Reels | Playwright Facebook session storage state. |
| `FB_PAGE_ID` | Blogger | Facebook Page target for Blogger's social sharing. |
| `FB_PAGE_ACCESS_TOKEN` | Blogger | Facebook Graph API Page publishing. |
| `BLOGGER_CLIENT_ID`, `BLOGGER_CLIENT_SECRET`, `BLOGGER_REFRESH_TOKEN` | Blogger | Blogger OAuth credentials. |
| `BLOGGER_BLOG_ID` | Blogger | Numeric Blogger blog ID. |

If the Blogger workflow reports `invalid_grant` while refreshing authorization, the saved
`BLOGGER_REFRESH_TOKEN` has expired or been revoked, or it belongs to a different OAuth
client. Re-authorize the Blogger account with the Blogger API scope and update the
`BLOGGER_REFRESH_TOKEN` repository Actions secret; make sure the client ID and secret
come from the same OAuth client used to issue that token.
| `GROQ_API_KEY` | Blogger | Article drafting. |
| `GEMINI_API_KEY` | Long-form | Gemini-powered scripting. |
| `PEXELS_API_KEY` | Long-form | Optional/fallback visual assets. |
| `MUSIC_URL` | Long-form | Optional music asset URL. |

The Facebook Reels workflow also sets `FB_PAGE_ID` directly in its YAML, so it does not require that secret for its current target. It does require `FB_COOKIES_JSON`.

## Run locally

Use Python 3.11, install FFmpeg, and install the Python requirements:

```bash
git clone https://github.com/Fomsc-bot/Gossip-Hub.git
cd Gossip-Hub
python -m venv .venv
```

Activate the virtual environment, then run:

```bash
python -m pip install --upgrade pip
pip install -r requirements.txt
```

Set the environment variables needed by the selected pipeline before running it. For Facebook browser publishing, install Playwright and Chromium as well:

```bash
pip install playwright
playwright install chromium
```

The workflow's browser preflight checks Facebook login and Page publishing access before it renders and uploads a Reel.

## Troubleshooting

- **Workflow fails because a credential is missing:** check the workflow's secrets table above and confirm the secret name matches exactly.
- **Facebook shows “Use another profile” or cannot open the Reel composer:** the saved session is not reaching the logged-in feed. Export a fresh `FB_COOKIES_JSON` while logged into the correct account (see [Facebook setup](FB_PLAYWRIGHT_SETUP.md)), update the repository secret, and rerun the preflight. The workflow will save `fb_profile_chooser.png` when it detects the saved-profile chooser.
- **Check screenshots from a Facebook run:** open the run's `facebook-reel-browser-debug` artifact. It contains browser screenshots and, when available, the recorded browser video.
- **A workflow badge is red:** click the badge or workflow link to inspect the failing run's logs.

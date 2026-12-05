"""Unit & integration tests for Pre-Publish Agent and Performance & Growth Agent."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agents import image_fetcher, performance_agent, pre_publish_agent, state_store, thumbnail, voice_engine


class AgentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.orig_state_dir = state_store.STATE_DIR
        self.orig_pub = state_store.PUBLISHED_FILE
        self.orig_strat = state_store.STRATEGY_FILE
        self.orig_rep = state_store.REPORT_FILE
        self.orig_perf_rep = performance_agent.REPORT_FILE

        state_store.STATE_DIR = self.tmp_path
        state_store.PUBLISHED_FILE = self.tmp_path / "published_videos.json"
        state_store.STRATEGY_FILE = self.tmp_path / "viral_strategy.json"
        state_store.REPORT_FILE = self.tmp_path / "latest_report.md"
        performance_agent.REPORT_FILE = state_store.REPORT_FILE

    def tearDown(self) -> None:
        state_store.STATE_DIR = self.orig_state_dir
        state_store.PUBLISHED_FILE = self.orig_pub
        state_store.STRATEGY_FILE = self.orig_strat
        state_store.REPORT_FILE = self.orig_rep
        performance_agent.REPORT_FILE = self.orig_perf_rep
        self.tmp.cleanup()

    def test_state_store_and_deduplication(self) -> None:
        state_store.record_published_video(
            video_id="vid123",
            video_format="short",
            title="Taylor Swift Surprise Reveal?! #Shorts",
            description="Details",
            tags=["shorts"],
            source_headline="Taylor Swift reveals surprise album release date",
            source_url="https://example.com/taylor-album",
            voice="en-US-AndrewMultilingualNeural",
            topic_keywords=["taylor", "swift", "album"],
            duration_sec=34.5,
            quality_score=95,
        )
        self.assertTrue(state_store.is_story_already_published("Taylor Swift reveals surprise album release date"))
        self.assertTrue(state_store.is_story_already_published("Different title", "https://example.com/taylor-album/"))
        self.assertFalse(state_store.is_story_already_published("Oscars 2026 Winners Full List Announced"))

    def test_pre_publish_story_ranking_and_package_audit(self) -> None:
        strat = state_store.load_strategy()
        strat["queued_followups"].append(
            {"id": "fq1", "topic": "Oscars Slap Drama", "consumed": False}
        )
        state_store.save_strategy(strat)

        articles = [
            {"title": "Local theater opens new lobby", "description": "Minor event", "url": "https://a.com/1", "urlToImage": "https://a.com/1.jpg"},
            {"title": "Oscars Slap Drama: Shocking Secret Exposed", "description": "Huge scandal revealed after ceremony", "url": "https://a.com/2", "urlToImage": "https://a.com/2.jpg"},
        ]
        ranked = pre_publish_agent.rank_candidate_articles(articles)
        self.assertEqual(len(ranked), 2)
        self.assertIn("Oscars", ranked[0]["title"])
        self.assertEqual(ranked[0]["_followup_id"], "fq1")

        with patch("agents.pre_publish_agent.generate_json", return_value=None):
            pkg = pre_publish_agent.create_viral_package(
                headline="Celebrity Feud Shocking Twist [+1400 chars]",
                description="Insiders leaked new messages online.",
                lead="",
                source_url="https://example.com/story",
                video_format="short",
            )
        self.assertIn("#Shorts", pkg["title"])
        self.assertNotIn("[+1400 chars]", pkg["title"])
        self.assertGreaterEqual(len(pkg["segments"]), 3)
        self.assertGreaterEqual(pkg["quality_score"], 70)

    def test_video_qa_gate_and_auto_repair_overlong_short(self) -> None:
        ffmpeg_bin, _ = pre_publish_agent._find_ffmpeg_bins()
        if not ffmpeg_bin:
            self.skipTest("ffmpeg binary not found")

        # 1. Generate a 63-second 1080x1920 video with visible color bars + audible tone
        overlong_mp4 = self.tmp_path / "overlong_short.mp4"
        cmd = [
            ffmpeg_bin,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "smptebars=size=1080x1920:rate=10:duration=63",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=63",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(overlong_mp4),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr[-300:])

        approved, report = pre_publish_agent.audit_and_repair_video(overlong_mp4, video_format="short")
        self.assertTrue(approved, msg=f"Expected auto-repair to approve Short, got: {report}")
        self.assertLessEqual(report["duration_sec"], 59.5)
        self.assertEqual(report["width"], 1080)
        self.assertEqual(report["height"], 1920)

        # 2. Verify a silent black video is blocked
        bad_mp4 = self.tmp_path / "black_silent.mp4"
        cmd_bad = [
            ffmpeg_bin,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=1080x1920:r=10:d=5",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            str(bad_mp4),
        ]
        subprocess.run(cmd_bad, check=True, capture_output=True, timeout=60)
        approved_bad, report_bad = pre_publish_agent.audit_and_repair_video(bad_mp4, video_format="short")
        self.assertFalse(approved_bad)
        self.assertIn("missing_audio_stream", report_bad["failures"])

    def test_thumbnail_and_voice_cleaning(self) -> None:
        cleaned = voice_engine.clean_speech_text("Breaking #Shorts! Check https://x.com/abc [+900 chars] now!")
        self.assertNotIn("https://", cleaned)
        self.assertNotIn("[+900 chars]", cleaned)
        self.assertIn("Shorts", cleaned)

        from io import BytesIO
        from PIL import Image
        buf = BytesIO()
        Image.new("RGB", (640, 480), (120, 40, 80)).save(buf, format="JPEG")

        thumb = self.tmp_path / "thumb.jpg"
        with patch.object(thumbnail, "fetch_real_image_bytes", return_value=(buf.getvalue(), "https://img.example/photo.jpg")):
            thumbnail.create_viral_thumbnail("Major Star Reveals Secret", thumb)
        self.assertTrue(thumb.exists())
        self.assertGreater(thumb.stat().st_size, 5000)

    def test_image_fetcher_never_returns_gradient(self) -> None:
        from io import BytesIO
        from PIL import Image
        buf = BytesIO()
        Image.new("RGB", (800, 600), (20, 90, 140)).save(buf, format="JPEG")

        # Falls back to Wikimedia/Pexels real photo if primary URL fails
        with patch.object(image_fetcher, "download_verified_image", side_effect=[RuntimeError("403"), buf.getvalue()]), \
             patch.object(image_fetcher, "extract_og_image_from_article", return_value="https://example.com/og.jpg"):
            data, used = image_fetcher.fetch_real_image_bytes(
                primary_url="https://blocked.example/img.jpg",
                article_url="https://example.com/post",
                headline="Taylor Swift Concert News",
            )
            self.assertEqual(used, "https://example.com/og.jpg")
            self.assertGreater(len(data), 100)

        # Raises instead of generating a gradient if zero real images exist
        with patch.object(image_fetcher, "download_verified_image", side_effect=RuntimeError("fail")), \
             patch.object(image_fetcher, "extract_og_image_from_article", return_value=""), \
             patch.object(image_fetcher, "search_pexels_image_urls", return_value=[]), \
             patch.object(image_fetcher, "search_wikimedia_image_urls", return_value=[]):
            with self.assertRaises(RuntimeError):
                image_fetcher.fetch_real_image_bytes(primary_url="", headline="No Image Anywhere")

    def test_performance_agent_executes_actions(self) -> None:
        now = datetime.now(timezone.utc)
        published = {
            "channel_id": "UC_TEST",
            "videos": [
                {
                    "video_id": "viral_1",
                    "format": "short",
                    "title": "Massive Breakout #Shorts",
                    "description": "Hit story",
                    "tags": ["shorts"],
                    "voice": "en-US-AndrewMultilingualNeural",
                    "topic_keywords": ["celebrity", "breakup"],
                    "published_at": (now - timedelta(hours=12)).isoformat(),
                    "metrics": {},
                    "metadata_revisions": 0,
                    "engagement_comment_posted": False,
                    "actions_taken": [],
                },
                {
                    "video_id": "stalled_1",
                    "format": "short",
                    "title": "Quiet Story #Shorts",
                    "description": "Old desc",
                    "tags": ["news"],
                    "voice": "en-US-AriaNeural",
                    "topic_keywords": ["award"],
                    "published_at": (now - timedelta(hours=24)).isoformat(),
                    "metrics": {},
                    "metadata_revisions": 0,
                    "engagement_comment_posted": False,
                    "actions_taken": [],
                },
            ],
        }
        state_store.save_published(published)

        fake_metrics = {
            "viral_1": {
                "video_id": "viral_1",
                "title": "Massive Breakout #Shorts",
                "description": "Hit story",
                "tags": ["shorts"],
                "category_id": "24",
                "published_at": (now - timedelta(hours=12)).isoformat(),
                "duration_sec": 35.0,
                "views": 4200,
                "likes": 310,
                "comments": 45,
            },
            "stalled_1": {
                "video_id": "stalled_1",
                "title": "Quiet Story #Shorts",
                "description": "Old desc",
                "tags": ["news"],
                "category_id": "24",
                "published_at": (now - timedelta(hours=24)).isoformat(),
                "duration_sec": 30.0,
                "views": 12,
                "likes": 0,
                "comments": 0,
            },
        }

        mock_yt = MagicMock()
        mock_yt.videos().update().execute.return_value = {}
        mock_yt.commentThreads().insert().execute.return_value = {}

        with patch.object(performance_agent, "_build_youtube_clients", return_value=(mock_yt, None, [])), \
             patch.object(performance_agent, "collect_metrics_and_comments", return_value=(fake_metrics, {"viral_1": ["Part 2 please!"]}, {"api_read_ok": True, "api_write_possible": True, "warnings": []})), \
             patch.object(performance_agent, "generate_json", return_value=None), \
             patch.object(performance_agent, "_dispatch_github_workflow", return_value=(True, "Dispatched run_long.yml")):
            result = performance_agent.run_performance_agent(dry_run=False)

        action_names = [a["action"] for a in result["actions"]]
        self.assertIn("optimize_video_metadata", action_names)
        self.assertIn("post_engagement_comment", action_names)
        self.assertIn("update_viral_strategy", action_names)
        self.assertIn("trigger_growth_workflow", action_names)

        updated_strategy = state_store.load_strategy()
        self.assertEqual(updated_strategy["channel_summary"]["top_video_id"], "viral_1")
        self.assertTrue(len(updated_strategy["queued_followups"]) >= 1)
        self.assertTrue(state_store.REPORT_FILE.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)

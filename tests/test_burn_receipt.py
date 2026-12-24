"""Simulated S3 + real production reservation, polling, output and cap checks."""

import asyncio
import hashlib
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

HOME = Path(__file__).resolve().parents[1] / "studio-lab"
sys.path[:0] = [str(HOME / "scripts"), str(HOME / "runtime" / "src")]

import burn_receipt
import engine
import view
from chain_parallelism.video_concat.client import EPISODE_MAX_DURATION_MS
from chain_parallelism.video_concat.errors import ConcatJobError

BODY = b"\x00\x00\x00\x18ftypisom" + b"test-only"
SHA = hashlib.sha256(BODY).hexdigest()


class BurnReceipt(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("network access")))
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.records = {}
        self.status = {}
        self.tid = "studio-lab-synthetic"
        self.prefix = "lab"
        self.day = "2025-12-31"
        self.download = Mock(side_effect=lambda bucket, key, dest: Path(dest).write_bytes(BODY))
        self.store = SimpleNamespace(
            lab_id=self.tid, bucket="validation", region="test", prefix=self.prefix,
            get_json=AsyncMock(side_effect=self.records.get),
            claim_json=AsyncMock(return_value=True),
            put_bytes=AsyncMock(side_effect=self.write),
            object_url=lambda key: "s3://validation/" + key,
            media_key=lambda tid, name: f"{self.prefix}/media/{self.day}/{tid}/{name}",
            concat_status_key=lambda tid, job: f"{self.prefix}/media/{self.day}/{tid}/concat/{job}.json",
            client=lambda: SimpleNamespace(download_file=self.download), verified_videos={},
        )
        self.invoke = AsyncMock(side_effect=self.submit)
        self.client = burn_receipt.LabConcatClient(
            store=self.store, invoker=SimpleNamespace(invoke_event=self.invoke),
            function_arn="offline", sleep=asyncio.sleep, run_dir=self.temp,
        )
        rev = "a" * 64
        root = self.store.object_url(self.store.media_key(self.tid, ""))
        self.kw = dict(task_id=self.tid, revision=rev, episode_limit=True, clip_count=3,
                       video_uri=root + "clean.mp4", ass_uri=root + f"subtitles_{self.tid}_ifc_{rev}.ass")
        self.probe = self.enterContext(patch.object(burn_receipt, "_probe", return_value=30416))

    def write(self, key, body, mime):
        self.records[key] = json.loads(body)

    def submit(self, arn, payload):
        status = {k: payload[k] for k in ("job_id", "task_id", "operation", "revision", "input_digest", "clip_count")}
        status.update(status="succeeded", output_uri=self.store.object_url(payload["output_key"]), output_sha256=SHA)
        status.update(self.status)
        self.raw = self.records[payload["status_key"]] = status
        return "offline"

    async def test_missing_duration_verifies_once_and_reuses_bytes(self):
        final = await self.client.burn_subtitles(**self.kw)
        self.assertNotIn("duration_ms", self.raw)
        self.assertEqual((final["duration_ms"], final["duration_source"]), (30416, "ffprobe"))
        self.assertEqual(final["content_sha256"], SHA)
        self.probe.assert_called_once()
        files = view.Files(None, {})
        state = {"artifacts": {"video_concat": final}}
        await engine.cache_media(state, files, self.store, self.temp)
        self.assertEqual(files.find(final).read_bytes(), BODY)
        state["artifacts"]["subtitles"] = {"status": "succeeded", "final_video": final,
                                         "clean_video": {"output_uri": self.kw["video_uri"]}}
        cards = {c["name"]: c for c in view.outputs(state, 6, files)}
        self.assertIn("30.416 秒", cards["字幕成片"]["text"])
        self.assertIn("ffprobe", cards["字幕成片"]["text"])
        self.assertEqual(cards["字幕成片"]["path"], str(files.find(final)))
        self.assertNotIn("path", cards["字幕"])
        self.assertNotIn("path", cards["无字幕母版"])
        self.download.assert_called_once()
        self.invoke.assert_awaited_once()

    async def test_normal_receipt_needs_no_probe_or_download(self):
        self.status.update(duration_ms=30000, output_sha256=None)
        final = await self.client.burn_subtitles(**self.kw)
        self.assertEqual(final["duration_ms"], 30000)
        self.assertNotIn("duration_source", final)
        self.probe.assert_not_called()
        self.download.assert_not_called()

    async def test_refuses_invalid_identity_result_duration_and_hash(self):
        for changes in (
            {"status": "failed"}, {"task_id": "other"}, {"job_id": "wrong"},
            {"revision": "b" * 64}, {"input_digest": "x"}, {"clip_count": 2},
            {"operation": "prepare_subtitles"}, {"output_uri": "s3://validation/other.mp4"},
            {"duration_ms": 0}, {"duration_ms": True}, {"duration_ms": "30416"},
            {"duration_ms": EPISODE_MAX_DURATION_MS+1}, {"output_sha256": None},
            {"output_sha256": "short"}, {"output_sha256": "b" * 64},
        ):
            with self.subTest(changes=changes):
                self.status = changes
                self.records.clear()
                with self.assertRaises(ConcatJobError):
                    await self.client.burn_subtitles(**self.kw)
                self.assertFalse(self.store.verified_videos)
        self.probe.assert_not_called()
        self.download.assert_called_once()  # only the well-formed but wrong SHA

    async def test_probe_cannot_override_cap(self):
        self.probe.return_value = EPISODE_MAX_DURATION_MS + 1
        with self.assertRaises(ConcatJobError):
            await self.client.burn_subtitles(**self.kw)
        self.assertEqual(list(self.temp.iterdir()), [])
        self.assertFalse(self.store.verified_videos)

    async def test_cross_day_recovery_never_creates_a_second_job(self):
        self.probe.side_effect = ConcatJobError("ffprobe unavailable")
        with self.assertRaisesRegex(ConcatJobError, "ffprobe"):
            await self.client.burn_subtitles(**self.kw)
        self.day = "2026-01-01"
        self.probe.side_effect = None
        result = await self.client.burn_subtitles(retry_failed=True, **self.kw)
        self.assertEqual(result["duration_ms"], 30416)
        self.assertIn("2025-12-31", result["output_uri"])
        self.invoke.assert_awaited_once()
        self.store.claim_json.assert_awaited_once()

    async def test_no_cap_has_no_fallback(self):
        self.kw["episode_limit"] = False
        result = await self.client.burn_subtitles(**self.kw)
        self.assertEqual(result["status"], "succeeded")
        self.download.assert_not_called()
        self.probe.assert_not_called()

    def test_failed_delivery_only_offers_the_clean_master(self):
        master = {"output_uri": self.kw["video_uri"]}
        state = {"artifacts": {"video_concat": master, "subtitles": {
            "status": "failed", "error": "duration not verified", "clean_video": master,
        }}}
        file = self.temp / "clean.mp4"
        file.write_bytes(BODY)
        files = view.Files(None, {})
        files.add(master["output_uri"], file)
        cards = {c["name"]: c for c in view.outputs(state, 6, files)}
        self.assertEqual(set(cards), {"无字幕母版", "字幕"})
        self.assertIn("duration not verified", cards["字幕"]["text"])
        self.assertNotIn("path", cards["字幕"])
        self.assertEqual(cards["无字幕母版"]["path"], str(file))


class DurationProbe(unittest.TestCase):
    def test_requires_local_probe_and_video(self):
        path = Path("local.mp4")
        with patch.object(shutil, "which", return_value=None):
            with self.assertRaisesRegex(ConcatJobError, "ffprobe"):
                burn_receipt._probe(path)
        with patch.object(shutil, "which", return_value="ffprobe"), patch("subprocess.run") as run:
            for duration in ("NaN", "Infinity", "N/A", "0", "-1"):
                run.return_value.stdout = json.dumps({"format": {"duration": duration},
                                                       "streams": [{"width": 1280, "height": 720}]})
                with self.assertRaises(ConcatJobError):
                    burn_receipt._probe(path)
            run.return_value.stdout = '{"format":{"duration":"30.416016"},"streams":[]}'
            with self.assertRaises(ConcatJobError):
                burn_receipt._probe(path)
            run.return_value.stdout = '{"format":{"duration":"30.416016"},"streams":[{"width":1280,"height":720}]}'
            self.assertEqual(burn_receipt._probe(path), 30416)


if __name__ == "__main__":
    unittest.main()

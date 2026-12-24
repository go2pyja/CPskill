"""Offline integration tests for the bundled structured calls and local recorder."""

import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

HOME = Path(__file__).resolve().parents[1] / "studio-lab"
sys.path[:0] = [str(HOME / "scripts"), str(HOME / "runtime" / "src")]

from langchain_core.messages import AIMessage

from engine import Recorder, writer
from view import Files, outputs
from chain_parallelism.creative import frame_assessment
from chain_parallelism.llm_gateway.output_validation import StructuredOutputValidationError
from chain_parallelism.llm_gateway.params import StepParams
from chain_parallelism.srt_worker import SrtWorkerDeps, review_subtitles
from chain_parallelism.subtitles.schema import SubtitleEvidence, TranscriptUnit


def reply(**payload):
    return AIMessage(
        content=json.dumps(payload, ensure_ascii=False),
        usage_metadata={
            "input_tokens": 20, "output_tokens": 8, "total_tokens": 28,
            "output_token_details": {"reasoning": 3},
        },
    )


class StructuredRecorder(unittest.IsolatedAsyncioTestCase):
    def test_report_uses_review_of_current_frame(self):
        state = {"artifacts": {
            "first_frames": {"s1": {"revision": "new"}, "s2": {"revision": "ok"}},
            "frame_review_index": {
                "s1": {"old": {"status": "pass"}, "new": {"status": "unavailable"}},
                "s2": {"ok": {"status": "pass"}},
            },
        }}
        review, = outputs(state, 5, Files(None, state))
        self.assertIn("s1 · 未能看图", review["text"])
        self.assertIn("s2 · 通过", review["text"])

    def setUp(self):
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("network access")))
        self.recorder = Recorder("studio-lab-test", store=None, limit=2, preview=False)
        self.model = SimpleNamespace(ainvoke=AsyncMock())
        self.params = StepParams(model="offline", temperature=0, max_completion_tokens=1024)

    async def assess(self):
        state = {"artifacts": {
            "prompt_pairs": {"opening": {"image_prompt": "A cup", "video_prompt": "Pan left"}},
            "first_frames": {"opening": {"revision": "v1"}},
        }}
        runtime = SimpleNamespace(context=SimpleNamespace(
            task_id=self.recorder.task_id, reporter=self.recorder,
            stage_models={"manager": self.model}, stage_params={"manager": self.params},
        ))
        pixels = {"type": "image_url", "image_url": {"url": "offline-frame"}}
        with patch.object(frame_assessment, "image_block", return_value=pixels):
            return await frame_assessment.assess_frame(
                state, runtime, writer, {}, segment_id="opening", allow_rewrite=True
            )

    async def test_opening_records_reply_and_usage_without_image_url(self):
        answer = reply(status="pass", observation="杯子在桌上", suggestion="", revised_image_prompt="")
        self.model.ainvoke.return_value = answer
        finding = await self.assess()
        self.assertEqual(finding, json.loads(answer.content))
        self.model.ainvoke.assert_awaited_once()
        request = self.model.ainvoke.await_args
        self.assertEqual(request.kwargs["response_format"].json_schema.name, "creative_assess_opening")
        self.assertEqual(request.args[0][-1].content[-1]["image_url"]["url"], "offline-frame")
        row, = self.recorder.calls
        self.assertNotIn("offline-frame", json.dumps(row))
        self.assertEqual(row["reply"]["content"], answer.content)
        self.assertEqual((row["input"], row["output"], row["reasoning"]), (20, 8, 3))
        self.assertEqual(row["error"], "")

    async def test_model_failure_is_recorded_and_propagated(self):
        self.model.ainvoke.side_effect = RuntimeError("offline failure")
        with self.assertRaisesRegex(RuntimeError, "offline failure"):
            await self.assess()
        self.model.ainvoke.assert_awaited_once()
        row, = self.recorder.calls
        self.assertEqual(row["error"], "RuntimeError")
        self.assertEqual(row["reply"], "")
        self.assertIsNone(row["input"])

    async def test_invalid_opening_is_recorded_but_fails_validation(self):
        answer = reply(status="pass")
        self.model.ainvoke.return_value = answer
        with self.assertRaises(StructuredOutputValidationError):
            await self.assess()
        self.model.ainvoke.assert_awaited_once()
        row, = self.recorder.calls
        self.assertEqual(row["reply"]["content"], answer.content)
        self.assertEqual(row["output"], 8)

    async def test_subtitle_correction_counts_both_attempts(self):
        unit = TranscriptUnit(
            unit_id="u1", utterance_id="s1", text="你好", start_time=100,
            end_time=1100, granularity="sentence",
        )
        evidence = SubtitleEvidence(
            source_digest="0" * 64, text=unit.text, duration_ms=1200,
            width=1280, height=720, units=[unit],
        )
        answers = [
            reply(cues=[{"lines": [unit.text]}]),
            reply(cues=[{"start_unit_id": "u1", "end_unit_id": "u1", "lines": [unit.text]}]),
        ]
        self.model.ainvoke.side_effect = answers
        events = []
        document = await review_subtitles(
            evidence, deps=SrtWorkerDeps(self.model, self.params, self.recorder),
            writer=events.append, config={},
        )
        self.assertEqual(document.cues[0].lines, [unit.text])
        self.assertEqual([e["reason"] for e in events if e["type"] == "retry"], ["schema_validation"])
        self.assertEqual([e["attempt"] for e in events if e["type"] == "model_start"], [1, 2])
        self.assertEqual(self.recorder.n, 2)
        self.assertEqual([r["reply"]["content"] for r in self.recorder.calls], [a.content for a in answers])
        self.assertEqual([r["output"] for r in self.recorder.calls], [8, 8])


if __name__ == "__main__":
    unittest.main()

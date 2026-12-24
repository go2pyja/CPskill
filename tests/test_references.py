"""Each side of the reference gallery uses its own ordered, versioned records."""
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

HOME = Path(__file__).resolve().parents[1] / "studio-lab"
sys.path.insert(0, str(HOME / "scripts"))
import lab
import view


class ReferenceGallery(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.files = view.Files(None, {})

        def image(rid):
            path = self.tmp / (rid + ".img")
            path.write_bytes(b"\x89PNG\r\n\x1a\n" + rid.encode())
            uri = "s3://validation/" + rid
            sha = hashlib.sha256(path.read_bytes()).hexdigest()
            self.files.add(uri, path, sha)
            return {"resource_id": rid, "content_sha256": sha, "s3_url": uri}

        layout, asset, frame, extra = map(image, ("plan", "asset", "frame", "bucket"))
        self.art = {
            "layout_images": {"room": {"image": layout}},
            "asset_specs": {"asset": {"name": "角色设定图"}, "bucket": {"name": "水桶"}},
            "first_frames": {"s1": {"source_revisions": [layout, asset], "image": frame}},
            "render_manifest": {"segments": {"s1": {
                "source_revisions": [frame, layout, extra],
                "segment": {"segment_id": "s1"}, "result": {"s3_url": "s3://validation/clip"},
            }}},
        }
        self.s = {"artifacts": self.art}

    def test_two_distinct_orders_and_no_automatic_copy(self):
        first, = view.reference_sets(self.s, 5, self.files)
        video, = view.reference_sets(self.s, 6, self.files)
        self.assertEqual([i["key"] for i in first["images"]], ["plan", "asset"])
        self.assertEqual([i["key"] for i in video["images"]], ["frame", "plan", "bucket"])
        self.assertEqual(first["images"][0]["path"], video["images"][1]["path"])
        self.art.pop("render_manifest")
        self.assertEqual(view.reference_sets(self.s, 6, self.files), [])

    def test_missing_or_changed_version_never_shifts_later_slots(self):
        first = self.art["first_frames"]["s1"]
        first["source_revisions"][0]["content_sha256"] = "0" * 64
        first["source_revisions"].insert(1, None)
        refs, = view.reference_sets(self.s, 5, self.files)
        self.assertEqual(["path" in x for x in refs["images"]], [False, False, True])
        self.assertEqual([x["detail"]["slot"] for x in refs["images"]], [1, 2, 3])
        first["source_revisions"] = []
        refs, = view.reference_sets(self.s, 5, self.files)
        self.assertEqual(refs["images"], [])

    def test_unsent_does_not_override_recorded_version(self):
        jobs = [{"phase": "frames", "key": "s1", "ref_bindings": []}]
        refs, = view.reference_sets(self.s, 5, self.files, jobs=jobs)
        self.assertEqual(len(refs["images"]), 2)
        self.art["first_frames"].clear()
        refs, = view.reference_sets(self.s, 5, self.files, jobs=jobs, unsent=True)
        self.assertIn("未发送", refs["source"])
        self.assertEqual(refs["images"], [])

    def test_archive_version_requires_matching_media(self):
        row = {"kind": "video", "resource_key": "s1", "version": 2, "storage_uri": "s3://validation/clip"}
        refs, = view.reference_sets(self.s, 6, self.files, archive=[row])
        self.assertIn("v2", refs["source"])
        newer = dict(row, version=3, storage_uri="s3://validation/new")
        refs, = view.reference_sets(self.s, 6, self.files, archive=[newer, row])
        self.assertIn("未核实", refs["source"])

    def test_embedded_once_redacted_and_offline_safe(self):
        stages = [view.new_stage(i) for i in range(1, 7)]
        for i in (5, 6):
            stages[i-1]["ref_sets"] = view.reference_sets(self.s, i, self.files)
        data = {"start": 5, "end": 6, "groups": [{"name": "A", "stages": stages}]}
        for offline, count in ((False, 4), (True, 0)):
            lab.publish(data, SimpleNamespace(out=self.tmp, offline_report=offline))
            public = (self.tmp / "report.json").read_text("utf8")
            html = (self.tmp / "index.html").read_text("utf8")
            self.assertNotIn('"path":', public)
            self.assertNotIn("s3://", public)
            self.assertNotIn(self.tmp.name, html)
            self.assertEqual(html.count('type="application/octet-stream" id='), count)
            self.assertEqual(len(json.loads(public)["groups"][0]["stages"][5]["ref_sets"]), 1)


if __name__ == "__main__":
    unittest.main()

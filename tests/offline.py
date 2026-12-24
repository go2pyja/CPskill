"""Public, synthetic release smoke tests. No production checkout, data or credentials."""

import json
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import sync


class Distribution(unittest.TestCase):
    def test_data_boundary(self):
        for item in ("../a", "/a", "D:\\a", "a/../../.env", ".env", "a/.git/HEAD"):
            with self.assertRaises(ValueError):
                sync.safe(item)
        for value in (
            b"v2-web-" + b"0" * 32,
            b"ghp_" + b"A" * 32,
            b"A" + b"KIA" + b"0" * 16,
            b"s3://private/path",
        ):
            with self.assertRaises(ValueError):
                sync.audit({"file.txt": value})

    def test_frozen_catalog(self):
        files = sync.existing()
        paths = sync.extras() | {"runtime/" + k: v for k, v in files.items()}
        sync.audit(paths)
        self.assertFalse(any(("/studio/" in k or "/console/" in k) for k in files))
        self.assertFalse(any(k.endswith((".env", ".mp4", ".png", ".sqlite3", "state.json")) for k in paths))
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sync.archive(paths, tmp / "a.zip")
            sync.archive(paths, tmp / "b.zip")
            self.assertEqual((tmp / "a.zip").read_bytes(), (tmp / "b.zip").read_bytes())
            with zipfile.ZipFile(tmp / "a.zip") as z:
                z.extractall(tmp)
            home = tmp / "studio-lab"

            def call(*args, expect=0):
                r = subprocess.run(
                    [sys.executable, "-I", "-B", "-X", "utf8", *args],
                    cwd=tmp,
                    capture_output=True,
                    encoding="utf8",
                )
                self.assertEqual(r.returncode, expect, r.stderr[-800:])

            call(home / "scripts/doctor.py")
            empty = tmp / "empty"
            empty.touch()
            tmp.joinpath("groups.json").write_text('[{"name":"A"},{"name":"B"}]', encoding="utf8")
            cmd = [
                home / "scripts/lab.py",
                "plan",
                "--brief",
                home / "examples/brief.txt",
                "--env-file",
                empty,
                "--start",
                "1",
                "--end",
                "1",
                "--out",
                tmp / "trial",
                "--groups",
                tmp / "groups.json",
            ]
            call(*cmd, "--images", "1", expect=2)
            call(*cmd)
            data = json.loads((tmp / "trial/report.json").read_text("utf8"))
            self.assertEqual([g["name"] for g in data["groups"]], ["A", "B"])
            for g in data["groups"]:
                self.assertEqual(g["stages"][0]["status"], "planned")
                self.assertEqual(g["stages"][0]["calls"][0]["input"], None)
            call(*cmd, expect=2)
            (home / "runtime/src/chain_parallelism/config.py").write_bytes(b"# changed")
            call(home / "scripts/doctor.py", "--files-only", expect=1)


if __name__ == "__main__":
    unittest.main()

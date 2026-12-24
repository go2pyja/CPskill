"""Rebuild the standalone skill from Git. Default is check-only, never a cloud deployment."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.dont_write_bytecode = True
from extract import build, git, safe, sha

SKILL = ROOT / "studio-lab"
RUNTIME = SKILL / "runtime"
PUBLIC_FILES = (
    "SKILL.md",
    "agents/openai.yaml",
    "assets/report.html",
    "assets/report.js",
    "references/import.md",
    "references/media.md",
    "references/run.md",
    "scripts/burn_receipt.py",
    "scripts/catalog.py",
    "scripts/engine.py",
    "scripts/lab.py",
    "scripts/media.py",
    "scripts/report.py",
    "scripts/snapshot.py",
    "scripts/view.py",
    "scripts/doctor.py",
    "scripts/setup.py",
    "constraints-py312.txt",
    "examples/brief.txt",
    "env.example",
)
# Detectors report paths only. Also review the Git diff before external publication.
FORBIDDEN = (
    rb"(?:AKIA|ASIA|A3T[A-Z0-9])[A-Z0-9]{16}\b",
    rb"(?i)-----BEGIN (?:RSA |EC |OPENSSH |ENCRYPTED )?PRIVATE KEY-----",
    rb"(?i)\b(?:gh[pousr]_|github_pat_|sk-(?:proj-)?)[\w-]{20,}",
    rb"(?i)(?:http|https|postgres|postgresql(?:\+\w+)?|mysql)://[^/\s:'\"<>]+:[^/\s'\"<>]+@",
    rb"(?i)(?:x-amz-(?:credential|signature|security-token)=|[?&]signature=[a-z0-9%]{20,})",
    rb"(?i)\b(?:v2-web-|task-v2-|run_task-v2-|reference_)[a-f0-9]{10,}",
    rb"(?i)\b(?:api[_-]?key|client[_-]?secret|token|password|authorization|credential|secret[_-]?key)[\"']?\s*[:=]\s*[\"'][A-Za-z\d_\-+./=]{18,}[\"']",
    rb"(?i)(?:arn:aws[\w-]*:[\w-]*:[\w-]*:\d{12}:|(?<!\w)\d{12}(?!\w)|\.cloudfront\.net\b)",
    rb"(?i)s3://(?!validation/)[a-z0-9.-]{4,}/",
)


def audit(data):
    # Do not trust ignores alone. Unknown paths are never part of the archive.
    patterns = [re.compile(p) for p in FORBIDDEN]
    for k, v in data.items():
        safe(k)
        v.decode("utf-8")
        for i, p in enumerate(patterns):
            if p.search(v):
                raise ValueError(f"Review possible private content in {k} (rule {i + 1})")


def extras():
    data = {}
    for name in PUBLIC_FILES:
        p = SKILL / name
        if p.is_symlink() or not p.resolve().is_relative_to(SKILL):
            raise ValueError("Unexpected linked input")
        data[name] = p.read_bytes().replace(b"\r\n", b"\n")
    return data


def existing():
    if not RUNTIME.exists():
        return {}
    lock = json.loads((RUNTIME / "bundle.json").read_text(encoding="utf-8"))
    data = {}
    for k in [*lock["files"], "bundle.json"]:
        p = RUNTIME / safe(k)
        if p.is_symlink() or not p.resolve().is_relative_to(RUNTIME):
            raise ValueError("Unexpected runtime link")
        data[k] = p.read_bytes()
        if k != "bundle.json" and sha(data[k]) != lock["files"][k]:
            raise ValueError("Local runtime changed, refusing to overwrite " + k)
    actual = {
        f.relative_to(RUNTIME).as_posix()
        for f in RUNTIME.rglob("*")
        if f.is_file() and "__pycache__" not in f.parts
    }
    if set(data) != actual:
        raise ValueError("Unmanaged file inside bundle. Move it outside the skill first.")
    return data


def check(paths):
    audit(paths)
    with TemporaryDirectory(prefix="studio-lab-test-") as tmp:
        root = Path(tmp) / "studio-lab"
        for k, v in paths.items():
            f = root / k
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(v)
        subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", str(root / "scripts/doctor.py")], cwd=tmp, check=True
        )


def archive(paths, target):
    target = target.resolve()
    if target.is_relative_to(SKILL) or target.suffix != ".zip":
        raise ValueError("Use a .zip path outside studio-lab")
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=target.parent, delete=False) as f:
        temp = Path(f.name)
        with zipfile.ZipFile(f, "w") as z:
            for key, v in sorted(paths.items()):
                meta = zipfile.ZipInfo("studio-lab/" + key, (2020, 1, 1, 0, 0, 0))
                meta.compress_type = zipfile.ZIP_DEFLATED
                meta.create_system = 3
                meta.external_attr = 0o100644 << 16
                z.writestr(meta, v, compresslevel=9)
    with zipfile.ZipFile(temp) as z:
        if z.testzip() or any(z.read("studio-lab/" + k) != v for k, v in paths.items()):
            raise ValueError("Archive differs from verified files")
    os.replace(temp, target)
    print("ZIP", target, sha(target.read_bytes()))


def update(old, data):
    # No directory replacement or recursive deletion. Only hashed files owned by the previous lock.
    if existing() != old:
        raise ValueError("Generated files changed during check")
    for k in old.keys() - data.keys():
        target = RUNTIME / safe(k)
        if not target.resolve().is_relative_to(RUNTIME):
            raise ValueError("Unsafe path")
        target.unlink()
    for k, raw in sorted(data.items(), key=lambda x: x[0] == "bundle.json"):
        if old.get(k) == raw:
            continue
        path = RUNTIME / safe(k)
        if not path.resolve().is_relative_to(RUNTIME):
            raise ValueError("Unsafe path")
        path.parent.mkdir(exist_ok=True, parents=True)
        with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
            temp.write(raw)
        os.replace(temp.name, path)
    if existing() != data:
        raise ValueError("Local sync could not be verified")


def publish_checks():
    if git(ROOT, "status", "--porcelain").strip():
        raise ValueError("Start --publish with a clean CPskill checkout")
    if git(ROOT, "branch", "--show-current").strip() != b"main":
        raise ValueError("Expected CPskill main")
    allowed = {"https://github.com/go2pyja/CPskill", "git@github.com:go2pyja/CPskill"}
    urls = git(ROOT, "remote", "get-url", "--all", "--push", "origin").decode().strip().splitlines()
    if len(urls) != 1 or urls[0].removesuffix(".git") not in allowed:
        raise ValueError("Unexpected push target")
    remote = git(ROOT, "ls-remote", "--exit-code", urls[0], "refs/heads/main").split()[0]
    if git(ROOT, "rev-parse", "HEAD").strip() != remote:
        raise ValueError("Local and remote main must match")


def main():
    p = argparse.ArgumentParser(description="同步生产 Git 提交、验证并构建 Studio Lab")
    p.add_argument("--source", type=Path, help="本地可信生产 Git 仓库，只读")
    p.add_argument("--ref", default="HEAD", help="生产 Git 提交、分支或标签")
    p.add_argument("--apply", action="store_true", help="更新 CPskill 的生成目录")
    p.add_argument(
        "--publish", action="store_true", help="与 --apply 同用，自动提交生成目录并推送 CPskill/main"
    )
    p.add_argument("--zip", type=Path, help="生成团队安装包")
    a = p.parse_args()
    if a.publish and not a.apply:
        p.error("--publish requires --apply")
    if (a.apply or a.ref != "HEAD") and not a.source:
        p.error("sync requires --source")
    if a.publish:
        publish_checks()
    old = existing()
    if a.source:
        source = a.source.resolve()
        if ROOT.is_relative_to(source) or (a.zip and a.zip.resolve().is_relative_to(source)):
            p.error("Do not write artifacts into the production checkout")
        data, info = build(source, a.ref, SKILL)
    else:
        data = old
        info = json.loads(old["bundle.json"])
    changed = [k for k in sorted(set(data) | set(old)) if old.get(k) != data.get(k)]
    print("Production", info["commit"], "| changed", len(changed), flush=True)
    for name in changed[:60]:
        print(" + " if name not in old else " - " if name not in data else " M ", name)
    paths = extras() | {"runtime/" + k: v for k, v in data.items()}
    check(paths)
    if changed and not a.apply:
        print("Checks passed for the candidate. Run again with --apply to synchronize the checkout.")
        return 2
    if changed:
        update(old, data)
    if a.zip:
        archive(paths, a.zip)
    if a.publish and changed:
        git(ROOT, "add", "--all", "--", "studio-lab/runtime")
        pending = set(git(ROOT, "diff", "--cached", "--name-only", "-z").decode().rstrip("\0").split("\0"))
        if not pending <= {"studio-lab/runtime/" + k for k in changed}:
            raise ValueError("Unexpected staged files")
        git(
            ROOT, "commit", "-m", "Sync Studio Lab runtime " + info["commit"][:12], "--", "studio-lab/runtime"
        )
        git(ROOT, "push", "origin", "HEAD:refs/heads/main")
        if (
            git(ROOT, "ls-remote", "origin", "refs/heads/main").split()[0]
            != git(ROOT, "rev-parse", "HEAD").strip()
        ):
            raise ValueError("Cannot verify remote commit")
    return 0


if __name__ == "__main__":
    sys.exit(main())

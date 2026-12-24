"""Build a read-only production dependency closure from a Git object, never a working tree."""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import io
import json
import re
import subprocess
import tarfile
from pathlib import Path, PurePosixPath

from deps import requirements

PACKAGE = "chain_parallelism"
PREFIX = "src/" + PACKAGE + "/"
AREAS = ("creative", "orchestration", "skill_runtime", "web_search", "subtitles", "srt_worker")
RUNTIME_FILES = (
    "prompting.py",
    "production.py",
    "graph.py",
    "video_worker/contracts.py",
    "media_worker/schema.py",
    "api_services/asr.py",
    "media_failure.py",
    "video_worker/recovery.py",
    "llm_gateway/factory.py",
    "llm_gateway/params.py",
    "workflow.py",
    "config.py",
    "request.py",
    "infrastructure/db.py",
    "infrastructure/s3.py",
    "api_services/video_callbacks.py",
    "tasks/uploads.py",
    "reference_images.py",
)
EXCLUDE = ("studio/", "console/", "skills/")
RESOURCE_EXTENSIONS = {".txt", ".md", ".json", ".yaml", ".yml", ".py", ".js"}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def safe(name):
    path = PurePosixPath(name)
    if (
        not name
        or path.is_absolute()
        or ".." in path.parts
        or ":" in name
        or "\\" in name
        or str(path) != name
        or any(p.startswith(".") for p in path.parts)
    ):
        raise ValueError("Unexpected source path")
    return name


def git(repo, *cmd):
    return subprocess.check_output(["git", "-C", str(repo), *cmd])


def source(repo, ref):
    rev = git(repo, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()
    if not re.fullmatch(r"[0-9a-f]{40,64}", rev):
        raise ValueError("No pinned Git commit")
    files = {}
    data = git(repo, "archive", "--format=tar", rev, "--", "pyproject.toml", PREFIX.rstrip("/"))
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tar:
        for row in tar:
            if row.isdir():
                continue
            if not row.isfile():
                raise ValueError("Non-regular file in release input")
            name = row.name
            if name != "pyproject.toml" and not name.startswith(PREFIX):
                raise ValueError("Unrecognized input")
            files[name.removeprefix(PREFIX)] = tar.extractfile(row).read()
    return rev, files


def pick(files, filename, names):
    text = files[filename].decode("utf-8-sig")
    parts = {
        node.name: ast.get_source_segment(text, node)
        for node in ast.parse(text).body
        if isinstance(node, (ast.ClassDef, ast.FunctionDef)) and node.name in names
    }
    if set(parts) != set(names):
        raise ValueError("Production entry point changed: " + filename)
    return "\n\n".join(parts[n] for n in names)


def entry(files):
    # Verbatim request schema and functions. Avoid importing the web server and its routes.
    template = pick(files, "console/chapter_chat.py", ("producer_template",))
    payload = ""
    if "production_payload(" in template:
        payload = files["console/production_payload.py"].decode("utf-8-sig").strip()
    chunks = [
        '"""Generated from studio.projects, console.production_payload and console.chapter_chat."""',
        "import json\nfrom typing import Literal\nfrom pydantic import BaseModel, ConfigDict, Field, model_validator\nfrom chain_parallelism.request import ProducerRequest, parse_invocation",
        payload,
        pick(files, "studio/projects.py", ("ProjectInput", "production_input")),
        template,
    ]
    return ("\n\n".join(chunks) + "\n").encode()


def imports(filename, raw):
    parent = PACKAGE + "." + filename.rsplit("/", 1)[0].replace("/", ".") if "/" in filename else PACKAGE
    for node in ast.walk(ast.parse(raw, filename=filename)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name
        if isinstance(node, ast.ImportFrom):
            base = importlib.util.resolve_name("." * node.level + (node.module or ""), parent)
            yield base
            for alias in node.names:
                yield base + "." + alias.name


def closure(files, scripts):
    pending = set(RUNTIME_FILES) | {"__init__.py", "lab_entry.py"}
    pending.update(
        k for k in files if k.count("/") == 1 and k.split("/")[0] in AREAS and k.endswith((".py", ".md"))
    )

    def include(mod):
        if not mod.startswith(PACKAGE + "."):
            return
        parts = mod.split(".")[1:]
        for i in range(1, len(parts) + 1):
            path = "/".join(parts[:i])
            for name in (path + ".py", path + "/__init__.py"):
                if name in files:
                    if name.startswith(EXCLUDE):
                        raise ValueError("New server dependency needs review: " + name)
                    pending.add(name)

    for path in sorted(scripts.glob("*.py")):
        for mod in imports(path.name, path.read_bytes()):
            include(mod)
    seen = set()
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        if name.endswith(".py"):
            for mod in imports(name, files[name]):
                include(mod)
    return seen


def neutral_config(data):
    text = data.decode("utf-8")
    for field in ("s3_bucket", "video_host"):
        value = "studio-lab-disabled.invalid" if field == "s3_bucket" else ""
        text, n = re.subn(rf'(?m)^    {field}: str = "[^"\n]*"', f'    {field}: str = "{value}"', text)
        if n != 1:
            raise ValueError(f"Review default for {field}")
    return text.encode()


def contract(files):
    # Reproduce the pinned version's contract input set. The doctor also calculates
    # the digest with the actual production implementation before a package can ship.
    tree = ast.parse(files["workflow.py"])
    fn = next(n for n in tree.body if getattr(n, "name", None) == "contract_digest")
    assigned = {
        n.targets[0].id: n.value
        for n in fn.body
        if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name)
    }
    base = ast.literal_eval(assigned["files"].generators[0].iter)
    skip = {ast.literal_eval(n.right) for n in assigned["chat_only"].elts}
    areas = ast.literal_eval(
        next(n for n in fn.body if isinstance(n, ast.For) and getattr(n.target, "id", "") == "package").iter
    )
    if areas != AREAS:
        raise ValueError("Production contract directories changed")
    names = set(base) | {
        k
        for k in files
        if k.count("/") == 1 and k.split("/")[0] in areas and k.endswith((".py", ".md")) and k not in skip
    }
    h = hashlib.sha256()
    for n in sorted(names, key=Path):
        h.update(n.encode())
        h.update(files[n].replace(b"\r\n", b"\n"))
    return h.hexdigest()


def build(repo, ref, skill):
    rev, files = source(repo, ref)
    expected = contract(files)
    tracked = len(files) - 1
    files["lab_entry.py"] = entry(files)
    core = closure(files, skill / "scripts")
    files["config.py"] = neutral_config(files["config.py"])
    # Production has a historical cap exception naming an individual task. Isolated
    # lab IDs can never match it. Keep the generic rule without publishing the IDs.
    client = "video_concat/client.py"
    files[client] = re.sub(
        rb'(?ms)^    if task_id == "task-v2-[a-f0-9]+":\r?\n.*?(?=^    return LEGACY_EPISODE_MAX_DURATION_MS)',
        b"",
        files[client],
    )
    cb = "api_services/video_callback_core.py"
    files[cb] = re.sub(
        rb'(?m)^LEGACY_VIDEO_HOST = "[^\n"]+"', b'LEGACY_VIDEO_HOST = "legacy.invalid"', files[cb]
    )
    catalog = json.loads(files["skills/manifest.json"])
    docs = {"skills/manifest.json", "skills/LICENSE.md"}
    for doc in catalog["documents"]:
        name = "skills/" + safe(doc["file"])
        if PurePosixPath(name).suffix.lower() not in RESOURCE_EXTENSIONS:
            raise ValueError(name)
        raw = files[name].decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
        if sha(raw.encode()) != doc["version"] or len(raw) != doc["chars"]:
            raise ValueError("Skill changed without matching manifest: " + name)
        docs.add(name)
    data = {PREFIX + safe(k): files[k].replace(b"\r\n", b"\n") for k in sorted(core | docs)}
    data["requirements.txt"] = requirements(files["pyproject.toml"]).encode()
    lock = {
        "schema": 1,
        "commit": rev,
        "contract": expected,
        "source_files": tracked,
        "runtime_files": len(core),
        "skill_documents": len(catalog["documents"]),
        "library_version": catalog["version"],
        "files": {k: sha(v) for k, v in data.items()},
    }
    data["bundle.json"] = (json.dumps(lock, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()
    return data, lock

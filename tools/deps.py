"""Read runtime dependency bounds from a pinned production pyproject.

No environment inspection or network access is required for requirements().
The optional constraints() function inventories the maintainer's active Python
environment, including conditional dependencies for its platform and extras.
"""

from __future__ import annotations

import importlib.metadata as md
import re
import tomllib

# Import closure of the six episode stages and the read-only snapshot tool.
# Only the project request schema is extracted. No HTTP server is required.
# Only the PostgreSQL driver is needed for snapshot imports.
_BASE = (
    "boto3",
    "botocore",
    "httpx",
    "jsonschema",
    "langchain-core",
    "langgraph",
    "langsmith",
    "pillow",
    "pydantic",
    "pydantic-settings",
    "python-dotenv",
)
_GROUPS = {"database": ("sqlalchemy", "psycopg", "certifi")}


def _key(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def requirements(pyproject: bytes | str) -> str:
    """Build requirements.txt from the contents of git show COMMIT:pyproject.toml."""
    if isinstance(pyproject, bytes):
        pyproject = pyproject.decode("utf-8-sig")
    project = tomllib.loads(pyproject)["project"]
    if project["name"] != "chain-parallelism":
        raise ValueError("Expected the chain-parallelism pyproject")
    lines = [f"# Python {project['requires-python']}"]
    for group, names in {"base": _BASE, **_GROUPS}.items():
        items = project["dependencies"] if group == "base" else project["optional-dependencies"][group]
        candidates: dict[str, list[str]] = {}
        for item in items:
            match = re.match(r"^([a-zA-Z0-9_.-]+)", item.strip())
            if match:
                candidates.setdefault(_key(match[1]), []).append(item.strip())
        for name in names:
            matches = candidates.get(name, [])
            if len(matches) != 1:
                raise ValueError(f"Review dependency {name!r} in {group!r} after updating production")
            spec = matches[0]
            if not re.fullmatch(r"[a-zA-Z0-9_.\[\], +!<>=~-]+", spec):
                raise ValueError(f"Review new dependency syntax before distributing {name}")
            lines.append(spec)
    return "\n".join(lines) + "\n"


def constraints(specs: str) -> str:
    """Optional pip -c version snapshot for the same Python version and platform.

    Use a provisioned build interpreter with packaging installed. Plain names
    and versions only; never copy local package URLs, editable paths or tokens.
    """
    from packaging.requirements import Requirement

    queue = [Requirement(s) for s in specs.splitlines() if s and not s.startswith("#")]
    versions: dict[str, str] = {}
    seen = set()
    while queue:
        req = queue.pop()
        key = _key(req.name)
        dist = md.distribution(key)
        if req.url or not req.specifier.contains(dist.version, prereleases=True):
            raise ValueError(f"Installed {key}=={dist.version} does not satisfy {req.name}{req.specifier}")
        versions[key] = dist.version
        for extra in {"", *req.extras}:
            if (key, extra) in seen:
                continue
            seen.add((key, extra))
            for raw in dist.requires or []:
                child = Requirement(raw)
                if child.marker is None or child.marker.evaluate({"extra": extra}):
                    queue.append(child)
    return "".join(f"{key}=={version}\n" for key, version in sorted(versions.items()))

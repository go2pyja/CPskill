"""Pinned IFC skill resources and the Manager guide; no model-controlled paths."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
SKILLS_ROOT = PACKAGE_ROOT / "skills"
SKILLS_MANIFEST = SKILLS_ROOT / "manifest.json"
PUBLIC_FIELDS = (
    "id", "kind", "description", "version", "chars", "available", "skill", "document_id",
)


def library_digest() -> str:
    """统一清单换行后计算摘要，覆盖文件版本、目录描述和导入来源信息。"""
    return hashlib.sha256(SKILLS_MANIFEST.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


LEGACY_LAYOUT_SKILLS = {"scene-layout-design", "segment-prompt-authoring", "location-segment-prompts"}
LAYOUT_EPISODE_SKILLS = {"shaowenwei-location-layout", "take-segment-prompts", "review-opening-frames",
                         "scene-environment-prompt"}


def skill_references(*, episode: bool = True, layout_episode: bool = False) -> dict[str, dict]:
    """校验共享技能清单，返回以稳定资源 ID 为键的入口、配套文件及分段元数据。

    这里只装配授权目录，不预加载正文；重复 ID、未登记技能或缺失入口会报错。
    """
    manifest = json.loads(SKILLS_MANIFEST.read_text(encoding="utf-8"))
    if manifest.get("version") != 1:
        raise ValueError("unsupported skill library manifest")
    resources = {}
    names = {s["name"] for s in manifest["skills"]}
    selected = {s["name"] for s in manifest["skills"] if episode or s.get("source", {}).get("kind") != "local"}
    # 旧任务的资源快照仍可按原路径和哈希打开，新的目录不再推荐旧版指令。
    selected -= LEGACY_LAYOUT_SKILLS
    if not layout_episode:
        selected -= LAYOUT_EPISODE_SKILLS
    for row in manifest["documents"]:
        skill, file = row["skill"], row["file"]
        if skill not in names:
            raise ValueError("unregistered skill resource")
        if skill not in selected:
            continue
        ref = "skill." + skill
        if not row["entrypoint"]:
            ref += ".resource." + hashlib.sha256(file.encode()).hexdigest()[:12]
        if ref in resources:
            raise ValueError("duplicate skill resource ID: " + ref)
        resource = {
            "id": ref,
            "kind": "skill",
            "skill": skill,
            "description": row["description"],
            "version": row["version"],
            "chars": row["chars"],
            "available": True,
            "document_id": ref,
            "source_file": file,
            "listed": row["entrypoint"],
        }
        resources[ref] = resource
        for index, (start, end) in enumerate(row.get("parts", []), 1):
            part_id = f"{ref}.part.{index:03d}"
            resources[part_id] = {
                **resource,
                "id": part_id,
                "listed": False,
                "chars": end - start,
                "description": f"{row['description']} (part {index}/{len(row['parts'])})",
                "span": [start, end],
            }
        for section in row.get("sections", []):
            section_id = f"{ref}.section.{section['id']}"
            start, end = section["span"]
            if section_id in resources or not 0 <= start < end <= row["chars"]:
                raise ValueError("invalid skill section: " + section_id)
            resources[section_id] = {
                **resource, "id": section_id, "listed": False, "chars": end - start,
                "description": f"{file} · {section['title']}", "span": [start, end],
                "section": section["id"], "section_hash": section["sha256"],
            }
    if sum(row.get("listed", False) for row in resources.values()) != len(selected):
        raise ValueError("skill catalog is missing an entrypoint")
    return resources


def reference_content(reference: dict) -> str:
    """读取已授权资源或快照内的 Guide，返回完整正文或指定分段。

    文件资源须位于所属技能目录，并通过全文摘要及返回长度校验；
    路径越界或导入后内容变化均报错，不静默使用新版本。
    """
    if "content" in reference:
        return reference["content"]
    root = SKILLS_ROOT.resolve()
    skill_root = (root / reference["skill"]).resolve()
    path = (root / reference["source_file"]).resolve()
    if (
        skill_root == root
        or not skill_root.is_relative_to(root)
        or not path.is_relative_to(skill_root)
    ):
        raise ValueError("skill resource escapes its directory")
    content = path.read_bytes().decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    if hashlib.sha256(content.encode()).hexdigest() != reference["version"]:
        raise ValueError("skill resource changed since import; update its manifest and create a new task")
    if "span" in reference:
        start, end = reference["span"]
        content = content[start:end]
        if "section_hash" in reference and hashlib.sha256(content.encode()).hexdigest() != reference["section_hash"]:
            raise ValueError("skill section does not match its source")
    if len(content) != reference["chars"]:
        raise ValueError("skill resource length does not match its manifest")
    return content


def snapshot_references(step: str = "creative.manager", *, episode: bool = False,
                        layout_episode: bool = False) -> dict[str, dict[str, Any]]:
    """为 creative.manager 创建资源快照，包含共享技能元数据和当前 Guide 正文。

    返回值可写入检查点；技能正文由后续工具按需读取并保留在会话中。
    """
    if step != "creative.manager":
        raise ValueError(f"unsupported skill consumer: {step}")
    guide = "episode_v2_guide.md" if layout_episode else "episode_guide.md" if episode else "guide.md"
    content = (PACKAGE_ROOT / "creative" / guide).read_text(encoding="utf-8")
    return {**skill_references(episode=episode, layout_episode=layout_episode), "creative.manager.guide": {
        "id": "creative.manager.guide", "kind": "guide", "description": "章级创作与制作指南",
        "version": hashlib.sha256(content.encode()).hexdigest(), "chars": len(content),
        "available": True, "content": content, "document_id": "creative.manager.guide",
        "listed": True,
    }}


def public_reference(resource: dict) -> dict:
    """提取允许交给模型的资源元数据，隐藏内部文件路径、正文及实现字段。"""
    return {key: resource[key] for key in PUBLIC_FIELDS if key in resource}


def reference_catalog(references: dict[str, dict]) -> list[dict]:
    """返回 Guide 与全部技能入口的公开目录；嵌套资料由搜索工具继续发现。"""
    return [public_reference(row) for row in references.values() if row.get("listed", True)]

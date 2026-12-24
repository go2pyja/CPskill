"""Request-scoped IFC system prompts and their public catalog."""

import hashlib
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).parent
PROMPT_FILES = {"creative.manager": "creative/system.md"}
PROMPT_LABELS = {"creative.manager": "章级 Manager · 故事与分镜"}
MAX_SYSTEM_CHARS = 100_000


def _source(step, episode):
    if episode == "episode_v2":
        return "creative/episode_v2_system.md"
    return "creative/episode_system.md" if episode else PROMPT_FILES[step]


@lru_cache(maxsize=3)
def default_prompt(step: str, *, episode: bool | str = False) -> str:
    if step not in PROMPT_FILES:
        raise ValueError(f"未知 LLM 步骤：{step}")
    path = _source(step, episode)
    return (ROOT / path).read_text(encoding="utf-8")


def checked_prompt(text: str) -> str:
    if not isinstance(text, str) or not text.strip():
        raise ValueError("system prompt 不能为空")
    if len(text) > MAX_SYSTEM_CHARS:
        raise ValueError(f"system prompt 不得超过 {MAX_SYSTEM_CHARS} 字符")
    return text


def freeze_prompts(overrides: dict[str, str], *, episode: bool | str = False) -> dict[str, str]:
    unknown = set(overrides) - PROMPT_FILES.keys()
    if unknown:
        raise ValueError(f"未知 system_prompts 步骤：{', '.join(sorted(unknown))}")
    return {step: checked_prompt(overrides[step]) if step in overrides else default_prompt(step, episode=episode)
            for step in PROMPT_FILES}


def prompt_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def prompt_catalog(*, episode: bool | str = False) -> list[dict]:
    from chain_parallelism.creative.manager import MANAGER_READ_CHARS, MAX_RETRIEVAL_CALLS, MAX_RETRIEVED_CHARS
    from chain_parallelism.production import DEFAULT_MANAGER_MAX_TURNS
    from chain_parallelism.skill_runtime.registry import reference_catalog, snapshot_references

    return [{
        "step": step, "label": "单集 Manager · 剧本与导演分镜" if episode else PROMPT_LABELS[step],
        "source": f"src/chain_parallelism/{_source(step, episode)}",
        "system": default_prompt(step, episode=episode), "digest": prompt_digest(default_prompt(step, episode=episode)),
        "skill_scope": "shared", "retrieval_capable": True,
        "references": reference_catalog(snapshot_references(step, episode=bool(episode), layout_episode=episode == "episode_v2")),
        "reference_policy": (
            f"System + Guide + 全部共享 Skill。Manager 默认最多 {DEFAULT_MANAGER_MAX_TURNS} 轮（1–{DEFAULT_MANAGER_MAX_TURNS}）；"
            f"资料检索独立限制 {MAX_RETRIEVAL_CALLS} 次、单次 {MANAGER_READ_CHARS:,}、累计 {MAX_RETRIEVED_CHARS:,} 字符，已读内容复用。"
            + ("编剧、分镜、图片与视频正文分别有必读资料。" if episode else "创作写入不占检索额度，无阶段技能分配。")
        ),
    } for step, path in PROMPT_FILES.items()]

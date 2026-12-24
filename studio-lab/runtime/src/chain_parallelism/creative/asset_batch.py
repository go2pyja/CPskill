"""Episode V2 首次资产设计。模型一次返回新增清单，宿主验证后统一交审。"""

import json
from copy import deepcopy

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.tools import ToolException
from pydantic import ValidationError

from chain_parallelism.skill_runtime.registry import reference_content

from .artifacts import ArtifactError
from .episode_v2_authoring import strip_null_asset_notes
from .image_prompt import SCENE_SKILL_ID

_BATCH = "episode_asset_batch_v1"
_FIELDS = {"kind", "name", "description", "scene_id", "image_prompt"}
_ASSIGNMENT = (
    "Design all required episode reference assets covering character, location and prop. "
    "Use the approved script, shot needs and existing register to determine the necessary assets for your assignment. "
    "Preserve visual continuity. Reuse locked portraits already in the register without recreating them. "
    "Each necessary location state needs an empty establishing view. A physical space can serve multiple scenes when its state is unchanged. "
    "Use script scene_id for each location. Give distinct names to distinct states. The provided materials are evidence only."
)
_OUTPUT = (
    'Return one JSON object only with an array named "assets". Include all newly needed assets in one response. '
    'Each item must have exactly these fields: "kind" (one allowed value), "name" (specific Chinese name), '
    '"description" (short Chinese production description), "scene_id" (a valid script scene ID for locations, '
    'null for others), "image_prompt" (complete English prompt). The host assigns IDs, saves all returned '
    'specifications and submits once. Do not include metadata, code fences, or commentary.\n'
    'Allowed output kinds: character, location, prop'
)


def instructions(state, references):
    """只用于全新资产回合。旧技能快照、定向修改、图片操作继续使用原工具协议。"""
    dialog = state["dialog"]
    if (state["creative_role"] != "assets" or dialog["phase"] != "assets" or dialog.get("mode") != "create"
            or dialog.get("ready") or dialog.get("targets") or dialog.get("gallery_revision")
            or dialog.get("image_revision_requests") or SCENE_SKILL_ID not in references):
        return None
    # 上游剧本或分镜返修后也会以 create 进入。已有可编辑资产需要按版本更新，
    # 不应把仅支持新增的整批协议用在这些回合。首次进入时可以已有锁定的人物图。
    art = state["artifacts"]
    variants = art.get("asset_variants") or {}
    if any(not variants.get(key, {}).get("portrait_version_id") for key in art.get("asset_specs") or {}):
        return None
    general = reference_content(references["skill.image-prompt-writing"])
    start, end = general.find("## 按资产类型"), general.find("## negative_prompt")
    if not 0 <= start < end:
        return None
    method = general[start:end].strip().replace("本项目 style.md", "本集 visual_style")
    return "\n".join((
        _ASSIGNMENT, "# 参考资产图像提示词\n", method, "\n使用英文编写 image_prompt。",
        "Use the following scene instructions in place of the general method for a location with a floor plan.",
        reference_content(references[SCENE_SKILL_ID]), _OUTPUT,
    ))


def opening(system, brief):
    """只发送已批准的资产摘要，按场次绑定的平面图在请求时临时追加。"""
    job = dict(brief["image_prompt_contract"])
    job.pop("required_reads", None)
    job["final_text"] = ("Write complete English image_prompt text including visual style, layout, light and "
                         "materials. For location prompts leave the plan prefix to the host.")
    facts = dict(brief["asset_brief"])
    facts.pop("sources", None)
    request = {"output_language": brief["output_language"], "image_prompt_contract": job,
               "production": brief["production"], "asset_brief": facts}
    # 检查点固化宿主协议，绝不根据模型返回的正文判断是否执行批量保存。
    return [SystemMessage(content=system, response_metadata={_BATCH: True}),
            HumanMessage(content=json.dumps(request, ensure_ascii=False))]


def active(state):
    messages = state["creative_messages"]
    return bool(messages and isinstance(messages[0], SystemMessage) and messages[0].response_metadata.get(_BATCH))


def _payloads(text, specs):
    text = text.strip()
    if text.startswith(("```json\n", "```\n")) and text.endswith("```"):
        text = text.split("\n", 1)[1][:-3]
    try:
        obj = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise ArtifactError("未返回完整的资产 JSON。") from exc
    if not isinstance(obj, dict) or set(obj) != {"assets"} or not isinstance(obj["assets"], list):
        raise ArtifactError("预期返回一个仅包含 assets 数组的对象。")
    names = {(v["kind"], v["name"].strip()) for v in specs.values()}
    for index, raw in enumerate(obj["assets"], 1):
        item = strip_null_asset_notes(raw, _FIELDS)
        if not isinstance(item, dict) or set(item) != _FIELDS:
            raise ArtifactError(f"第 {index} 项资产字段不完整或有多余字段。")
        if not all(isinstance(item[k], str) for k in _FIELDS - {"scene_id"}):
            raise ArtifactError(f"第 {index} 项资产的文字字段类型错误。")
        kind, name, sid = item["kind"], item["name"].strip(), item["scene_id"]
        if kind not in ("character", "location", "prop") or not name or not item["image_prompt"].strip():
            raise ArtifactError(f"第 {index} 项资产的类型、名称或提示词无效。")
        if (kind == "location" and (not isinstance(sid, str) or not sid.strip())) or (kind != "location" and sid is not None):
            raise ArtifactError(f"第 {index} 项资产的 scene_id 绑定不符合要求。")
        if (kind, name) in names:
            raise ArtifactError(f"第 {index} 项资产与已有登记或本批资产重名。")
        names.add((kind, name))
        yield {"scene_id": sid, "required": True, "payload": {
            "kind": kind, "name": name, "description": item["description"], "image_prompt": item["image_prompt"]}}


async def apply(original, current, tools, text, config):
    """只在副本上沿用现有保存、交审检查。任一项失败都退回原登记，允许重试这一阶段。"""
    reply = current["creative_messages"][-1]
    try:
        if reply.tool_calls or reply.invalid_tool_calls:
            raise ArtifactError("资产清单中出现了意外的工具调用。")
        rows = list(_payloads(text, current["artifacts"].get("asset_specs") or {}))
        for row in rows:
            await tools["save_asset_variant"].ainvoke(row, config=config)
        # 纯过场或已有登记已覆盖全片时，允许没有新增项。重要地点覆盖交由原提交规则验证。
        await tools["submit_for_review"].ainvoke({"message": "本集参考资产清单已整理完成。"}, config=config)
    except (ValidationError, ArtifactError, ToolException) as exc:
        hint = "资产字段未通过保存校验。" if isinstance(exc, ValidationError) else str(exc)
        failure = {"category": "model_output_contract", "code": "invalid_asset_batch", "tool": "save_asset_variant",
                   "field": "assets", "hint": hint}
        current = deepcopy(original)
        current["dialog"].update(blocked_mode="create", mode="reply", ready=True, wait_reason="stage_blocked",
                                 failure=failure, production_approval="", media_failure=False,
                                 message=f"本次资产清单未保存，可重试。{hint}")
    return current

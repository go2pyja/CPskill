"""章节审阅状态机；一个中断节点复用同一 Manager 和同一章节检查点。"""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime

from langchain_core.runnables import RunnableConfig, RunnableLambda
from langgraph.graph import END
from langgraph.runtime import Runtime
from langgraph.types import interrupt

from chain_parallelism.creative import episode_dialog
from chain_parallelism.creative import episode_v2_workflow as v2
from chain_parallelism.creative.artifacts import (
    ArtifactError,
    content_digest,
    require_storyboard_seal,
)
from chain_parallelism.creative.dialog_media import approval_digest, editable_segments
from chain_parallelism.creative.media_outcome import failed_redraw, review_failure
from chain_parallelism.orchestration.context import TaskContext
from chain_parallelism.orchestration.review_contract import ReviewReply, approved_edits
from chain_parallelism.orchestration.state import TaskState
from chain_parallelism.video_concat.client import MAX_CLIPS

STAGES = ("story", "plan", "images", "videos", "delivery")
STORY_STOPS = {"producer", "outline", "bible", "story"}
PLAN_STOPS = {"segment_plan", "storyboard", "image_prompts"}
STAGE_LABELS = {"story": "剧本", "plan": "制作提示词", "images": "图片", "videos": "分段视频", "delivery": "成片"}
STAGE_LABELS.update(preview="导演分镜预览", video_plan="参考图与视频提示词")
STAGE_LABELS.update(character_image_plan="角色图设计", character_image="角色参考图")
episode_enabled = episode_dialog.enabled


def enabled(state):
    """模式属于冻结请求，模型不能通过工具自行关闭审阅。"""
    return state.get("request", {}).get("production", {}).get("interaction_mode") == "review"


def baseline(artifacts):
    """只保存本轮开始时的内容摘要，便于识别改动层级，不复制整章正文。"""
    return {name: content_digest(artifacts.get(name)) for name in
            ("story_spec", "asset_specs", "shot_plan", "dialog_regenerations")}


def _turn_baseline(state):
    artifacts = state.get("artifacts", {})
    if v2.enabled(state):
        return v2.baseline(artifacts)
    return episode_dialog.baseline(artifacts) if episode_enabled(state) else baseline(artifacts)


def initial(state):
    """同一章节按首轮交付目标开工；常规整集仍从剧本开始。"""
    first = "character_image_plan" if (episode_enabled(state)
        and state["request"]["production"].get("initial_goal") == "character_image") else "story"
    return {"phase": first, "turn": 1, "round": 0, "mode": "create", "ready": False,
            "baseline": _turn_baseline(state), "history": [], "message": "",
            "feedback": "", "allow_source_rewrite": False, "production_approval": "",
            "regeneration_requests": []}


def manager_context(state):
    """每次用户交互仅追加当前任务目标和真实反馈，历史消息不摘要、不删除。"""
    dialog = state["dialog"]
    phase = dialog["phase"]
    return {"mode": "chapter_review", "stage": phase, "turn": dialog["turn"],
            "operation": dialog["mode"], "user_feedback": dialog.get("feedback", ""),
            "feedback_record_id": dialog.get("user_record_id", ""),
            "allow_source_rewrite": dialog.get("allow_source_rewrite", False),
            "production_failed": dialog.get("media_failure", False),
            "goal": (v2.manager_goal(state) if v2.enabled(state) else
                     episode_dialog.manager_goal(state) if episode_enabled(state) else
                     "只完成完整剧本，保存后调用 submit_for_review 等待用户。" if phase == "story" else
                     "按意见修改本章文字产物；不需要修改时直接解释。修改资产或分镜后重新封版，最后调用 submit_for_review。"
                     if dialog["mode"] == "revise" else
                     "基于已确认剧本完成资产设计与分镜的最终提示词，封版后调用 submit_for_review。"),
            "rules": "意见不是媒体生成授权。修改完交回审阅；只有用户确认才生成。引用原文改写需宿主明确授权，原始资料不改。"}


def submit_for_review(state, message, *, max_clips=MAX_CLIPS):
    """Manager 显式结束本次文字工作，防止已有旧产物让路由提前停止修订。"""
    if not enabled(state):
        raise ArtifactError("review_not_enabled")
    dialog = deepcopy(state["dialog"])
    if dialog.get("ready") or dialog.get("mode") not in {"create", "revise"}:
        raise ArtifactError("review_already_pending: Wait for the user before changing artifacts.")
    if v2.enabled(state):
        return v2.submit(state, message, max_clips=max_clips)
    artifacts = state.get("artifacts", {})
    if not artifacts.get("story_spec") and dialog["phase"] not in episode_dialog.CHARACTER_STAGES:
        raise ArtifactError("Save the chapter story before submitting it for review.")
    # 改剧本先退回剧本审阅，不能把后续已有媒体当成这版剧本的确认依据。
    if episode_enabled(state):
        dialog["phase"] = episode_dialog.submit_stage(state, max_clips=max_clips)
    else:
        old, new = dialog["baseline"], baseline(artifacts)
        if old["story_spec"] != new["story_spec"]:
            dialog["phase"] = "story"
        elif any(old[name] != new[name] for name in ("asset_specs", "shot_plan", "dialog_regenerations")):
            dialog["phase"] = "plan"
    if dialog["phase"] in {"story", "plan", "preview", "video_plan", "character_image_plan"}:
        # 新的文字方案重新经过审阅，旧制作失败不应变成新方案的重试许可。
        dialog["media_failure"] = False
        dialog.pop("media_error", None)
        dialog.pop("delivery_segments", None)
        dialog.pop("delivery_edits", None)
    if not episode_enabled(state) and dialog["phase"] != "story":
        require_storyboard_seal(artifacts)
    dialog.update(ready=True, mode="review", message=message.strip(), production_approval="",
                  allow_source_rewrite=False)
    state["dialog"] = dialog
    return {"status": "awaiting_review", "stage": dialog["phase"], "message": dialog["message"]}


def queue_regeneration(state, kind, item_id):
    """同提示词重抽也须明确排队并再次确认；这里只改变生成轮次，不提交请求。"""
    dialog = state["dialog"]
    if dialog.get("mode") != "revise":
        raise ArtifactError("Regeneration must follow a user revision request.")
    if v2.enabled(state):
        return v2.queue_regeneration(state, kind, item_id)
    if failed_redraw(dialog, dialog.get("phase"), item_id):
        raise ArtifactError("该素材不能按原方案重抽，请先修改相关内容并重新审阅。")
    artifacts = state["artifacts"]
    collection = "asset_specs" if kind == "image" else ("video_plan" if episode_enabled(state) else "shot_plan")
    item = artifacts.get(collection, {}).get(item_id)
    if not item:
        raise ArtifactError("Unknown media item; read the chapter catalog first.")
    if kind == "image" and item.get("reference_id"):
        raise ArtifactError("Uploaded references cannot be regenerated; revise the design or upload a new reference.")
    key = kind + ":" + item_id
    if key in dialog.get("regeneration_requests", []):
        raise ArtifactError("This item is already queued in the current user turn.")
    group = "images" if kind == "image" else "videos"
    versions = deepcopy(artifacts.get("dialog_regenerations") or {})
    entries = versions.setdefault(group, {})
    entries[item_id] = entries.get(item_id, 0) + 1
    artifacts["dialog_regenerations"] = versions
    dialog.setdefault("regeneration_requests", []).append(key)
    return {"status": "queued_for_review", "kind": kind, "item_id": item_id, "generation": entries[item_id]}


def terminal(state):
    """原请求的最终停止点始终有效，审阅不会越过用户选择的目标。"""
    phase = state["dialog"]["phase"]
    stop = state["request"]["production"].get("stop_after", "producer")
    if episode_enabled(state):
        return (phase == "delivery" or phase == "story" and stop in STORY_STOPS
                or phase == "preview" and stop in PLAN_STOPS or phase == "images" and stop == "media_worker"
                or phase == "videos" and stop == "video_worker")
    return (phase == "delivery" or phase == "story" and stop in STORY_STOPS
            or phase == "plan" and stop in PLAN_STOPS
            or phase == "images" and stop in {"media_worker", "plot"}
            or phase == "videos" and stop == "video_worker")


def review_payload(state, task_id):
    """中断载荷绑定本版产物；确认旧页面不能放行后来修改的内容。"""
    if v2.enabled(state):
        return v2.review_payload(state, task_id)
    dialog = state["dialog"]
    phase = dialog["phase"]
    stages = episode_dialog.STAGES if episode_enabled(state) else STAGES
    if phase not in stages and not (episode_enabled(state) and phase in episode_dialog.CHARACTER_STAGES):
        raise ValueError("invalid chapter review stage")
    # 纯回复可以没有任何产物；如果是在已有审阅中答疑且产物未改，保留原来的操作。
    reply_only = dialog.get("mode") == "reply" and not (
        dialog.get("revising_review") and dialog["baseline"] == _turn_baseline(state))
    if not reply_only and phase == "story" and not state.get("artifacts", {}).get("story_spec"):
        raise ValueError("cannot review an absent story")
    if not reply_only:
        if episode_enabled(state):
            episode_dialog.require_reviewable(state)
        elif phase != "story":
            require_storyboard_seal(state.get("artifacts", {}))
    message = dialog.get("message", "") if dialog.get("mode") in {"review", "reply"} else ""
    if not message:
        message = f"{STAGE_LABELS[phase]}已准备好，请查看产物。可以输入修改意见，或确认继续。"
    round_number = dialog.get("round", 0) + 1
    history = [*deepcopy(dialog.get("history", [])),
               {"role": "assistant", "text": message, "stage": phase, "round": round_number}]
    revision = content_digest({"phase": phase, "round": round_number,
        "approval": {"reply": message, "baseline": _turn_baseline(state)} if reply_only else approval_digest(state),
        "manifest": state.get("artifacts", {}).get("render_manifest"),
        "subtitles": state.get("artifacts", {}).get("subtitles")})
    retry = not reply_only and bool(dialog.get("media_failure"))
    actions = ["approve", "revise", "cancel"]
    extra = {}
    if retry and phase == "videos":
        from chain_parallelism.video_worker.recovery import policy_rejection, video_recovery_notice

        manifest = state["artifacts"].get("render_manifest") or {}
        categories = video_recovery_notice(manifest.get("segments", {}))
        if categories:
            extra["video_recovery"] = categories
            planned = (state["artifacts"].get("video_seal") or {}).get("segment_ids", [])
            results = [(manifest.get("segments", {}).get(sid) or {}).get("result") or {} for sid in planned]
            if results and all(policy_rejection(row) or (row.get("status") == "succeeded" and not row.get("error"))
                               for row in results):
                # 历史待审回执可能已经展示 approve；旧按钮恢复时由视频账本拒绝原样付费重投。
                extra["retry_needs_revision"] = True
    if reply_only:
        actions = ["revise", "cancel"]
        extra["reply_only"] = True
    elif phase in episode_dialog.CHARACTER_STAGES:
        rid = dialog["character_asset_id"]
        spec = state["artifacts"]["asset_specs"][rid]
        extra.update(character_asset_id=rid, character_name=spec["name"], character_image_prompt=spec["image_prompt"])
        if phase == "character_image" and not retry:
            # 图已交付，这里没有自动继续制作的确认按钮；后续写剧本需要新的用户指令。
            actions = ["write_story", "revise", "cancel"]
            image = state["artifacts"]["render_manifest"]["images"][rid]["image"]
            extra["character_image_id"] = image["asset_id"]
    elif phase == "videos" and retry and episode_enabled(state) and state["request"]["production"]["stop_after"] == "video_concat":
        seal = state["artifacts"]["video_seal"]
        entries = (state["artifacts"].get("render_manifest") or {}).get("segments", {})
        available = []
        for sid in seal["segment_ids"]:
            entry = entries.get(sid, {})
            video = entry.get("result") or {}
            if (entry.get("spec_digest") == seal["segment_digests"][sid] and video.get("segment_id") == sid
                    and video.get("status") == "succeeded" and not video.get("error") and video.get("s3_url")):
                available.append(sid)
        if available:
            actions.append("deliver_selected")
            extra.update(deliverable_segments=available, planned_segments=seal["segment_ids"])
            sources = editable_segments(state["artifacts"])
            if sources:
                extra["editable_segments"] = sources
    elif phase == "videos" and episode_enabled(state) and state["request"]["production"]["stop_after"] == "video_concat":
        sources = editable_segments(state["artifacts"])
        if sources and len(sources) == len(state["artifacts"]["video_seal"]["segment_ids"]):
            actions.append("deliver_edited")
            extra["editable_segments"] = sources
    if retry:
        review_failure(dialog, actions, extra)
    return {"kind": "chapter_review", "task_id": task_id, "stage": phase, "revision": revision,
            "message": message, "round": round_number, "history": history,
            "actions": actions, "retry": retry, "terminal": not reply_only and terminal(state) and not retry, **extra}


def review_node(state: TaskState, runtime: Runtime[TaskContext], config: RunnableConfig):
    """中断前只有纯函数；恢复重放不会重新生成媒体或再次调用 Manager。"""
    return RunnableLambda(lambda value: _review(value, runtime), name="chapter_review").invoke(state, config=config)


def _review(state, runtime):
    payload = review_payload(state, runtime.context.task_id)
    reply = ReviewReply.model_validate(interrupt(payload))
    if v2.enabled(state):
        from .manager import _concat_limit
        return v2.apply_reply(state, payload, reply, max_clips=_concat_limit(runtime.context))
    if reply.revision != payload["revision"]:
        raise ValueError("review revision is stale; reload the current chapter review")
    if reply.action not in payload["actions"]:
        raise ValueError("当前审阅不支持此操作，请刷新后继续。")
    dialog = deepcopy(state["dialog"])
    if reply.action != "revise":
        dialog.pop("media_error", None)
    dialog.update(round=payload["round"], history=payload["history"], ready=False,
                  production_approval="", allow_source_rewrite=False, message="")
    label = (reply.text if reply.action in {"revise", "write_story"} else "结束本次创作" if reply.action == "cancel"
             else "重新执行本阶段" if payload["retry"] else "确认完成本章" if payload["terminal"] else "确认并继续")
    if reply.action == "deliver_selected":
        selected = [sid for sid in payload["deliverable_segments"] if sid in reply.segment_ids]
        if len(selected) != len(reply.segment_ids):
            raise ValueError("所选片段不属于本轮已归档版本")
        dialog["delivery_segments"] = selected
        label = "仅使用已选择的片段按原顺序合成：" + "、".join(selected)
    if reply.edits:
        sources = payload.get("editable_segments", [])
        if reply.action == "deliver_selected":
            sources = [row for row in sources if row["segment_id"] in selected]
        dialog["delivery_edits"] = approved_edits(sources, reply.edits)
        label = (label + "，" if reply.action == "deliver_selected" else "") + "按已标记的删除区间合成"
    elif reply.action == "deliver_selected" or payload["stage"] == "videos" and not payload["retry"]:
        dialog.pop("delivery_edits", None)
    dialog["history"].append({"role": "user", "text": label, "stage": payload["stage"], "round": payload["round"]})
    if reply.action == "cancel":
        dialog.update(mode="done", next_node=END)
        return {"dialog": dialog, "last_status": "cancelled", "last_issues": []}
    if reply.action in {"revise", "write_story"}:
        records = deepcopy(state.get("records", {}))
        record_id = f"rec_dialog_{payload['round']}"
        while record_id in records:
            record_id += "_reply"
        records[record_id] = {"raw_text": reply.text, "received_at": datetime.now(UTC).isoformat(),
                              "content_role": "task_instruction", "attachment_refs": [], "supersedes_refs": []}
        dialog.update(mode="create" if payload.get("reply_only") else "revise",
                      revising_review=not payload.get("reply_only"), turn=dialog.get("turn", 0) + 1, feedback=reply.text,
                      user_record_id=record_id, allow_source_rewrite=reply.allow_source_rewrite,
                      baseline=_turn_baseline(state), regeneration_requests=[],
                      next_node="creative_prepare")
        if reply.action == "write_story":
            # 新目标继续使用同一个检查点和角色 ID，图片的确认不会授权视频制作。
            dialog.update(phase="story", mode="create", revising_review=False, media_failure=False)
        return {"dialog": dialog, "records": records, "last_status": "running", "last_issues": []}
    dialog.pop("revising_review", None)
    if reply.action in {"deliver_selected", "deliver_edited"}:
        dialog.update(phase="delivery", mode="produce", media_failure=False, next_node="creative_production")
        dialog["production_approval"] = approval_digest({**state, "dialog": dialog})
        return {"dialog": dialog, "last_status": "running", "last_issues": []}
    if payload["retry"]:
        # 恢复同一制作阶段，原请求和原账本身份不变；这不是重新提交一批新任务。
        dialog.update(mode="produce", media_failure=False, next_node="creative_production")
        dialog["production_approval"] = approval_digest({**state, "dialog": dialog})
        return {"dialog": dialog, "last_status": "running", "last_issues": []}
    if payload["terminal"]:
        dialog.update(mode="done", next_node=END)
        return {"dialog": dialog, "last_status": "completed", "last_issues": []}
    # 只推进一个阶段，图片、视频和成片分别需要一次实际用户确认。
    if payload["stage"] == "character_image_plan":
        dialog["phase"] = "character_image"
    else:
        stages = episode_dialog.STAGES if episode_enabled(state) else STAGES
        dialog["phase"] = stages[stages.index(payload["stage"]) + 1]
    if dialog["phase"] in {"plan", "preview", "video_plan"}:
        dialog.update(mode="create", turn=dialog.get("turn", 0) + 1, feedback="",
                      user_record_id="", baseline=_turn_baseline(state),
                      regeneration_requests=[], next_node="creative_prepare")
    else:
        dialog.update(mode="produce", next_node="creative_production")
        dialog["production_approval"] = approval_digest({**state, "dialog": dialog})
    return {"dialog": dialog, "last_status": "running", "last_issues": []}


def after_review(state):
    """只有审阅节点可以指定下一步；模型不接触确认动作和媒体执行许可。"""
    return state["dialog"]["next_node"]


def after_production(state):
    """自动任务沿用原终点；对话任务完成本阶段后回到唯一审阅节点。"""
    if v2.enabled(state):
        if not state["dialog"].get("media_failure"):
            if state["dialog"].get("next_node") == "episode_frame_audit":
                return "episode_frame_audit"
            if state["dialog"]["phase"] == "delivery":
                return "episode_finish"
            if state.get("last_task") == "plot":
                return END
        return "creative_review"
    if episode_enabled(state) and not state["dialog"].get("media_failure"):
        if state["dialog"]["phase"] == "video_plan" and state["dialog"]["mode"] == "create":
            return "creative_prepare"
        if state.get("last_task") == "plot" and state["request"]["production"]["stop_after"] == "plot":
            return END
    return "creative_review" if enabled(state) else END

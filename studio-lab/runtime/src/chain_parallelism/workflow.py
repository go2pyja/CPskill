"""IFC execution contracts and narrowly scoped checkpoint compatibility."""

import hashlib
import json
from functools import lru_cache
from pathlib import Path

from chain_parallelism.api_services.schemas import LEGACY_BYTE_IMAGE_MODEL

# IFC node names and serialized state are unchanged by the package extraction.
WORKFLOW_VERSION = "ifc-2026-10-26-chapter-manager-v1"
TASK_PREFIX = "task-v2-"
THREAD_PREFIX = "v2-"

# Only this audited baseline can migrate, and only to the reviewed target digest.
PRE_CLEANUP_CONTRACT = "23faae6cb99475fed40d6c5ffc6ea8d80032dcceeb63ac30e6eaa6cc4f66c43d"
# 中文方法注释不改变执行逻辑，保留注释补充前版本的恢复资格。
PRE_COMMENT_CONTRACT = "23a64bd71ddfe0a1b782e22b780449bf7fd071f7f1a7c9fa63fd6f9044ed6897"
IFC_EXTRACTION_CONTRACT = "39d500c0501f4c43f3b1691b9ae775bcb8d7608654a5c7f1d790d5e0837fba07"
# 本次字幕改造前的实际 ifc 合同；仅旧 model 模式可继承原媒体恢复资格。
PRE_SUBTITLE_CONTRACT = "f264e4d4b5b73d58ade58dff0c117d2a2e493aa3d1642666cff3a591d9bfddde"
# 已核对仅新增两行阅读注释，字幕业务与原审阅版本一致，保留原兼容边界。
IFC_SUBTITLE_CONTRACT = "7a8b56542a4caf8179db45d450db81a4a4835151c37a90da2c41e8193e1298b0"
# 修复字幕校对 strict wire schema 前的已部署合同；已有指纹包含字幕模型和指令。
PRE_SRT_STRICT_CONTRACT = "2c9476ad8cb74405a9bd1bf4a40b592712d665c1c39087380b21bb0ea53d66a9"
# 独立字幕节点的审阅目标；更早的字幕任务仍仅允许保留 verbatim 语义。
IFC_SRT_WORKER_CONTRACT = "bbb2cadbc1fb907a6147da27d5c8b2b2d9739be328720da150db8768edbd2894"
# dialog 分支改变了模型读取工具及回执契约；单独审阅，不自动放开旧任务续跑。
DIALOG_ARTIFACT_READER_CONTRACT = "dbb5d0dc3225fe658a254c3cb17e6dd3c4ee1fe403c1d1ef5733e1a9f2a9e86b"
# 分阶段审阅新增中断节点和确认语义，旧自动任务不能隐式迁入这条恢复路径。
DIALOG_REVIEW_CONTRACT = "5d666aecc39045f7eb2eb95bc50e8cbbb6fcdb73eea22fb96621db3acaf7a96c"
# 调高新任务的默认轮数不改变已有审阅节点；冻结请求仍沿用各自保存的预算。
DIALOG_64_TURN_CONTRACT = "cba1a6e3b97620c3aa98a1af23287f5901baf9d0684f29bb365c4cc353711c4d"
DIALOG_INTERACTION_CONTRACT = "e9941dff86258c3f191934052b736b58fb65247754fbc4001d259c980a9f2112"
PRE_EPISODE_CONTRACT = "65ce9e2a801fd4c51854d2aff8a8f3b6e0b4747cb827aedd9f7ac6afa6ed38ea"
EPISODE_V4_CONTRACT = "9c3b66b5a73be15f1e8408910f80745caded5b5463354e8477f61980f2547f89"
EPISODE_V5_CONTRACT = "e885f582f92492f023bfd9cd92c546b0ca3b9169c224bb117dad9c2fafbb5574"
EPISODE_V6_CONTRACT = "704024673a9ff4ec60b0989068e2df8c4530f2cf103477bd3afd83bf2f33aaad"
EPISODE_V7_CONTRACT = "bb2d351eaa487e8e5586b6d4d7b45a7c4a0b8f71e4fde91157235e91bb1c77ca"
EPISODE_V8_CONTRACT = "7f2a9cba020ef8a00497ca5941ebbdfa9d1d65c2abc3b4a1d0174302f3cd8283"
EPISODE_V9_CONTRACT = "f671fb564ce187e5e059495fd436b277af98442c736f16dc5a9b58405a12a17b"
EPISODE_V10_CONTRACT = "611fdc69233aa59e26f9a246128d8aaac71a18fb9b468625988f1ffb7c11a2ad"
EPISODE_V11_CONTRACT = "2d20e26dc91660ad1527b742526d685620513b908be399b5446d412b54370517"
EPISODE_V12_CONTRACT = "f77d6fbd3dd85db0e0a7545f949c020b1380302fa7cae2510fa047ec09909a65"
EPISODE_ROUTING_CONTRACT = "5cc061f86038f5f6d6f1065afe1a324c5f121ab15508c4822267c767237f410b"
EPISODE_TWO_IMAGE_CONTRACT = "86bb760d8ac5653e442594a1a60407ca534a05787a70e0b6486b0c98e633c8d9"
EPISODE_ASSET_REFERENCES_CONTRACT = "a00dd9990b8ec4a72329691fe4b07876fb18175254a6038dbaa69219fc0fbf77"
EPISODE_SCENE_LAYOUT_CONTRACT = "62e7cf494e35a322f4596379de86ac1ef4629fcd328cd2882fc3e75c0939ae96"
EPISODE_SHARED_LAYOUT_CONTRACT = "9f50707e6eae2f984b2a0eba9c758308da0cb9e02d576947a3eaebdae4b6a19b"
EPISODE_SUBTITLE_DEFAULT_CONTRACT = "a1f68f9818103c5470d7c3c137ef8c4726519890da36bad12a650f29b787376d"
EPISODE_DURATION_EXCEPTION_CONTRACT = "67fe015eadac57027084ba479147ca3b83cfc1d62edf667ce9eae6cc8a5ae09b"
EPISODE_GALLERY_CONTRACT = "442750a91d4a3564c6dcb7a4aa63e86a8d4534a3570b0900fec689056a9ea186"
EPISODE_SCENE_PREFIX_CONTRACT = "fe67cfbb5bbe70eaa867eedfff6c1ed175a3a4d0f4775214eefb31358e6c0f8a"
EPISODE_TAKE_GROUPS_CONTRACT = "06aa81a3d14eb4af4a00a1055d980ed3c13060eaffb4b1d88fcc46d5aede8b93"
EPISODE_INTEGER_SECONDS_CONTRACT = "767a5e9bacf62c127bbe7e6a4edc10a7089b5e16565ea3b484702716f1899599"
EPISODE_REVIEW_CONTRACT = "fcb4ab6b2ff6fff127c9803c6400e5512c2303a706ddce12f2269fca8f779166"
EPISODE_DIRECTOR_BRIEF_CONTRACT = "797eb35170035bace30ba340ba67b87105de4436bd36122b3fe4921739053625"
EPISODE_LAYOUT_LABELS_CONTRACT = "8c6e5a52622c422553d56c27e6d63ccd5708cf48010a0caeb4f782afbcb9b42e"
EPISODE_LAYOUT_GOAL_CONTRACT = "f2b8074887a0c7d8f0c14eba7c6be7a054a82f5ececc782c2a54f99fabc2f146"
EPISODE_NEWAPI_CONTRACT = "7caf94fc498d478642df8d6fbc115f8a10b64cfe9a7fd71116eb9670785da2a4"
EPISODE_TOOL_CORRECTION_CONTRACT = "9722543c7d6ae4baa61ec6e4961897f52f256d807b629e4a43cf89429fd1266c"
EPISODE_ASSET_CONTEXT_CONTRACT = "dfcdcbba94b1db5ba98305ce9c7133ea74e39a7c38833098135a112398df11d5"
EPISODE_OREGON_V2_CONTRACT = "25028bff422277e578e0c987ea868246e43c7320622bcb90a6ac13420941f584"
EPISODE_PORTRAIT_V4_CONTRACT = "6e07b28219c21ace58b336c6478dda570f76524f08ec8d8c8ca592b8b6ca2f28"
EPISODE_PORTRAIT_EVIDENCE_CONTRACT = "566b8492b4f4518a44c967852adaec57af290735974d46795dd59b6d846efc95"
EPISODE_CLARIFICATION_CONTRACT = "ee4ff793b03d29e28ae1d806f57499f19be544450c54dc39669c54c1150d3a4c"
EPISODE_ASSET_BATCH_CONTRACT = "1dfdceeb4f6163368f374b03885d5c728a100dd267133902be694023cfb8a172"
EPISODE_CDN_CONTRACT = "59fb6c956d649815b07e4368272652ff6742844b412375e89375e2246060a643"
EPISODE_ROUNDED_TIMING_CONTRACT = "66e318998f6bc2f032d0b711299321d9722791c99560c5a380c786bb04222766"
EPISODE_MEDIA_FAILURE_CONTRACT = "dc10ef66da415c1261b7f755c87823ecb6b0416269e507205d0d7068bd48199b"
EPISODE_ASSET_WRITE_CONTRACT = "6e05a88540425ab4c7df5f1398609161b381d6401c833936117d3895cfab8a74"
EPISODE_SCENE_PERSPECTIVE_CONTRACT = "db85ede9b4f587dbe23642ae6ee2beb51028fd39e39578784cc23cec4cb9877f"
EPISODE_FRAME_AUDIT_CONTRACT = "c71cb87d04c3b7fe9b5ecc828c0ab42aa7fa20dd9c13cefce3523b625590153f"
EPISODE_BOUND_PORTRAIT_READ_CONTRACT = "dd7dcec91bb547c265f4775bcb526d4c293f9d8bc3d96828b8e88cf3063615d2"


@lru_cache(maxsize=1)
def contract_digest() -> str:
    """计算当前 IFC 源码与资料清单的合同摘要，作为恢复兼容性检查的依据。

    只读取明确列出的现行模块；源码正文包含注释，因此纯注释升级也需要核对兼容摘要。
    """
    root = Path(__file__).parent
    files = [root / name for name in (
        "skills/manifest.json", "prompting.py", "production.py", "graph.py",
        "video_worker/contracts.py", "media_worker/schema.py", "api_services/asr.py",
        "media_failure.py", "video_worker/recovery.py",
        "llm_gateway/factory.py", "llm_gateway/params.py",
    )]
    # 对话和结算通知均不执行制作图，更新展示文案不影响已封版的任务。
    chat_only = {root / "creative/chapter_chat.py", root / "creative/chapter_chat_system.md",
                 root / "creative/artifact_images.py", root / "creative/agent_identity.md",
                 root / "creative/notification.py", root / "creative/production_notification.md",
                 root / "orchestration/notification.py", root / "orchestration/notification_contract.py",
                 root / "orchestration/chapter_chat.py", root / "orchestration/chapter_status.py"}
    for package in ("creative", "orchestration", "skill_runtime", "web_search", "subtitles", "srt_worker"):
        files.extend(p for p in (root / package).glob("*")
                     if p.suffix in {".py", ".md"} and p not in chat_only and p.is_file())
    digest = hashlib.sha256()
    for path in sorted(files):
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(path.read_bytes().replace(b"\r\n", b"\n"))
    return digest.hexdigest()


def _fingerprint(request, settings, contract: str) -> str:
    """组合合同摘要、有效 Manager 参数和搜索入口，计算任务的执行配置指纹。"""
    from chain_parallelism.production import production_params

    if request.production.engine != "ifc":
        raise ValueError("旧 Agent 流程已退役；历史结果仍可查看，请新建 IFC 任务。")
    search = {"enabled": request.production.enable_web_search}
    if request.production.enable_web_search:
        search.update(gateway_url=settings.web_search_gateway_url,
                      tool_name=settings.web_search_tool_name,
                      protocol_version=settings.web_search_mcp_protocol_version)
    def model_parameters(params):
        values = params.model_dump()
        # 显式选通道才写入指纹，旧检查点保留原有的参数表示。
        if values.get("responses_provider") is None:
            values.pop("responses_provider", None)
        return values

    manager = production_params(request.production, settings)["manager"]
    data = {"contract": contract, "engine": "ifc",
            "manager": model_parameters(manager),
            "web_search": search}
    cdn_contract = contract in {EPISODE_MEDIA_FAILURE_CONTRACT, EPISODE_ROUNDED_TIMING_CONTRACT, EPISODE_CDN_CONTRACT}
    if cdn_contract and any(r.s3_uri.startswith("https://") for r in request.reference_images):
        data["bound_references"] = [r.model_dump() for r in request.reference_images]
    if ((cdn_contract or contract in {EPISODE_ASSET_BATCH_CONTRACT, EPISODE_ASSET_WRITE_CONTRACT, EPISODE_SCENE_PERSPECTIVE_CONTRACT,
                     EPISODE_FRAME_AUDIT_CONTRACT, EPISODE_CLARIFICATION_CONTRACT,
                     EPISODE_BOUND_PORTRAIT_READ_CONTRACT, EPISODE_PORTRAIT_EVIDENCE_CONTRACT,
                     EPISODE_PORTRAIT_V4_CONTRACT})
            and request.production.review_workflow == "episode_v2"):
        portraits = [ref.model_dump() for ref in request.reference_images if ref.category == "character"]
        if portraits:
            data["portrait_inputs"] = portraits
            if request.dialog_manager:
                data["portrait_manager"] = model_parameters(request.dialog_manager.applied_to(manager))
    if request.production.image_model != LEGACY_BYTE_IMAGE_MODEL:
        # 历史任务固定使用 5.0 Pro；只为不同选择增加指纹字段，保留旧检查点的原值。
        data["image_model"] = request.production.image_model
    if request.production.video.censoring_level is not None:
        data["censoring_level"] = request.production.video.censoring_level
    if request.production.interaction_mode != "auto":
        # 自动模式不改变旧指纹表示；审阅任务的用户确认要求不能被恢复参数关闭。
        data["interaction_mode"] = request.production.interaction_mode
    if request.production.review_workflow:
        data["review_workflow"] = request.production.review_workflow
    if request.production.initial_goal != "episode":
        # 角色图是新章的明确首轮边界；历史剧本优先的指纹保持原样。
        data["initial_goal"] = request.production.initial_goal
    if request.selected_portraits:
        uploads = {r.reference_id: r for r in request.reference_images}
        data["selected_portraits"] = [
            [item.model_dump(), uploads[item.reference_id].model_dump()]
            for item in request.selected_portraits
        ]
    legacy = {PRE_CLEANUP_CONTRACT, PRE_COMMENT_CONTRACT, IFC_EXTRACTION_CONTRACT,
              PRE_SUBTITLE_CONTRACT, IFC_SUBTITLE_CONTRACT}
    options = request.production
    if (contract not in legacy and options.stop_after == "video_concat" and options.subtitles_enabled
            and options.subtitle_mode == "asr" and options.subtitle_review == "llm"):
        from chain_parallelism.production import srt_worker_params

        data["srt_worker"] = {"params": model_parameters(srt_worker_params(options, settings)),
                              "instructions": options.subtitle_instructions}
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def execution_fingerprint(request, settings) -> str:
    """为新任务生成当前执行指纹，供保存请求及后续恢复时比对。"""
    return _fingerprint(request, settings, contract_digest())


def accepted_execution_fingerprints(request, settings) -> frozenset[str]:
    """返回当前版本允许恢复的指纹集合，仅兼容已核对的旧版与纯注释变更前版本。

    兼容仅在当前源码精确匹配已审阅摘要时生效，且必须使用相同模型与搜索配置；
    未来未审阅的源码变化不会自动继承旧任务的恢复资格。
    """
    current = contract_digest()
    accepted = {_fingerprint(request, settings, current)}
    if current == EPISODE_MEDIA_FAILURE_CONTRACT:
        # 已发出的审批沿用原版本，未更改图节点、媒体输入身份、参考图绑定和付费回执。
        current = EPISODE_ROUNDED_TIMING_CONTRACT
        accepted.add(_fingerprint(request, settings, current))
    if current == EPISODE_ROUNDED_TIMING_CONTRACT:
        # Old jobs keep the pinned photography instructions, integer bookings and media revisions.
        current = EPISODE_CDN_CONTRACT
        accepted.add(_fingerprint(request, settings, current))
    if current == EPISODE_CDN_CONTRACT:
        # CDN bindings did not exist on older hosts. S3 requests keep their original recovery rules.
        if any(r.s3_uri.startswith("https://") for r in request.reference_images):
            return frozenset(accepted)
        current = EPISODE_ASSET_BATCH_CONTRACT
        accepted.add(_fingerprint(request, settings, current))
    if current == EPISODE_ASSET_BATCH_CONTRACT:
        # In-flight tool conversations retain their protocol. Only fresh asset turns use batch authoring.
        current = EPISODE_ASSET_WRITE_CONTRACT
        accepted.add(_fingerprint(request, settings, current))
    if current == EPISODE_ASSET_WRITE_CONTRACT:
        # Legacy asset calls remain readable. Stored IDs, versions and approvals keep their meaning.
        current = EPISODE_SCENE_PERSPECTIVE_CONTRACT
        accepted.add(_fingerprint(request, settings, current))
    if current == EPISODE_SCENE_PERSPECTIVE_CONTRACT:
        # Saved scene prompts retain the renderer version of their original asset.
        current = EPISODE_FRAME_AUDIT_CONTRACT
        accepted.add(_fingerprint(request, settings, current))
    if current == EPISODE_FRAME_AUDIT_CONTRACT:
        # Existing review interrupts still resume directly. Future frame generation runs the new audit.
        current = EPISODE_CLARIFICATION_CONTRACT
        accepted.add(_fingerprint(request, settings, current))
    if current == EPISODE_CLARIFICATION_CONTRACT:
        # Older pending questions are read with their original binding and resolved by the new protocol.
        current = EPISODE_BOUND_PORTRAIT_READ_CONTRACT
        accepted.add(_fingerprint(request, settings, current))
    if current == EPISODE_BOUND_PORTRAIT_READ_CONTRACT:
        # Chat extends the read-only catalogue; saved production inputs and approvals retain their meaning.
        current = EPISODE_PORTRAIT_EVIDENCE_CONTRACT
        accepted.add(_fingerprint(request, settings, current))
    if current == EPISODE_PORTRAIT_EVIDENCE_CONTRACT:
        accepted.add(_fingerprint(request, settings, EPISODE_PORTRAIT_V4_CONTRACT))
        # Existing checkpoints resume at their stored node. Only a fresh start inspects uploads.
        accepted.add(_fingerprint(request, settings, EPISODE_OREGON_V2_CONTRACT))
        current = EPISODE_ASSET_CONTEXT_CONTRACT
        accepted.add(_fingerprint(request, settings, current))
    if current == EPISODE_ASSET_CONTEXT_CONTRACT:
        # 仅改变后续创作输入和提示词保存回执，旧检查点的审批版本、模型及已提交媒体继续按原值核对。
        current = EPISODE_TOOL_CORRECTION_CONTRACT
        accepted.add(_fingerprint(request, settings, current))
    if current == EPISODE_TOOL_CORRECTION_CONTRACT:
        # 新暂停原因只在新的工具失败后写入；旧中断、已付费媒体标识和审批 revision 原样恢复。
        current = EPISODE_NEWAPI_CONTRACT
        accepted.add(_fingerprint(request, settings, current))
    if current == EPISODE_NEWAPI_CONTRACT:
        # Earlier runtimes cannot execute a task explicitly bound to NewAPI.
        overrides = (request.production.manager, request.production.srt_worker, request.dialog_manager)
        if any(params and params.responses_provider == "newapi" for params in overrides):
            return frozenset(accepted)
        accepted.add(_fingerprint(request, settings, EPISODE_LAYOUT_GOAL_CONTRACT))
    layout_compatible = current in {EPISODE_LAYOUT_GOAL_CONTRACT, EPISODE_NEWAPI_CONTRACT}
    if layout_compatible:
        # Only the next layout authoring instruction changed. Saved layouts and media jobs keep their inputs.
        accepted.add(_fingerprint(request, settings, EPISODE_LAYOUT_LABELS_CONTRACT))
    labels_compatible = current == EPISODE_LAYOUT_LABELS_CONTRACT or layout_compatible
    if labels_compatible:
        # Existing director snapshots still resolve the original floor-plan skill by path and hash.
        accepted.add(_fingerprint(request, settings, EPISODE_DIRECTOR_BRIEF_CONTRACT))
    director_compatible = current == EPISODE_DIRECTOR_BRIEF_CONTRACT or labels_compatible
    if director_compatible:
        # The role text changes only when initializing a director context. Saved tasks keep
        # their stored messages and media inputs, including tasks with selected portraits.
        accepted.add(_fingerprint(request, settings, EPISODE_REVIEW_CONTRACT))
    if request.selected_portraits:
        return frozenset(accepted)
    review_compatible = current == EPISODE_REVIEW_CONTRACT or director_compatible
    if review_compatible:
        # Draft portrait adoption is opt-in. Old episodes retain their pinned graph and image inputs.
        accepted.add(_fingerprint(request, settings, EPISODE_INTEGER_SECONDS_CONTRACT))
        # Existing segment schedules retain their requested durations and paid-media identities.
        accepted.add(_fingerprint(request, settings, EPISODE_TAKE_GROUPS_CONTRACT))
        # Stored galleries and prompt pairs without an explicit edit operation retain their original media inputs.
        # The prior photography skill and its approved shot groups can still be read from their pinned snapshot.
        accepted.add(_fingerprint(request, settings, EPISODE_SCENE_PREFIX_CONTRACT))
        # Legacy scene images and in-flight deliveries retain their original generation inputs.
        accepted.add(_fingerprint(request, settings, EPISODE_GALLERY_CONTRACT))
        # Gallery feedback is opt-in. Existing reviews and paid media keep their stored inputs.
        accepted.add(_fingerprint(request, settings, EPISODE_DURATION_EXCEPTION_CONTRACT))
        # Existing checkpoints keep their frozen inputs after the single authorized duration exception.
        accepted.add(_fingerprint(request, settings, EPISODE_SUBTITLE_DEFAULT_CONTRACT))
        # 新默认只在创建时生效，恢复时沿用已保存的字幕选项。
        accepted.add(_fingerprint(request, settings, EPISODE_SHARED_LAYOUT_CONTRACT))
        # A script without layout_id retains its original scene-keyed maps and approved VP inputs.
        accepted.add(_fingerprint(request, settings, EPISODE_SCENE_LAYOUT_CONTRACT))
        # Existing shots without cut markers keep their original shape; archived requests retain subtitle settings.
        accepted.add(_fingerprint(request, settings, EPISODE_ASSET_REFERENCES_CONTRACT))
        # Unedited episode_v2 pairs retain the original reference order and paid-job identity.
        accepted.add(_fingerprint(request, settings, EPISODE_TWO_IMAGE_CONTRACT))
        accepted.add(_fingerprint(request, settings, EPISODE_ROUTING_CONTRACT))
    if request.production.video.censoring_level is not None:
        return frozenset(accepted)
    if review_compatible:
        # V12 had no explicit VP server group. Its frozen image and video inputs can be reused.
        accepted.add(_fingerprint(request, settings, EPISODE_V12_CONTRACT))
    if request.production.review_workflow == "episode_v2":
        return frozenset(accepted)
    if review_compatible:
        # Old sessions keep their frozen workflow and image model, including V11's selectable models.
        accepted.add(_fingerprint(request, settings, EPISODE_V11_CONTRACT))
    if request.production.image_model != LEGACY_BYTE_IMAGE_MODEL:
        # 以下旧合同均不支持选择生图模型，不能用兼容规则更换进行中任务的模型。
        return frozenset(accepted)
    if review_compatible:
        accepted.add(_fingerprint(request, settings, EPISODE_V10_CONTRACT))
        # V9 的待执行剧本工具有兼容入口；已有剧本、视频和无剪切区间的成片仍可按原合同恢复。
        accepted.add(_fingerprint(request, settings, EPISODE_V9_CONTRACT))
        # V8 已有独立角色图目标。历史任务仍按各自的模型额度、授权范围和输入校验。
        accepted.add(_fingerprint(request, settings, EPISODE_V8_CONTRACT))
    if request.production.initial_goal != "episode":
        return frozenset(accepted)
    if review_compatible:
        accepted.add(_fingerprint(request, settings, EPISODE_V7_CONTRACT))
        # ASR 的负词时间戳改用既有句级格式；V6 已存字幕和审阅状态均可恢复。
        accepted.add(_fingerprint(request, settings, EPISODE_V6_CONTRACT))
        # V5 的历史指纹额外包含三个独立闲聊文件。
        accepted.add(_fingerprint(request, settings, EPISODE_V5_CONTRACT))
        # V4 已存镜头可缺少出镜表，反序列化保留原封版散列；只对新写入要求新字段。
        # 仅允许原模型、审阅模式及相同配置的 V4 指纹，不解除其他版本的校验。
        accepted.add(_fingerprint(request, settings, EPISODE_V4_CONTRACT))
    if review_compatible and request.production.review_workflow is None:
        # 与线上旧版同路由、旧工具、旧审批散列。不得将旧任务带入提前生图的新合同。
        for source in (PRE_EPISODE_CONTRACT, DIALOG_INTERACTION_CONTRACT, DIALOG_64_TURN_CONTRACT, DIALOG_REVIEW_CONTRACT):
            accepted.add(_fingerprint(request, settings, source))
    if current == DIALOG_INTERACTION_CONTRACT:
        # 只有新写分镜使用新约束；旧封镜和已提交的视频请求按冻结版本恢复。
        accepted.add(_fingerprint(request, settings, DIALOG_64_TURN_CONTRACT))
    if current in {DIALOG_64_TURN_CONTRACT, DIALOG_INTERACTION_CONTRACT}:
        accepted.add(_fingerprint(request, settings, DIALOG_REVIEW_CONTRACT))
    if current == IFC_EXTRACTION_CONTRACT:
        accepted.add(_fingerprint(request, settings, PRE_CLEANUP_CONTRACT))
        accepted.add(_fingerprint(request, settings, PRE_COMMENT_CONTRACT))
    if current == IFC_SUBTITLE_CONTRACT and request.production.subtitle_mode == "model":
        accepted.add(_fingerprint(request, settings, PRE_SUBTITLE_CONTRACT))
    if current == IFC_SRT_WORKER_CONTRACT:
        # 只兼容明确审阅的上一合同；重算时保留原字幕模型/指令与搜索配置，不能借修复改参。
        accepted.add(_fingerprint(request, settings, PRE_SRT_STRICT_CONTRACT))
        if request.production.subtitle_review == "verbatim":
            accepted.add(_fingerprint(request, settings, IFC_SUBTITLE_CONTRACT))
            if request.production.subtitle_mode == "model":
                accepted.add(_fingerprint(request, settings, PRE_SUBTITLE_CONTRACT))
    return frozenset(accepted)


def require_workflow(version: str | None) -> None:
    """拒绝把其他工作流版本交给当前执行器；历史结果的只读查询不经过此恢复校验。"""
    if version != WORKFLOW_VERSION:
        raise ValueError("流程版本不匹配，请创建新版任务；历史任务仍可查看。")

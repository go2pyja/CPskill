"""从已批准的本集产物投影参考资产所需事实，只在进入资产创作回合时构建。"""

import json


def _excerpt(value, limit):
    return value if len(value) <= limit else value[:limit - 1] + "…"


def _labels(values):
    return [_excerpt(label, 100) for label in values[:16]] + (["…"] if len(values) > 16 else [])


def _rows(items, budget):
    """长剧集保留可寻址的原始产物；返回总数，让模型知道哪些行需要按需读取。"""
    rows, used, total = [], 0, 0
    for item in items:
        total += 1
        if used <= budget:
            used += len(json.dumps(item, ensure_ascii=False)) + 2
            if used <= budget:
                rows.append(item)
    return {"total": total, "items": rows}


def _shots(board):
    for scene_id, scene in board.items():
        for shot in scene.get("shots", []):
            row = {"scene_id": scene_id, "shot_id": shot["shot_id"],
                   "visual_needs": _labels(shot.get("visual_needs", [])),
                   "focus": _excerpt(shot.get("focus", ""), 180),
                   "action": _excerpt(shot.get("action", ""), 460)}
            # 旧镜头可能没有结构化的出镜人物；缺失不等价于空镜，保留按镜号读原文的路径。
            if shot.get("on_screen_cast") is not None:
                names = dict.fromkeys(name for interval in shot["on_screen_cast"] for name in interval["characters"])
                row["visible_people"] = _labels(list(names))
            yield row


def asset_brief(state, *, complete_rows=False):
    """投影文本作为模型输入；封版产物、完整证据及媒体引用仍由各自的 state 字段持有。"""
    def rows(items, budget):
        # 一次返回模式没有回读工具，保留每条摘要，字段长度仍沿用原来的限制。
        if complete_rows:
            data = list(items)
            return {"total": len(data), "items": data}
        return _rows(items, budget)

    art = state["artifacts"]
    story = art.get("story_spec") or {}
    scenes = story.get("scenes", [])
    plans = {s["scene_id"]: s.get("layout_id", s["scene_id"]) for s in scenes}
    board = art.get("director_storyboard") or {}
    specs, variants = art.get("asset_specs") or {}, art.get("asset_variants") or {}
    selected = set(art.get("selected_variant_ids") or [])
    covered = {plans.get(v.get("scene_id")) for rid, v in variants.items()
               if specs.get(rid, {}).get("kind") == "location" and (v.get("required") or rid in selected)}
    targets = set(state["dialog"].get("targets") or [])
    records = state.get("records") or {}
    answer_ids = [row["evidence_locator"].removeprefix("record:")
                  for row in reversed(state.get("observations") or [])
                  if row.get("source_system") == "producer.ask_user" and
                  str(row.get("evidence_locator", "")).startswith("record:")]
    # 局部返修时先呈现用户选中的资产。在台账中只保留标识、版本和选择状态，不重复粘贴旧提示词。
    register = ({"asset_id": rid, "name": _excerpt(specs[rid].get("name", ""), 120),
                 "kind": specs[rid].get("kind"), "version": specs[rid].get("version"),
                 **{k: variants.get(rid, {})[k] for k in
                    ("subject_id", "variant_id", "scene_id", "required", "portrait_version_id")
                    if k in variants.get(rid, {})},
                 "selected": rid in selected}
                for rid in sorted(specs, key=lambda key: key not in targets))
    return {
        "story_version": story.get("version"),
        "visual_style": _excerpt(story.get("visual_style", ""), 1000),
        "locked_requirements": rows((_excerpt(v, 400) for v in story.get("locked_requirements", [])), 2200),
        "user_clarifications": rows(({"record_id": key, "excerpt": _excerpt(records[key]["raw_text"], 500)}
                                      for key in answer_ids if key in records), 1400),
        "characters": rows(({"name": _excerpt(c["name"], 100), "asset_id": c.get("asset_id"),
                              "biography": _excerpt(c.get("biography", ""), 420)}
                             for c in story.get("characters", [])), 3000),
        "scenes": rows(({"scene_id": s["scene_id"], "layout_id": plans[s["scene_id"]],
                         "layout_revision": (art.get("approved_layouts") or {}).get(plans[s["scene_id"]]),
                         "director_version": board.get(s["scene_id"], {}).get("version"),
                         "setting": _excerpt(s.get("setting", ""), 200),
                         "blocking": _excerpt(s.get("blocking", ""), 240),
                         "script_cast": _labels(s.get("characters", []))}
                        for s in scenes), 3700),
        "shots": rows(_shots(board), 10000),
        "assets": rows(register, 4000),
        "layouts_needing_environment": rows((lid for lid in dict.fromkeys(plans.values())
                                              if lid is not None and lid not in covered), 1000),
        "sources": ("Use read_artifact for full evidence when items are omitted (total > shown), text ends in …, "
                    "or a historical shot has no visible_people. Read story_spec fields characters/scenes/"
                    "locked_requirements/visual_style, director_shots by shot_id, director_storyboard by scene_id, "
                    "layout_specs/layout_images by layout_id and asset_specs/asset_variants by asset_id. "
                    "Use read_record for the user's exact clarification."),
    }

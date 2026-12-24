"""Validate Manager-authored video text without composing or rewriting it."""

from __future__ import annotations

import re
from collections import Counter
from decimal import Decimal

from chain_parallelism.subtitles.policy import model_subtitles_enabled

from .episode_timing import round_seconds
from .staging import MAX_ON_SCREEN_PEOPLE

REQUIRED_PROMPT_FILES = (
    "h3-prompt-writing/SKILL.md",
    "h3-prompt-writing/references/ref-en.txt",
    "h3-prompt-writing/references/comfyui-node-adapter.md",
)

NO_MUSIC = "No background music."
NO_SFX = "No sound effects."
NO_SPEECH = "No spoken dialogue or narration."
SILENT = "Silent video: no speech, music or sound effects."
NO_SUBTITLES = "No subtitles, captions, text cards or screen overlays."
SUBTITLES = "Subtitles use only the supplied dialogue."


def staging_guidance():
    """Shared directing policy for new plans and review turns, not provider text.

    Blocking and interaction quality need the Manager's semantic review. Do not
    guess them from keywords, freeze all motion, or append this policy to paid
    requests. Existing sealed prompts keep their exact request identity.
    """
    return {
        "max_on_screen_people": MAX_ON_SCREEN_PEOPLE,
        "cast_limit": (
            "Show at most three distinct physical people at any instant, including background extras. "
            "Apply this to every director shot and every timeline block, not to the whole scene cast "
            "or the union of people across a video group. In director shots, declare on_screen_cast "
            "intervals for the actual people visible during 0..estimated_seconds. A character's "
            "plausible reflection counts once with that person; offscreen voices do not count. "
            "For larger ensembles use framing, shot/reverse-shot, entrances/exits or offscreen dialogue; "
            "preserve required actions and locked lines. Final prompts must follow the reviewed cast intervals."
        ),
        "independent_opening": (
            "Each video request is independent. Start its first timeline block with a concrete, "
            "self-contained opening state, including on cuts and the first segment. "
            "'Continue from the previous segment', 'same positions' or 'as before' cannot replace it. "
            "transition=continue is planning metadata, not automatic access to previous video frames. "
            "Preserve the agreed entry/exit facts and establish blocking again after a camera cut."
        ),
        "opening_state": {
            "camera": "Specify framing, viewing direction, screen axis and relevant entrances or landmarks.",
            "subjects": (
                "Identify each visible subject once: screen-left/right/center, foreground/background, "
                "side of a counter or obstacle, initial pose, body/face orientation and gaze target. "
                "Distinguish an offscreen speaker from a visible performer; do not invent extra cast."
            ),
            "props": (
                "State the count and location of important props, their current owner, which hand "
                "holds each one, and its grip/contact or physical support. Distinguish held, pocketed, "
                "resting on a surface and fixed to equipment; do not assume invisible prior actions."
            ),
            "reflections": (
                "Allow physically plausible mirrors and reflections when the scene requires them. "
                "Relate a reflection to its source subject and surface; do not count it as another performer "
                "or ban all reflective materials to solve identity errors."
            ),
        },
        "motion_plan": {
            "preserve_action": (
                "Keep motivated walking, turning, entrances/exits, training, gestures and plot-critical "
                "object interactions. Do not make every shot a planted conversation, fix every prop, "
                "ban camera movement globally or remove a required physical event for convenience."
                " Deliberate stillness in a dialogue or reaction is valid; do not invent movement just to add motion."
            ),
            "simplify_incidental_interactions": (
                "Remove redundant pocket retrievals, repeated hand changes and unnecessary prop transfers "
                "when they carry no story information. An incidental flyer can already be held at the opening; "
                "this is an option, not a rule for every object or scene."
            ),
            "stage_essential_interactions": (
                "For a necessary handoff, lift, strike, catch or drop, describe one readable causal beat "
                "at a time: initial grip/support, actor and target, contact, movement path/speed, "
                "release or receiving grip, and visible outcome. Keep body, equipment and object geometry "
                "consistent. Give complex actions enough time or use a motivated insert/shot boundary; "
                "preserve the action instead of replacing it with stillness."
            ),
            "example": (
                "Essential handoff: receiver reaches; both hands contact the same object; receiver grips; "
                "giver releases; receiver withdraws with it. Essential lift: establish stance and grip, "
                "show one controlled repetition and a supported finish. Do not erase either action."
            ),
        },
        "scope_and_continuity": (
            "Frame and bind only cast and assets needed to tell the approved beat; avoid gratuitous distant "
            "duplicates and unrelated background actions. Image N must keep its actual binding. "
            "Do not silently drop approved references, events or locked dialogue to simplify generation: "
            "revise their upstream plan through the existing review flow when needed. "
            "End with concrete visible positions, orientations, prop ownership/support and action results "
            "that the next segment can explicitly establish."
        ),
        "self_review": (
            "Before saving, check opening positions/orientations/gaze and prop contacts, actor/object counts, "
            "a readable action sequence within the time budget, preserved required motion and dialogue, "
            "consistent image bindings and an explicit ending. Write the final prose yourself; "
            "the host validates/maps it without rewriting or adding these instructions."
        ),
    }


def required_prompt_references(references):
    """Resolve manifest IDs rather than depending on opaque resource hashes."""
    return [row for path in REQUIRED_PROMPT_FILES for row in references.values()
            if row.get("source_file") == path and row["id"] == row.get("document_id")]


def missing_prompt_references(references, loaded):
    rows = required_prompt_references(references)
    if len(rows) != len(REQUIRED_PROMPT_FILES):
        raise ValueError("video_prompt_materials_unavailable: required H3 resources are missing from the catalog")
    missing = []
    for row in rows:
        parts = [part["id"] for part in references.values()
                 if part.get("document_id") == row["id"] and part["id"] != row["id"]]
        if row["id"] not in loaded and not (parts and all(part in loaded for part in parts)):
            missing.append(row["id"])
    return missing


def required_controls(production, *, audio):
    """Small literal constraints authored by the Manager, never appended by code."""
    controls = []
    if not audio:
        controls.append(SILENT)
    else:
        if production.get("dialogue_enabled", True) is False:
            controls.append(NO_SPEECH)
        if production.get("music_enabled") is not True:
            controls.append(NO_MUSIC)
        if production.get("sound_effects_enabled") is False:
            controls.append(NO_SFX)
    controls.append(SUBTITLES if model_subtitles_enabled(production) else NO_SUBTITLES)
    return controls


# A colon is the original inline form. Looser delimiters need a heading
# boundary so a duration, a spoken line's timing or a cut cue is not a block.
_TIME_BLOCK = re.compile(
    r"""
    (?P<boundary> ^[ \t]* | (?<=[.!?。！？])[ \t]+ )?
    (?<![\w.]) (?P<shot> \[Shot[ \t]+\d+\][ \t]* )?
    (?P<bracket> \[[ \t]* )?
    (?P<start> \d+(?:\.\d+)? ) [ \t]* (?P<unit>s[ \t]*)?
    (?: [-–—] | (?P<word>to) ) [ \t]*
    (?P<end> \d+(?:\.\d+)? ) [ \t]* s [ \t]*
    (?(bracket) \](?:[ \t]*[:：])?
      | (?: [:：] | (?P<dash>[–—]) | (?P<punct>[.,])(?=\s|$)
          | (?P<tag> \(shot[ \t]+[\w-]+(?:,[^()\r\n]*)?\)[ \t]*[:：] ) )
    )
    """,
    re.IGNORECASE | re.MULTILINE | re.VERBOSE,
)
_IMAGE = re.compile(r"\bImage\s+(\d+)\b", re.IGNORECASE)
_FOREIGN_LABEL = re.compile(r"__MINIMAX_H3_REF_\d+__|<(?:Picture|Subject|Audio|Video)\s+\d+>", re.IGNORECASE)


def _shot_summary(prompt, blocks, index):
    """A shot label may introduce finer blocks spanning exactly the same interval."""
    heading = blocks[index]
    if index + 2 >= len(blocks):
        return False
    intro = prompt[heading.end():blocks[index + 1].start()].strip()
    # "One continuous 0-10s: 0-3s: ... 3-10s: ..." has an empty overall
    # title, not an action preceding a restart. Never discard a plain action.
    overall = (index == 0 and not intro and
               re.search(r"(?im)^[ \t]*one continuous[ \t]+\Z", prompt[:heading.start()]))
    if not (overall or heading["shot"] or (heading["dash"] and intro.endswith((":", "：")))):
        return False
    cursor, end = float(heading["start"]), float(heading["end"])
    for j in range(index + 1, len(blocks)):
        part = blocks[j]
        if float(part["start"]) != cursor or float(part["end"]) <= cursor:
            return False
        cursor = float(part["end"])
        if cursor >= end:
            return cursor == end and j > index + 1 and (not overall or j == len(blocks) - 1)
    return False


def _time_blocks(prompt: str):
    blocks = []
    for match in _TIME_BLOCK.finditer(prompt):
        if not match["shot"]:
            if match["punct"]:
                continue
            if match["boundary"] is None and any(match[k] for k in ("bracket", "dash", "tag", "unit", "word")):
                continue
        blocks.append(match)
    for i, match in enumerate(blocks):
        if not _shot_summary(prompt, blocks, i):
            yield match


def validate_opening_blocking(prompt: str, opening: str) -> None:
    """只检查 Manager 已把计划中的落幅写在首个时间块开头，不改动正文。"""
    first = next(_time_blocks(prompt), None)
    anchor = " ".join(opening.split())
    body = " ".join(prompt[first.end():].split()) if first else ""
    if not anchor or not first or float(first["start"]) != 0 or not body.startswith(anchor):
        raise ValueError("opening_blocking: start the first 0-…s: block with the planned English "
                         "entry_state verbatim, before describing the new action")
    # 半个单词（如 left / leftward）不能冒充完整状态；允许下一个动作直接接标点。
    if body[len(anchor):len(anchor) + 1].isalnum() and anchor[-1].isalnum():
        raise ValueError("opening_blocking: the complete opening sentence must precede the new action")


def validate_final_prompt(segment, production, *, audio, rounded=False):
    """Fail with repairable feedback; never substitute a summary or add prose.

    These checks cover explicit contracts, not the cinematic quality or semantic
    correctness of the scene. The Manager still reviews its own directing choices.
    """
    prompt = segment["video_prompt"]
    if not prompt.strip() or prompt != prompt.strip():
        raise ValueError("final_video_prompt: provide nonempty final text without surrounding whitespace")
    if _FOREIGN_LABEL.search(prompt):
        raise ValueError("final_video_prompt: use Image N in asset_ids order; H3/ComfyUI reference tokens are not mapped by this host")
    labels = {int(match) for match in _IMAGE.findall(prompt)}
    expected = set(range(1, len(segment["asset_ids"]) + 1))
    if labels != expected:
        raise ValueError(f"final_video_prompt: reference labels must be exactly Image 1..{len(expected)} in asset_ids order; found {sorted(labels)}")
    cursor = 0.0
    blocks = [(match["start"], match["end"]) for match in _time_blocks(prompt)]
    for start, end in blocks:
        start, end = float(start), float(end)
        if abs(start - cursor) > 0.001 or end <= start:
            raise ValueError("final_video_prompt: use one continuous, nonoverlapping timeline with headings such as 0-5s:")
        cursor = end
    if rounded:
        # Compare the original decimal end only. Never round individual cuts or mask gaps.
        end = Decimal(blocks[-1][1]) if blocks else Decimal(0)
        if end > 15 or round_seconds(end) != segment["duration_seconds"]:
            raise ValueError("final_video_prompt: timeline headings must start at 0 and end at the booked "
                             "duration or a value rounding to it (.5 up, e.g. 0-9.4s: for 9 seconds)")
    elif not blocks or abs(cursor - segment["duration_seconds"]) > 0.001:
        raise ValueError("final_video_prompt: timeline headings must cover 0..duration_seconds exactly (e.g. 0-5s:)")
    present_dialogue = (audio and production.get("dialogue_enabled", True)) or model_subtitles_enabled(production)
    if present_dialogue:
        lines = Counter(line["text"] for shot in segment["shots"] for line in shot.get("dialogue", []))
        missing = [text for text, count in lines.items() if prompt.count(text) < count]
        if missing:
            raise ValueError("final_video_prompt: include every supplied dialogue verbatim: " + repr(missing))
    elif any(line["text"] in prompt for shot in segment["shots"] for line in shot.get("dialogue", [])):
        raise ValueError("final_video_prompt: omit dialogue from final text when both dialogue audio and subtitles are disabled; keep it in the structured plan")
    missing_controls = [line for line in required_controls(production, audio=audio) if line not in prompt]
    if missing_controls:
        raise ValueError("final_video_prompt: include the requested production controls verbatim: " + repr(missing_controls))
    if model_subtitles_enabled(production) and NO_SUBTITLES in prompt:
        raise ValueError("final_video_prompt: subtitles are enabled; remove the contradictory no-subtitles instruction")
    return prompt

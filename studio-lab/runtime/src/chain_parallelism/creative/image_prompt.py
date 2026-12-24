"""Image authoring prerequisites and exact mapping of sealed asset text."""

REQUIRED_IMAGE_FILE = "image-prompt-writing/SKILL.md"
SCENE_SKILL_ID = "skill.scene-environment-prompt"
SCENE_LAYOUT_PREFIX_V1 = (
    "Build the empty physical set shown in Image 1. "
    "At every place where a drawn annotation overlays a surface, "
    "render the underlying material continuously, with its natural texture and wear."
)
SCENE_LAYOUT_PREFIX_V2 = (
    "Image 1 is a layout reference for the positions and sizes of physical features. "
    "Render the empty environment from the single camera described below. "
    "Replace diagram marks and staging symbols with the continuous surfaces beneath them."
)
SCENE_LAYOUT_V2 = (
    "One people-free 16:9 environment establishing shot. "
    "Compose a wide horizontal view from one attainable camera position. "
    "Frame the subject and the surroundings visible from that viewpoint. "
    "Describe the visible depth and a physical scale relationship. "
    "Use the supplied plan for spatial layout and the brief for scene state and rendering style."
)
IMAGE_RATIOS = {"character": "16:9", "location": "16:9", "prop": "1:1"}
IMAGE_LAYOUTS = {
    "character": "Left third: head-and-shoulders portrait. Right two thirds: complete head-to-toe front, side and back views of the same character; identical face, hair, clothing and colors; simple pale background.",
    "location": "One people-free 16:9 wide establishing shot of the environment. Place the camera far enough back to show the principal areas and the route between them together. Name the camera position, viewing direction, recognizable landmarks, light and materials. Keep the foreground and background free of people. Use the approved floor plan for geometry when supplied.",
    "prop": "One isolated prop on a pure white background, fully in frame; clear shape, material and details; no people or unrelated objects.",
}


def required_image_references(references):
    return [row for row in references.values()
            if row.get("source_file") == REQUIRED_IMAGE_FILE and row["id"] == row.get("document_id")]


def missing_image_references(references, loaded):
    rows = required_image_references(references)
    if len(rows) != 1:
        raise ValueError("image_prompt_materials_unavailable: image-prompt-writing is missing from the catalog")
    row = rows[0]
    parts = [part["id"] for part in references.values()
             if part.get("document_id") == row["id"] and part["id"] != row["id"]]
    return [] if row["id"] in loaded or (parts and all(part in loaded for part in parts)) else [row["id"]]


def validate_image_prompt(spec):
    """Validate the text boundary; composition and style remain Manager decisions."""
    prompt = spec["image_prompt"]
    if not prompt.strip() or prompt != prompt.strip():
        raise ValueError("final_image_prompt: provide complete nonempty text without surrounding whitespace")
    return prompt


def scene_layout_version(references) -> int:
    """Use the rules pinned to the task, or the current version for a new task."""
    return 2 if references is None or SCENE_SKILL_ID in references else 1


def scene_layout_prompt(body: str, version: int | None) -> str:
    """Preserve frozen requests; remove leading host prefixes echoed into a new body."""
    if version == 1:
        prefix, recognized = SCENE_LAYOUT_PREFIX_V1, (SCENE_LAYOUT_PREFIX_V1,)
    elif version == 2:
        prefix, recognized = SCENE_LAYOUT_PREFIX_V2, (SCENE_LAYOUT_PREFIX_V1, SCENE_LAYOUT_PREFIX_V2)
    else:
        return body
    while body.startswith(recognized):
        for echoed in recognized:
            body = body.removeprefix(echoed).lstrip()
    return prefix + "\n\n" + body if body else prefix


def scene_layout_prompt_v1(body: str) -> str:
    return scene_layout_prompt(body, 1)


def image_parameters(spec, production, visual_style):
    """New text passes through verbatim; frozen legacy jobs keep their paid digest."""
    if spec.get("image_prompt_format", "legacy_compiled") == "manager_final":
        return validate_image_prompt(spec), IMAGE_RATIOS[spec["kind"]]
    return (spec["image_prompt"] + "\nVisual style: " + visual_style,
            production.get("aspect_ratio") or "16:9")


def final_image_input(spec):
    """同一章节内画幅、上传内容和通道已冻结；完整正文只依赖本图实际输入。"""
    if not spec or spec.get("image_prompt_format") != "manager_final":
        return None
    from .artifacts import content_digest

    if spec.get("reference_id"):
        return content_digest({"upload": spec["reference_id"]})
    return content_digest({"prompt": validate_image_prompt(spec), "ratio": IMAGE_RATIOS[spec["kind"]]})

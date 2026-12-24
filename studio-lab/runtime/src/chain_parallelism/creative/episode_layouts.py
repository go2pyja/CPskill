"""Resolve episode scene occurrences to the physical spaces used by production."""

from .artifacts import ArtifactError


def layout_id_for_scene(artifacts, scene_id):
    story = artifacts.get("story_spec")
    if not story:
        # Historical media-only inputs have just the scene key on their sealed artifacts.
        return scene_id
    for scene in story["scenes"]:
        if scene["scene_id"] == scene_id:
            return scene.get("layout_id", scene_id)
    raise ArtifactError(f"Unknown scene in the current script: {scene_id}")


def layout_ids(artifacts):
    """One plan per important place, in the order it first appears in the script."""
    if not artifacts.get("story_spec"):
        return list(artifacts.get("layout_specs") or {})
    places = (s.get("layout_id", s["scene_id"]) for s in artifacts["story_spec"]["scenes"])
    return list(dict.fromkeys(place for place in places if place is not None))


def same_location(artifacts, first_scene_id, second_scene_id):
    """Cutaways have no shared place; their optional environment photo stays scene-local."""
    if not first_scene_id or not second_scene_id:
        return False
    if first_scene_id == second_scene_id:
        return True
    place = layout_id_for_scene(artifacts, first_scene_id)
    return place is not None and place == layout_id_for_scene(artifacts, second_scene_id)

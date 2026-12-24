"""区分历史模型字幕与新任务的音轨识别字幕，恢复时不改写封版提示词。"""


def model_subtitles_enabled(production: dict) -> bool:
    """旧存档没有模式字段，继续遵循原来的模型内字幕语义。"""
    return bool(production.get("subtitles_enabled")) and production.get("subtitle_mode", "model") == "model"


def asr_subtitles_enabled(production: dict) -> bool:
    """只有明确保存为 ASR 模式的任务，才在媒体完成后调用付费识别。"""
    return bool(production.get("subtitles_enabled")) and production.get("subtitle_mode") == "asr"

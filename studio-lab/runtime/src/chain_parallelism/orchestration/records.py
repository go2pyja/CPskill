"""Read original task records without depending on a creative stage."""


def source_brief(state: dict) -> str:
    """按记录顺序拼接非空 raw_text，返回供文本创作读取的完整原文；无正文时拒绝继续。"""
    text = "\n\n".join(
        record["raw_text"]
        for record in state.get("records", {}).values()
        if isinstance(record.get("raw_text"), str) and record["raw_text"].strip()
    )
    if not text.strip():
        raise ValueError("剧情原文不能为空")
    return text

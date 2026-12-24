"""Message helpers shared by the graph and the chat-model adapters."""

from __future__ import annotations


def message_text(message: object) -> str:
    """Flatten LangChain message content into plain text.

    Content may be a string or a list of content blocks depending on the
    provider, so both shapes are normalised here.
    """

    content = getattr(message, "content", message)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("text") is not None:
                parts.append(str(item["text"]))
        return "".join(parts)
    return str(content)


__all__ = ["message_text"]

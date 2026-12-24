"""Verified public links taken from the signed-in user’s search tool receipts."""

import json
from urllib.parse import urlsplit

MAX_SOURCES = 8


def valid_source_url(value: object) -> bool:
    if not isinstance(value, str) or not value or len(value) > 2048 or "\\" in value:
        return False
    if any(c.isspace() or not c.isprintable() for c in value):
        return False
    try:
        link = urlsplit(value)
        _ = link.port  # Reject non-numeric or out-of-range ports.
        return bool(link.scheme in {"http", "https"} and link.hostname
                    and link.username is None and link.password is None)
    except ValueError:
        return False


def _result_rows(data: dict) -> list:
    if isinstance(data.get("results"), list):
        return data["results"]
    # Some MCP connectors return multiple text blocks containing JSON records.
    content = data.get("content")
    if not isinstance(content, list):
        return []
    rows = []
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "text" or not isinstance(block.get("text"), str):
            continue
        try:
            decoded = json.loads(block["text"])
        except (ValueError, RecursionError):
            continue
        if isinstance(decoded, dict):
            decoded = decoded.get("results", [decoded] if "url" in decoded else [])
        if isinstance(decoded, list):
            rows.extend(decoded)
    return rows


def number_sources(receipt, sources):
    """Assign stable numbers across searches, using the connector's source fields only."""
    rows = _result_rows(receipt["data"])
    if rows and "results" not in receipt["data"]:
        receipt["data"] = {"results": rows}
    for row in rows:
        if not isinstance(row, dict):
            continue
        row.pop("source_number", None)
        url = row.get("url")
        if not valid_source_url(url):
            continue
        if url not in sources:
            if len(sources) >= MAX_SOURCES:
                continue
            title = row.get("title")
            title = title if isinstance(title, str) else ""
            title = " ".join("".join(c if c.isprintable() else " " for c in title).split())
            sources[url] = {"title": (title or urlsplit(url).hostname)[:300], "url": url}
        row["source_number"] = list(sources).index(url) + 1

"""Production object key boundaries shared by Runtime and the callback Lambda."""

import re
from urllib.parse import urlsplit

OWNER_SCOPE = r"production/users/[0-9a-f]{64}"


def split_owner_prefix(prefix: str) -> tuple[str, str]:
    prefix = prefix.strip("/")
    match = re.search(r"(?:^|/)(" + OWNER_SCOPE + r")$", prefix)
    return (prefix[:match.start()], match[1]) if match else (prefix, "")


def validate_media_sources(urls: list[str], *, bucket: str, prefix: str) -> None:
    """S3 inputs use our AWS credentials. HTTP inputs use their own external authorization."""
    if not split_owner_prefix(prefix)[1]:
        return
    for url in urls:
        uri = urlsplit(url)
        if uri.scheme == "s3" and (
            uri.netloc != bucket or uri.query or uri.fragment or not uri.path.startswith(f"/{prefix}/media/")
            or any(part in {"", ".", ".."} for part in uri.path[1:].split("/"))
        ):
            raise ValueError("视频素材不属于当前用户。")

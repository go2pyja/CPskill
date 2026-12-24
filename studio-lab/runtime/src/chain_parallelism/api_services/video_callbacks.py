"""Durable callback inbox. No model calls and no remote status-query invention."""

import hashlib
import secrets
import time
from urllib.parse import urlsplit

from chain_parallelism.api_services.video_callback_core import (
    CALLBACK_PATH,
    receipt_id,
    receipt_key,
)

from chain_parallelism.ownership_paths import split_owner_prefix


class VideoCallbackInbox:
    def __init__(self, store, *, base_url: str, video_host: str):
        self.store = store
        # Configuration preflight constructs the inbox before a task store exists.
        self.base_prefix, self.owner_scope = split_owner_prefix(store.prefix if store is not None else "")
        self.base_url = base_url.rstrip("/")
        self.video_host = video_host

    def check_config(self):
        parts = urlsplit(self.base_url)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username
            or parts.password
            or parts.query
            or parts.fragment
        ):
            raise ValueError("Veyra requires VIDEO_CALLBACK_BASE_URL: a public HTTPS receiver")
        from chain_parallelism.api_services.video_callback_core import video_url

        video_url("config-check.mp4", self.video_host)

    def key(self, identifier: str, kind: str):
        return receipt_key(self.base_prefix if kind == "reservation" else self.store.prefix, identifier, kind)

    async def prepare(self, call):
        self.check_config()
        if call.callback_id:
            if not call.notify_url:
                raise ValueError("cannot resubmit a restored callback receipt")
            return
        token = secrets.token_hex(32)
        identifier = receipt_id(token)
        if not await self.store.claim_json(
            self.key(identifier, "reservation"),
            {
                "expires_at": time.time() + 7 * 86400,
                "provider": call.key,
                **({"owner_scope": self.owner_scope} if self.owner_scope else {}),
            },
        ):
            raise RuntimeError("could not reserve callback receipt")
        call.callback_id = identifier
        call.notify_url = self.base_url + CALLBACK_PATH + token

    async def submitted(self, call, bid: str):
        key = self.key(call.callback_id, "submission")
        body = {"bid": bid}
        if not await self.store.claim_json(key, body) and await self.store.get_json(key) != body:
            raise ValueError("callback receipt already belongs to another bid")
        # Allows standalone callers to get(call, bid) with a fresh catalog spec.
        bid_hash = hashlib.sha256(bid.encode()).hexdigest()
        mapping = "/".join(
            x for x in (self.store.prefix, "video_callback_bids", bid_hash + ".json") if x
        )
        value = {"callback_id": call.callback_id}
        if (
            not await self.store.claim_json(mapping, value)
            and await self.store.get_json(mapping) != value
        ):
            raise RuntimeError("paid job accepted but callback lookup conflicts; do not resubmit")

    async def read(self, call, bid: str = ""):
        identifier = call.callback_id
        if not identifier and bid:
            bid_hash = hashlib.sha256(bid.encode()).hexdigest()
            key = "/".join(
                x for x in (self.store.prefix, "video_callback_bids", bid_hash + ".json") if x
            )
            mapping = await self.store.get_json(key)
            identifier = (mapping or {}).get("callback_id", "")
        if not identifier:
            raise ValueError("missing callback receipt; cannot query Veyra")
        result = await self.store.get_json(self.key(identifier, "result"))
        submission = await self.store.get_json(self.key(identifier, "submission"))
        if submission and bid and submission["bid"] != bid:
            raise ValueError("requested bid does not match callback receipt")
        known_bid = bid or (submission or {}).get("bid")
        if result and known_bid and result["bid"] != known_bid:
            raise ValueError("callback bid does not match submitted job")
        return result, submission

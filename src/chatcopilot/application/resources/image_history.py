"""Conversation-scoped references to admitted originals, never a second copy of the images."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from chatcopilot.contracts.agent import ResourceRef
from chatcopilot.contracts.authorization import Principal
from chatcopilot.core.image_content import SUPPORTED_IMAGE_MEDIA_TYPES
from chatcopilot.core.private_sqlite import PrivateDatabase

_SCHEMA = """
CREATE TABLE batches(event TEXT PRIMARY KEY, message TEXT, observed REAL NOT NULL, images TEXT NOT NULL);
CREATE UNIQUE INDEX image_message ON batches(message);
CREATE INDEX latest_image_batch ON batches(observed DESC)
"""


def image_history(workspace_root: Path, principal: Principal, *, reply: str | None, event_id: str,
                  message_id: str | None, observed: float, resources: tuple[ResourceRef, ...]) -> tuple[ResourceRef, ...]:
    conversation = principal.conversation
    key = json.dumps([principal.channel, principal.account_id, conversation.chat_kind,
                      conversation.chat_id, principal.user_id if conversation.chat_kind == "p2p" else None])
    namespace = hashlib.sha256(key.encode()).hexdigest()
    path = workspace_root / ".conversation-state" / "image-references" / namespace / "messages.db"
    images = [ref for ref in resources if ref.kind == "file" and ref.media_type in SUPPORTED_IMAGE_MEDIA_TYPES]
    if not images and not path.exists():
        return ()
    database = PrivateDatabase(path, _SCHEMA)
    with database.connect(write=bool(images)) as db:
        if reply is not None:
            row = db.execute("SELECT images FROM batches WHERE message=? AND event<>?", (reply, event_id)).fetchone()
        else:
            row = db.execute("SELECT images FROM batches WHERE event<>? AND observed<=? "
                             "ORDER BY observed DESC, rowid DESC LIMIT 1", (event_id, observed)).fetchone()
        if images:
            payload = json.dumps([{"name": ref.name, "path": ref.path, "media_type": ref.media_type,
                                   "size_bytes": ref.size_bytes, "sha256": ref.sha256} for ref in images])
            existing = db.execute("SELECT message,images FROM batches WHERE event=?", (event_id,)).fetchone()
            if existing is None:
                db.execute("INSERT INTO batches(event,message,observed,images) VALUES(?,?,?,?)",
                           (event_id, message_id, observed, payload))
            elif tuple(existing) != (message_id, payload):
                raise ValueError("Conflicting admitted image identity")
    return tuple(ResourceRef(**item, schema={"image_history": True}) for item in json.loads(row[0])) if row else ()

# Loaded into mempalace.mcp_server via exec (see __init__.py). Not a standalone module.
"""Fork receipt-managed MCP drawer and diary writes.

A caller that passes ``source_id`` gets the fork's receipt-owned write path: one logical
source per drawer, written under the managed palace write scope through
:class:`ManagedMcpMutationService`, with an auditable receipt for every add, update and
delete (a delete publishes a zero-output successor). Calls without ``source_id`` keep the
upstream behaviour (chunked logical drawers, content-addressed ids).

Making ``source_id`` mandatory again (the fork's previous contract) is an open owner
decision recorded in the upstream-merge PR.
"""

if __name__ != "mempalace.mcp_server":
    raise ImportError(f"{__name__} is an implementation fragment; import mempalace.mcp_server")

from functools import wraps as _wraps

from ..mcp_managed_writes import ManagedMcpMutationService, validate_source_id
from ..palace import MineAlreadyRunning, mine_palace_lock
from ..write_receipts import _collection_rows_for_ids, managed_write_scope


def _serialized_palace_mutation(handler):
    """Run ``handler`` inside the managed palace write scope (fork receipts)."""
    if getattr(handler, "_mempalace_serialized_mutation", False):
        return handler

    @_wraps(handler)
    def guarded(*args, **kwargs):
        try:
            with managed_write_scope(_config.palace_path, lock_factory=mine_palace_lock):
                return handler(*args, **kwargs)
        except MineAlreadyRunning as exc:
            return {"success": False, "busy": True, "error": str(exc)}

    guarded._mempalace_serialized_mutation = True
    return guarded


def _managed_mcp_mutations(col) -> ManagedMcpMutationService:
    """Return the private receipt-aware writer used by managed MCP row mutations."""
    closet_collection = None
    try:
        raw_closets = _get_client().get_collection("mempalace_closets")
        closet_collection = ChromaCollection(raw_closets)
    except Exception:  # noqa: BLE001 - no closets collection (or not Chroma): nothing to manage
        closet_collection = None
    return ManagedMcpMutationService(
        palace_path=_config.palace_path,
        drawer_collection=col,
        closet_collection=closet_collection,
        knowledge_graph=None,
        caller="mcp",
    )


def _source_name_hint(source_file: str = None) -> str:
    """Retain a useful source label without persisting an absolute path."""
    if not source_file:
        return ""
    value = str(source_file).strip()
    if not value:
        return ""
    return (Path(value).name or value)[:512]


def _wants_managed(source_id) -> bool:
    return source_id is not None and str(source_id) != ""


@_serialized_palace_mutation
def _managed_add_drawer(wing, room, content, source_file, added_by, source_id):
    global _metadata_cache
    try:
        wing = canonical_wing(wing, "wing")
        room = sanitize_name(room, "room")
        content = sanitize_content(content)
        source_id = validate_source_id(source_id)
        added_by = sanitize_name(added_by, "added_by")
    except ValueError as e:
        return {"success": False, "error": str(e)}

    col = _get_collection(create=True)
    if not col:
        return _collection_error_or_no_palace()
    try:
        service = _managed_mcp_mutations(col)
        drawer_id = service.drawer_id_for(source_id)
        source_name = _source_name_hint(source_file)
        _wal_log(
            "add_drawer",
            {
                "drawer_id": drawer_id,
                "wing": wing,
                "room": room,
                "added_by": added_by,
                "content_length": len(content),
                "content_preview": content[:200],
            },
        )
        metadata = {
            "wing": wing,
            "room": room,
            "chunk_index": 0,
            "added_by": added_by,
            "filed_at": datetime.now().isoformat(),
        }
        if source_name:
            metadata["source_name"] = source_name
        result = service.write_drawer(
            source_id=source_id,
            drawer_id=drawer_id,
            content=content,
            metadata=metadata,
        )
        _metadata_cache = None
        logger.info(f"Filed drawer: {drawer_id} → {wing}/{room}")
        return {
            "success": True,
            "reason": "already_exists" if result.unchanged else "written",
            "drawer_id": drawer_id,
            "source_id": source_id,
            "receipt_id": result.receipt_id,
            "wing": wing,
            "room": room,
        }
    except Exception as e:
        return {"success": False, "error": str(e)}


@_serialized_palace_mutation
def _managed_delete_drawer(drawer_id, source_id):
    global _metadata_cache
    try:
        source_id = validate_source_id(source_id)
    except ValueError as e:
        return {"success": False, "error": str(e)}
    col = _get_collection()
    if not col:
        return _collection_error_or_no_palace()
    try:
        service = _managed_mcp_mutations(col)
        _wal_log("delete_drawer", {"drawer_id": drawer_id})
        result = service.delete_drawer(source_id=source_id, drawer_id=drawer_id)
        _metadata_cache = None
        logger.info(f"Deleted drawer: {drawer_id}")
        return {
            "success": True,
            "reason": "already_deleted" if result.unchanged else "deleted",
            "drawer_id": drawer_id,
            "source_id": source_id,
            "receipt_id": result.receipt_id,
        }
    except Exception as e:
        return {"success": False, "error": str(e)}


@_serialized_palace_mutation
def _managed_update_drawer(drawer_id, content, wing, room, source_id):
    global _metadata_cache
    if content is None and wing is None and room is None:
        return {"success": True, "drawer_id": drawer_id, "noop": True}

    try:
        source_id = validate_source_id(source_id)
    except ValueError as e:
        return {"success": False, "error": str(e)}

    col = _get_collection()
    if not col:
        return _collection_error_or_no_palace()
    try:
        service = _managed_mcp_mutations(col)
        old_doc, old_meta, old_embedding = service.require_owned_drawer(
            source_id=source_id,
            drawer_id=drawer_id,
        )
        new_doc = old_doc
        if content is not None:
            try:
                new_doc = sanitize_content(content)
            except ValueError as e:
                return {"success": False, "error": str(e)}
        new_meta = {
            key: value
            for key, value in old_meta.items()
            if not key.startswith("write_") and key != "source_file"
        }
        try:
            if wing is not None:
                new_meta["wing"] = canonical_wing(wing, "wing")
            if room is not None:
                new_meta["room"] = sanitize_name(room, "room")
        except ValueError as e:
            return {"success": False, "error": str(e)}

        _wal_log(
            "update_drawer",
            {
                "drawer_id": drawer_id,
                "old_wing": old_meta.get("wing", ""),
                "old_room": old_meta.get("room", ""),
                "new_wing": new_meta.get("wing", ""),
                "new_room": new_meta.get("room", ""),
                "content_changed": content is not None,
                "content_preview": new_doc[:200] if content is not None else None,
            },
        )
        new_meta["updated_at"] = datetime.now().isoformat()
        result = service.write_drawer(
            source_id=source_id,
            drawer_id=drawer_id,
            content=new_doc,
            metadata=new_meta,
            embedding=old_embedding if new_doc == old_doc else None,
        )
        _metadata_cache = None
        logger.info(f"Updated drawer: {drawer_id}")
        return {
            "success": True,
            "drawer_id": drawer_id,
            "source_id": source_id,
            "receipt_id": result.receipt_id,
            "reason": "unchanged" if result.unchanged else "updated",
            "wing": new_meta.get("wing", ""),
            "room": new_meta.get("room", ""),
        }
    except Exception as e:
        return {"success": False, "error": str(e)}


@_serialized_palace_mutation
def _managed_diary_write(agent_name, entry, topic, wing, source_id):
    try:
        agent_name = sanitize_name(agent_name, "agent_name").lower()
        entry = sanitize_content(entry)
        topic = sanitize_name(topic, "topic")
        if wing:
            wing = canonical_wing(wing, "wing")
        else:
            wing = f"wing_{normalize_wing_name(agent_name) or agent_name}"
        source_id = validate_source_id(source_id)
    except ValueError as e:
        return {"success": False, "error": str(e)}

    room = "diary"
    col = _get_collection(create=True)
    if not col:
        return _collection_error_or_no_palace()
    try:
        now = datetime.now()
        service = _managed_mcp_mutations(col)
        entry_id = service.diary_entry_id_for(source_id=source_id, agent=agent_name, wing=wing)
        _wal_log(
            "diary_write",
            {
                "agent_name": agent_name,
                "topic": topic,
                "entry_id": entry_id,
                "entry_preview": entry[:200],
            },
        )
        metadata = {
            "wing": wing,
            "room": room,
            "hall": "hall_diary",
            "topic": topic,
            "type": "diary_entry",
            "agent": agent_name,
            "filed_at": now.isoformat(),
            "date": now.strftime("%Y-%m-%d"),
        }
        result = service.write_diary_entry(
            source_id=source_id,
            agent=agent_name,
            wing=wing,
            entry_id=entry_id,
            entry=entry,
            metadata=metadata,
        )
        readback = _collection_rows_for_ids(col, [entry_id])
        stored_timestamp = readback[entry_id][1].get("filed_at", now.isoformat())
        logger.info(f"Diary entry: {entry_id} → {wing}/diary/{topic}")
        return {
            "success": True,
            "reason": "already_exists" if result.unchanged else "written",
            "entry_id": entry_id,
            "source_id": source_id,
            "receipt_id": result.receipt_id,
            "agent": agent_name,
            "topic": topic,
            "timestamp": stored_timestamp,
        }
    except Exception as e:
        return {"success": False, "error": str(e)}


_unmanaged_tool_add_drawer = tool_add_drawer
_unmanaged_tool_delete_drawer = tool_delete_drawer
_unmanaged_tool_update_drawer = tool_update_drawer
_unmanaged_tool_diary_write = tool_diary_write


def tool_add_drawer(
    wing: str,
    room: str,
    content: str,
    source_file: str = None,
    added_by: str = "mcp",
    source_id: str = None,
):
    """File verbatim content; with ``source_id`` as one receipt-owned logical source."""
    if _wants_managed(source_id):
        return _managed_add_drawer(wing, room, content, source_file, added_by, source_id)
    return _unmanaged_tool_add_drawer(wing, room, content, source_file, added_by)


def tool_delete_drawer(drawer_id: str, source_id: str = None):
    """Delete a drawer; with ``source_id`` publish an auditable zero-output receipt."""
    if _wants_managed(source_id):
        return _managed_delete_drawer(drawer_id, source_id)
    return _unmanaged_tool_delete_drawer(drawer_id)


def tool_update_drawer(
    drawer_id: str,
    content: str = None,
    wing: str = None,
    room: str = None,
    source_id: str = None,
):
    """Update a drawer; with ``source_id`` supersede the receipt-owned drawer."""
    if _wants_managed(source_id):
        return _managed_update_drawer(drawer_id, content, wing, room, source_id)
    return _unmanaged_tool_update_drawer(drawer_id, content, wing, room)


def tool_diary_write(
    agent_name: str,
    entry: str,
    topic: str = "general",
    wing: str = "",
    source_id: str = "",
):
    """Write a diary entry; ``source_id`` makes it a retry-idempotent receipt-owned entry."""
    if _wants_managed(source_id):
        return _managed_diary_write(agent_name, entry, topic, wing, source_id)
    return _unmanaged_tool_diary_write(agent_name, entry, topic, wing)

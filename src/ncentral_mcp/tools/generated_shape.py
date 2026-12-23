"""Paging rules for the generated read tools: a bounded page size and a clear way to the next page."""
import json
import re
from typing import Any

from . import generated as _g

MAX_PAGE_SIZE = 50


async def guard(op: dict, kw: dict, client: Any) -> str | None:
    size, number = kw.get("page_size"), kw.get("page_number")
    if size is not None and not 1 <= size <= MAX_PAGE_SIZE:
        return _g.error_envelope("invalid_argument", f"page_size must be between 1 and {MAX_PAGE_SIZE}; use page_number to read further pages.")
    if number is not None and number < 1:
        return _g.error_envelope("invalid_argument", "page_number starts at 1.")
    return None


_NAME_KEYS = frozenset(("propertyname", "property_name", "key", "property", "name", "label", "fieldname", "field_name", "displayname"))
_VALUE_KEYS = frozenset(("value", "values", "display", "old_value", "new_value", "oldvalue", "newvalue", "data", "content", "text"))


def _norm(v: str) -> str:
    return re.sub(r"[\s-]+", "_", re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", v.strip()))


def hide_pairs(o: Any) -> Any:
    """Name/value pairs: when the name (propertyName, key, property, name, ...) is a withheld kind, drop the value."""
    if isinstance(o, list):
        return [hide_pairs(v) for v in o]
    if not isinstance(o, dict):
        return o
    hide = any(str(k).lower() in _NAME_KEYS and isinstance(v, str) and _g.DROP_PATTERN.search(_norm(v)) for k, v in o.items())
    return {k: hide_pairs(v) for k, v in o.items() if not (hide and str(k).lower() in _VALUE_KEYS)}


def _is_truncated(text: str) -> bool:
    try:
        parsed = json.loads(text)
    except ValueError:
        return False
    return isinstance(parsed, dict) and parsed.get("truncated") is True and "partial" in parsed


def _rest_hint(items: list, page: int) -> str:
    """Where the items beyond the first MAX_ITEMS of a page can be read with page_size=50."""
    start = (page - 1) * len(items) + _g.MAX_ITEMS  # zero-based index of the first item that was cut
    return (f"{len(items) - _g.MAX_ITEMS} more records on this page are not shown; read them with page_size={MAX_PAGE_SIZE} "
            f"and page_number={start // MAX_PAGE_SIZE + 1} (the first records of that page may repeat).")


# Custom property defaults carry their value under plain "value" keys: withheld like every custom property value.
_PROPERTY_VALUE_OPS = frozenset(("ncentral_get_device_custom_property_default", "ncentral_get_org_custom_property_default"))


def _drop_value(o: Any) -> Any:
    if isinstance(o, list):
        return [_drop_value(v) for v in o]
    if isinstance(o, dict):
        return {k: _drop_value(v) for k, v in o.items() if str(k).lower() != "value"}
    return o


def shape(op: dict, kw: dict, data: Any) -> str | None:
    """Summarise a {data: [...]} page and say how to get the rest; other answers are filtered and cut with guidance."""
    if op["name"] in _g.SECRET_TOOLS:
        return None  # the answer is the secret: render() returns it whole
    data = hide_pairs(data)
    if op["name"] in _PROPERTY_VALUE_OPS:
        data = _drop_value(data)
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        if isinstance(data, list) and len(data) > _g.MAX_ITEMS:
            return json.dumps({"rest": f"{len(data) - _g.MAX_ITEMS} more records are not shown and this answer has no paging to read them.",
                               "items": json.loads(_g.render(data[:_g.MAX_ITEMS]))}, ensure_ascii=False)
        text = _g.render(data)
        if _is_truncated(text):
            return json.dumps({"truncated": True, "note": "Answer too large for one answer; it has no paging to read the rest. "
                               "Use a more specific tool or ask for one record at a time."}, ensure_ascii=False)
        return text
    body = {k: v for k, v in data.items() if k != "_links"}
    links = data.get("_links") if isinstance(data.get("_links"), dict) else {}
    page = body.get("pageNumber") if isinstance(body.get("pageNumber"), int) else kw.get("page_number") or 1
    pages = body.get("totalPages") if isinstance(body.get("totalPages"), int) else None
    more = page < pages if pages is not None else bool(links.get("nextPage"))
    items = body["data"]
    summary: dict[str, Any] = {"count": len(items), "page": page, "has_more": more}
    if isinstance(body.get("totalItems"), int):
        summary["total"] = body["totalItems"]
    if pages is not None:
        summary["total_pages"] = pages
    if more:
        summary["next_page"] = f"call again with page_number={page + 1} (same page_size)"
    if len(items) > _g.MAX_ITEMS:
        summary["rest"] = _rest_hint(items, page)
    text = _g.render({"summary": summary, **body})
    if _is_truncated(text):
        return json.dumps({"truncated": True, "note": "Page too large for one answer; call again with a smaller page_size (and the same page_number).",
                           "summary": summary}, ensure_ascii=False)
    return text

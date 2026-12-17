"""Turn whatever an MCP server returns into plain rows.

Every SQL MCP server answers in its own shape. The ones AgentAct has been run against:

- bundled ads_sql:   structured {"result": {"rows": [{...}]}}
- DBHub 2.x:         text {"success": true, "data": {"statements": [{"rows": [{...}], "count": n}]}}
- ClickHouse:        structured {"result": "<json>"} / text {"columns": [...], "rows": [[...]]}
- MotherDuck/DuckDB: text {"success": true, "columns": [...], "columnTypes": [...], "rows": [[...]]}
- Google Toolbox:    one text item per row, each a JSON object
- Supabase:          text with the JSON array inside <untrusted-data-...> boundaries

Numbers often arrive as strings (Postgres numeric/bigint through node-pg, ClickHouse
and DuckDB decimals), so numeric strings are turned back into numbers, except ones
that look like identifiers (leading zeros, 16+ digits).
"""
from __future__ import annotations

import json
import re
from typing import Any

from . import SourceError

_UNTRUSTED = re.compile(r"<untrusted-data-[^>]*>(.*?)</untrusted-data-[^>]*>", re.S)
_NUMBER = re.compile(r"^-?(?:0|[1-9]\d{0,14})(?:\.\d+)?(?:[eE][-+]?\d{1,3})?$")
_NUMERIC_TYPES = re.compile(r"(?i)^(?:nullable\()?(?:decimal|numeric|number|money|u?int|bigint|hugeint|"
                            r"smallint|tinyint|integer|float|double|real|int\d+|uint\d+|float\d+|decimal\d+)")


def _content_texts(result) -> list[str]:
    return [getattr(c, "text", "") for c in (getattr(result, "content", None) or [])
            if getattr(c, "type", "text") == "text"]


def _loads(text: str) -> Any:
    """JSON from a tool's text: plain, JSON-encoded twice, or embedded in prose."""
    text = (text or "").strip()
    for _ in range(2):
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            break
        if not isinstance(data, str):
            return data
        text = data.strip()
    m = _UNTRUSTED.search(text)
    if m:
        try:
            return json.loads(m.group(1).strip())
        except json.JSONDecodeError:
            pass
    dec = json.JSONDecoder()
    for i, ch in enumerate(text):
        if ch in "[{":
            try:
                return dec.raw_decode(text, i)[0]
            except json.JSONDecodeError:
                continue
    return {"text": text}


def payload(result) -> Any:
    """The JSON a tool returned (dict, list or {"text": ...}); raises SourceError on a tool error."""
    texts = _content_texts(result)
    if getattr(result, "is_error", False) or getattr(result, "isError", False):
        raw = " ".join(texts)
        data = _loads(raw)
        msg = (data.get("error") or data.get("message") or raw) if isinstance(data, dict) else raw
        raise SourceError("MCP tool error: " + str(msg)[:300])
    structured = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
    if structured is not None:
        data = structured.get("result", structured) if isinstance(structured, dict) and len(structured) == 1 else structured
        return _loads(data) if isinstance(data, str) else data
    if len(texts) > 1:  # Google Toolbox: one JSON object per row
        parts = [_loads(t) for t in texts]
        if all(isinstance(p, dict) and "text" not in p for p in parts):
            return parts
    return _loads("".join(texts))


def truncated(data: Any) -> bool:
    """Did the server say it cut the result short (MotherDuck: "truncated"; others: has_more)?"""
    for _ in range(4):
        if not isinstance(data, dict):
            return False
        if any(data.get(k) for k in ("truncated", "has_more", "hasMore", "is_truncated")):
            return True
        data = data.get("data") if isinstance(data.get("data"), dict) else data.get("result")
    return False


def _names(cols) -> list[str]:
    return [c if isinstance(c, str) else (c.get("name") or c.get("column") or "") for c in cols]


def _types(data: dict) -> list[str] | None:
    types = data.get("columnTypes") or data.get("column_types") or data.get("types")
    if types:
        return [str(t) for t in types]
    cols = data.get("columns") or data.get("meta") or []
    if cols and all(isinstance(c, dict) and "type" in c for c in cols):
        return [str(c["type"]) for c in cols]
    return None


def _zip(cols: list[str], rows: list) -> list[dict]:
    if rows and not all(isinstance(r, (list, tuple)) and len(r) == len(cols) for r in rows):
        raise SourceError("MCP rows do not match their column list")
    return [dict(zip(cols, r)) for r in rows]


def _coerce(rows: list[dict], numeric_cols: set[str] | None) -> list[dict]:
    def conv(k, v):
        if isinstance(v, str) and (numeric_cols is None or k in numeric_cols) and _NUMBER.match(v):
            f = float(v)
            return int(f) if f.is_integer() and "." not in v and "e" not in v.lower() else f
        return v
    return [{k: conv(k, v) for k, v in r.items()} for r in rows]


def rows(data: Any) -> list[dict]:
    """Rows (list of dicts) from a payload, whatever the server's shape."""
    numeric: set[str] | None = None
    for _ in range(6):  # unwrap envelopes: data / result / results / statements
        if isinstance(data, dict):
            if data.get("success") is False or (data.get("error") and not data.get("rows")):
                raise SourceError("MCP tool error: " + str(data.get("error") or data)[:300])
            if isinstance(data.get("statements"), list) and data["statements"]:
                data = data["statements"][-1]
                continue
            body = data.get("rows") if "rows" in data else (
                data.get("data") if isinstance(data.get("data"), list) else None)
            if body is not None:
                types = _types(data)
                cols = _names(data.get("columns") or data.get("column_names") or data.get("meta")
                              or data.get("fields") or [])
                if types and cols:
                    numeric = {c for c, t in zip(cols, types) if _NUMERIC_TYPES.match(t)}
                if body and isinstance(body[0], (list, tuple)):
                    if not cols:
                        raise SourceError("MCP returned rows without column names")
                    body = _zip(cols, body)
                data = body
                continue
            for key in ("data", "result", "results"):
                if key in data and isinstance(data[key], (dict, list, str)):
                    data = _loads(data[key]) if isinstance(data[key], str) else data[key]
                    break
            else:
                if "text" in data and len(data) == 1:
                    if not str(data["text"]).strip() or str(data["text"]).strip() == "null":
                        return []  # no content: no rows
                    raise SourceError("MCP tool returned text, not rows: " + str(data["text"])[:200])
                if data and not any(isinstance(v, (dict, list)) for v in data.values()):
                    return _coerce([data], numeric)  # Toolbox sends a single row as one object
                raise SourceError(f"MCP tool returned an object without rows (keys: {', '.join(list(data)[:8])})")
            continue
        if isinstance(data, list):
            if not data:
                return []
            if all(isinstance(r, dict) for r in data):
                return _coerce(data, numeric)
            raise SourceError("MCP returned a list that is not rows")
        break
    raise SourceError(f"MCP tool returned {type(data).__name__}, expected rows")

#!/usr/bin/env python3
"""Local storage for api-testing-agent. Stdlib only.

File under <appdir>/data/:
  tests.json — saved API test runs, newest last; capped at 100.
Entry: {"id","created","title","meta","result"}
Nothing is uploaded anywhere. Delete any entry any time.
Only the computed result is stored — auth credentials are
NEVER saved (the live run uses them in memory only).
"""
import json
import os
import time
import uuid

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
FILE = os.path.join(DATA, "tests.json")
MAX_ITEMS = 100


def _load():
    try:
        with open(FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def _save(items):
    os.makedirs(DATA, exist_ok=True)
    tmp = FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=1)
    os.replace(tmp, FILE)


def save_doc(result, meta=None):
    items = _load()
    meta = meta if isinstance(meta, dict) else {}
    score = (result or {}).get("score", 0)
    entry = {
        "id": uuid.uuid4().hex[:10],
        "created": int(time.time()),
        "title": "API test — %s — %s/100"
        % ((result or {}).get("base_url") or "unknown", score),
        "meta": {k: str(v)[:500] for k, v in meta.items()},
        "result": result if isinstance(result, dict) else {},
    }
    items.append(entry)
    while len(items) > MAX_ITEMS:
        items.pop(0)
    _save(items)
    return entry


def list_docs():
    out = []
    for e in sorted(_load(), key=lambda x: -x.get("created", 0)):
        r = e.get("result") or {}
        out.append({
            "id": e["id"],
            "created": e.get("created", 0),
            "title": e.get("title", ""),
            "score": r.get("score", 0),
            "llm_used": bool(r.get("llm_used")),
        })
    return out


def get_doc(entry_id):
    for e in _load():
        if e.get("id") == entry_id:
            return e
    return None


def delete_doc(entry_id):
    items = _load()
    kept = [e for e in items if e.get("id") != entry_id]
    if len(kept) == len(items):
        return False
    _save(kept)
    return True

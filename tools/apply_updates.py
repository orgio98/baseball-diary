"""Put updated documents into data.json.

Used by tools/update.py (apply_docs), and on its own from the command line:
  python3 -I tools/apply_updates.py UPDATES_DIR data.json

UPDATES_DIR holds one JSON file per document:
  games/<docId>.json      a whole game document  (e.g. games/20270402-HH-LG-1.json)
  season/<docId>.json     a whole season document (e.g. season/2027-bat1.json)
  league/standings.json   the whole standings document
Each document replaces the one with the same id in data.json. Nothing else changes,
except the top-level "updatedAt", which the page uses to notice new data.
"""
import json
import os
import sys
from datetime import datetime, timezone

COLLECTIONS = ("games", "season", "league")


class BadDoc(ValueError):
    pass


def check(col, doc_id, doc):
    if not isinstance(doc, dict):
        raise BadDoc(f"{col}/{doc_id}: not a JSON object")
    if col == "games":
        for key in ("date", "away", "home", "status"):
            if not doc.get(key):
                raise BadDoc(f"games/{doc_id}: missing {key}")
        if doc["status"] not in ("final", "canceled", "scheduled"):
            raise BadDoc(f"games/{doc_id}: unknown status {doc['status']!r}")
    elif col == "season":
        if doc.get("kind") in ("bat", "pit") and not isinstance(doc.get("rows"), list):
            raise BadDoc(f"season/{doc_id}: rows must be a list")
    elif col == "league":
        if doc_id == "standings" and not isinstance(doc.get("rows"), list):
            raise BadDoc("league/standings: rows must be a list")


def apply_docs(data, docs):
    """docs = {"games": {id: doc}, "season": {...}, "league": {...}}. Changes data in place.
    Returns counts of documents that actually changed."""
    for col in COLLECTIONS:
        data.setdefault(col, {})
    counts = {"games_added": 0, "games_updated": 0, "season": 0, "league": 0}
    for col in COLLECTIONS:
        for doc_id, doc in (docs.get(col) or {}).items():
            check(col, doc_id, doc)
            if data[col].get(doc_id) == doc:
                continue
            if col == "games":
                counts["games_updated" if doc_id in data["games"] else "games_added"] += 1
            else:
                counts[col] += 1
            data[col][doc_id] = doc
    if any(counts.values()):
        data["updatedAt"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return counts


def main():
    if len(sys.argv) != 3:
        sys.exit("usage: apply_updates.py UPDATES_DIR data.json")
    updates, target = sys.argv[1], sys.argv[2]
    with open(target, encoding="utf-8") as f:
        data = json.load(f)
    docs = {}
    for col in COLLECTIONS:
        folder = os.path.join(updates, col)
        if not os.path.isdir(folder):
            continue
        for name in sorted(os.listdir(folder)):
            if not name.endswith(".json"):
                continue
            with open(os.path.join(folder, name), encoding="utf-8") as f:
                try:
                    docs.setdefault(col, {})[name[:-5]] = json.load(f)
                except json.JSONDecodeError as e:
                    sys.exit(f"apply_updates: {col}/{name}: invalid JSON ({e})")
    try:
        counts = apply_docs(data, docs)
    except BadDoc as e:
        sys.exit(f"apply_updates: {e}")
    if not any(counts.values()):
        print("no updates")
        return
    tmp = target + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.replace(tmp, target)
    print(" ".join(f"{k}={v}" for k, v in counts.items()), "games_total=" + str(len(data["games"])))


if __name__ == "__main__":
    main()

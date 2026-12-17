"""Read-only operator report. Do not print messages, memory bodies or identifiers."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import sqlite3
from time import time


def report(db, since):
    groups = defaultdict(list)
    for row in db.execute("SELECT data FROM v04_recall WHERE json_extract(data,'$.at')>=?", (since,)):
        record = json.loads(row[0])
        if not record.get("pending"):
            groups[record["policy"]].append(record)
    for policy, rows in groups.items():
        pairs = [row for row in rows if row["shadow"] is not None and not row["error"]]
        short = [r for r in rows if r["chars"] < 4]
        elapsed = sorted(r["ms"] for r in rows)
        yield dict(policy=policy, requests=len(rows), errors=sum(bool(r["error"]) for r in rows),
                   formalHits=sum(bool(r["formal"]) for r in rows), short=len(short),
                   shortHits=sum(bool(r["formal"]) for r in short), comparisons=len(pairs),
                   disagreements=sum(r["formal"] != r["shadow"] for r in pairs),
                   suppressed=sum(any(c["reason"]=="recent" for c in r["candidates"]) for r in rows),
                   p95ms=elapsed[int(.95*(len(elapsed)-1))])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--days", type=int, default=14)
    args = parser.parse_args()
    with sqlite3.connect(args.database.resolve(strict=True).as_uri()+"?mode=ro", uri=True) as db:
        print(json.dumps(list(report(db, time()-args.days*86400)),indent=2))

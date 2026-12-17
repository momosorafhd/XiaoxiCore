"""Private memory policy. Only explicit feedback changes future retention."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import math
import os
from threading import BoundedSemaphore
from time import monotonic

from xixi_core.library_v04 import LocalOnnxEncoder
from .query_worker import QueryWorker


def rank(score, days, tier, starred, less):
    decay = 1 / (1 + max(0, days) / (365 if tier == "long" else 90))
    admission = score * (.55 + .45 * decay)
    return decay, admission, admission * (1.15 if starred else 1) * (.85 if less else 1)


def _brief(summary, body, limit=60):
    text = " ".join((summary or "").split())
    if text:
        return text
    text = " ".join((body or "").split())
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


class Recall:
    def __init__(self, backend, zone, options):
        self.db, self.zone, self.options = backend, zone, options
        self.pool = ThreadPoolExecutor(1, "memory-query")
        self.slot = BoundedSemaphore(1)
        self.worker = (QueryWorker(backend.encoder) if os.name == "posix" and
                       isinstance(getattr(backend, "encoder", None), LocalOnnxEncoder) else None)

    def close(self):
        self.pool.shutdown(wait=True, cancel_futures=True)
        if self.worker:
            self.worker.close()

    def _candidates(self, query):
        q = self.db._checked_vector(self.worker.encode(query)) if self.worker else self.db._encode_query(query)
        norm = math.hypot(*q)
        best = {}
        rows = self.db.store.all("""SELECT i.id,i.version,i.tier,i.starred,i.lessRecall,
            i.created,i.reinforcedAt,v.vector FROM v04_items i JOIN v04_vectors v
            ON i.id=v.item_id AND i.version=v.version
            WHERE i.status='active' AND i.category!='资料' AND v.encoder=?""", (self.db.encoder_id,))
        for row in rows:
            vector = json.loads(row.pop("vector"))
            denom = norm * math.hypot(*vector)
            if not denom:
                continue
            score = sum(x*y for x,y in zip(q, vector, strict=True)) / denom
            key = row["id"]
            if score > best.get(key, {}).get("S", -1):
                best[key] = dict(row, S=score)
        return sorted(best.values(), key=lambda r: (-r["S"], r["id"]))

    def recall(self, query, session, message, *, pending=None):
        if not self.options.get("recall", True) or not query.strip() or self.db.encoder is None:
            return ""
        start = monotonic()
        if not self.slot.acquire(False):
            return ""
        future = self.pool.submit(self._candidates, query[:2000])
        future.add_done_callback(lambda _: self.slot.release())
        try:
            candidates = future.result(timeout=1.5)
        except Exception as exc:
            self.audit(session, start, message, query, [], [], [], type(exc).__name__, pending=pending)
            return ""
        store, now = self.db.store, self.db.clock()
        recent = store.all("SELECT data FROM v04_recall WHERE session=? AND json_extract(data,'$.pending') IS NULL ORDER BY seq DESC LIMIT 8", (session,))
        seen = {tuple(key) for row in recent for key in json.loads(row["data"])["formal"]}
        formal, shadow, lines = [], [], []
        for r in candidates:
            age = (now - (r["reinforcedAt"] if r["reinforcedAt"] is not None else r["created"])) / 86400
            r["D"], r["Q"], r["R"] = rank(r["S"], age, r["tier"], r["starred"], r["lessRecall"])
        for r in sorted(candidates, key=lambda x: -x["R"]):
            key = (r["id"], r["version"])
            if key in seen:
                r["reason"] = "recent"
                continue
            if r["S"] >= .50 and len(shadow) < 2 and self.options.get("shadow", True):
                shadow.append(key)
            if r["Q"] < .50 or len(formal) == 2:
                r["reason"] = "threshold" if r["Q"] < .50 else "limit"
                continue
            item = store.one("""SELECT eventTime,created,summary,body
                FROM v04_items WHERE id=? AND version=? AND status='active'""", key)
            if not item:
                r["reason"] = "changed"
                continue
            when = item["eventTime"] or "记于" + datetime.fromtimestamp(item["created"], self.zone).date().isoformat()
            lines.append(f"- {when}｜相关度 {r['Q']:.2f}｜{_brief(item['summary'], item['body'])}")
            formal.append(key)
            r["reason"] = "selected"
        self.audit(session, start, message, query, candidates[:32] + [r for r in candidates[32:] if r["reason"]=="selected" or (r["id"], r["version"]) in shadow], formal, shadow, pending=pending)
        return "【相关记忆】\n" + "\n".join(lines) if lines else ""

    def review_references(self, session):
        """Only show feedback targets during silent review, never shadow candidates."""
        store = self.db.store
        recent = store.all("SELECT data FROM v04_recall WHERE session=? AND json_extract(data,'$.pending') IS NULL ORDER BY seq DESC LIMIT 8", (session,))
        lines, seen = [], set()
        for row in recent:
            for key, version in json.loads(row["data"])["formal"]:
                if key in seen:
                    continue
                seen.add(key)
                item = store.one("""SELECT summary,body
                    FROM v04_items WHERE id=? AND version=? AND status='active'""", (key, version))
                if item:
                    lines.append(f"- {key}｜{_brief(item['summary'], item['body'])}")
        return "【近期相关记忆，仅供反馈定位】\n" + "\n".join(lines) if lines else ""

    def audit(self, session, start, message, query, rows, formal, shadow, error=None, *, pending=None):
        data = dict(policy="hyperbolic-90-365-v1", at=self.db.clock(), message=message, chars=len(query),
                    ms=round((monotonic()-start)*1000), candidates=rows, formal=formal,
                    shadow=shadow if self.options.get("shadow", True) else None, error=error)
        if pending:
            data["pending"] = pending
        with self.db.store.tx() as store:
            seq = store.execute("INSERT INTO v04_recall(session,data) VALUES(?,?)",
                                (session, json.dumps(data, ensure_ascii=False))).lastrowid
            store.execute("DELETE FROM v04_recall WHERE seq<=?", (seq-5000,))

    def settle_steer(self, ticket, accepted):
        with self.db.store.tx() as store:
            store.execute("""UPDATE v04_recall
                SET data=json_remove(data,'$.pending')
                WHERE json_extract(data,'$.pending')=?""" if accepted else
                """UPDATE v04_recall SET data=json_set(data,'$.pending','not_delivered')
                WHERE json_extract(data,'$.pending')=?""", (ticket,))

    def feedback(self, args, request):
        key, action = args["itemId"], args["action"]
        if action not in ("useful", "less", "normal"):
            raise ValueError("反馈仅接受 useful / less / normal")
        with self.db.store.tx() as store:
            prior, digest = self.db._prior(request, {"feedback": args})
            if prior is not None:
                return prior
            row = self.db.read(key)["item"]
            if row["status"] != "active":
                raise ValueError("只能反馈活跃条目")
            if action == "useful":
                now = self.db.clock()
                day = datetime.fromtimestamp(now, self.zone).date().isoformat()
                store.execute("INSERT OR IGNORE INTO v04_use(item,day,stamp) VALUES(?,?,?)", (key, day, now))
            elif row["lessRecall"] != (action == "less"):
                self._change(row, {"lessRecall": action == "less"}, request+":metadata")
            return self.db._receipt(request, digest, dict(itemId=key, action=action))

    def _change(self, row, values, request):
        payload = {k:row[k] for k in ("id","category","title","body","summary","aliases","tags","sourceRefs")}
        self.db._save_item(dict(payload, expectedVersion=row["version"]), request, reinforcement=values)

    def reinforce(self):
        if not self.options.get("reinforce", True):
            return
        with self.db.store.tx() as store:
            for use in store.all("""SELECT item,max(stamp) AS stamp,max(day) AS day,
                    julianday(max(day))-julianday(min(day)) AS span
                    FROM v04_use GROUP BY item HAVING min(applied)=0"""):
                key = use["item"]
                row = self.db.read(key)["item"]
                if row["status"] == "active":
                    self._change(row, dict(reinforcedAt=use["stamp"], tier="long" if use["span"] >= 7 else row["tier"]),
                                 "reinforce:"+key+":"+use["day"])
                store.execute("UPDATE v04_use SET applied=1 WHERE item=?", (key,))

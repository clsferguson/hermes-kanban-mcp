"""Synthetic storage comparison; no live Hermes data or networking."""
import json
import sqlite3
import tempfile
import time
from pathlib import Path

from hermes_kanban_mcp.events.envelope import make_envelope
from hermes_kanban_mcp.events.filters import SubscriptionScope
from hermes_kanban_mcp.events.store import SubscriberStore

N=100
BATCH=10
def row(i):
    return make_envelope("fixture", {"id": i, "kind": "completed",
                                     "task_id":f"t_fixture_{i}", "run_id": i,
                                     "created_at":1700000000+i})

def test_json(base, grants, batched=False):
    path=base/"events.json"
    store=SubscriberStore(str(path))
    subs=[store.upsert(principal=f"fixture-{i}", delivery="webhook",
                       callback_url=f"https://fixture.invalid/{i}",
                       scope=SubscriptionScope(boards=("fixture",),
                                               event_types=("kanban.task.completed",))) for i in range(grants)]
    t=time.perf_counter()
    for start in range(1,N+1,BATCH):
        store.begin_batch()
        for i in range(start,min(start+BATCH,N+1)):
            ev=row(i)
            store.record_board_event("fixture",ev)
            for sub in subs:
                store.enqueue(sub.id,ev)
        store.record_batch_cursor("fixture", min(start+BATCH-1,N))
        store.end_batch()
    ingest=time.perf_counter()-t
    t=time.perf_counter()
    for sub in subs:
        for item in store.pending(sub.id):
            ev=item["envelope"]
            if batched:
                store.begin_batch()
            store.note_delivery(sub.id,"delivered",200)
            store.mark_delivered(sub.id,ev["eventId"],200,acknowledged_cursor=ev["data"]["cursor"])
            store.audit(sub.id,ev["eventId"],"delivered",200,1)
            if batched:
                store.end_batch()
    ack=time.perf_counter()-t
    reopened=SubscriberStore(str(path))
    assert reopened.board_cursor("fixture")==N
    assert all(reopened.outbox_pending_count(s.id)==0 for s in subs)
    return {"ingest_s":round(ingest,4),"ack_s":round(ack,4),"final_bytes":path.stat().st_size}

def test_sqlite(base, grants):
    # A deliberately small transactional workload analogue, NOT a replacement
    # for grant verification, recovery semantics, outbox quotas, reset history.
    path=base/"prototype.sqlite3"
    db=sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=FULL")
    db.executescript("""
    CREATE TABLE events(id INTEGER PRIMARY KEY, envelope TEXT);
    CREATE TABLE board(id INTEGER PRIMARY KEY, cursor INTEGER);
    CREATE TABLE grant_state(id INTEGER PRIMARY KEY, last_cursor INTEGER);
    CREATE TABLE outbox(grant_id INTEGER, event_id INTEGER, PRIMARY KEY(grant_id,event_id));
    CREATE TABLE delivered(grant_id INTEGER,event_id INTEGER, PRIMARY KEY(grant_id,event_id));
    CREATE TABLE audit(grant_id INTEGER,event_id INTEGER,outcome TEXT);
    """)
    with db:
        db.execute("INSERT INTO board VALUES(1,0)")
        db.executemany("INSERT INTO grant_state VALUES(?,NULL)", ((i,) for i in range(grants)))
    t=time.perf_counter()
    for start in range(1,N+1,BATCH):
        with db:
            for i in range(start,min(start+BATCH,N+1)):
                db.execute("INSERT INTO events VALUES(?,?)",(i,json.dumps(row(i))))
                db.executemany("INSERT INTO outbox VALUES(?,?)",((g,i) for g in range(grants)))
            db.execute("UPDATE board SET cursor=? WHERE id=1",(min(start+BATCH-1,N),))
    ingest=time.perf_counter()-t
    t=time.perf_counter()
    for g in range(grants):
        for i in range(1,N+1):
            with db:
                db.execute("DELETE FROM outbox WHERE grant_id=? AND event_id=?",(g,i))
                db.execute("INSERT INTO delivered VALUES(?,?)",(g,i))
                db.execute("UPDATE grant_state SET last_cursor=? WHERE id=?",(i,g))
                db.execute("INSERT INTO audit VALUES(?,?,'delivered')",(g,i))
    ack=time.perf_counter()-t
    db.close()
    db=sqlite3.connect(path)
    assert db.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
    assert db.execute("SELECT cursor FROM board").fetchone()[0]==N
    assert db.execute("SELECT count(*) FROM outbox").fetchone()[0]==0
    assert db.execute("SELECT count(*) FROM delivered").fetchone()[0]==N*grants
    db.close()
    return {"ingest_s":round(ingest,4),"ack_s":round(ack,4),"final_bytes":path.stat().st_size}

if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="event-store-bench-") as tmp:
        for g in (1, 5):
            paths = [Path(tmp) / f"{mode}-{g}" for mode in ("json", "batched", "sqlite")]
            for path in paths:
                path.mkdir()
            print(json.dumps({"events": N, "batch_size": BATCH, "grants": g,
                              "json_separate": test_json(paths[0], g),
                              "json_batched": test_json(paths[1], g, batched=True),
                              "sqlite_prototype": test_sqlite(paths[2], g)}), flush=True)

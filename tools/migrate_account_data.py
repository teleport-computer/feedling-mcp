#!/usr/bin/env python3
"""Move one account's plaintext content into another (support-driven migration).

Use case: a user lost access to an old account and registered a new one; support
verified ownership and the user wants the old history in the NEW account.

Only PLAINTEXT rows are moved. Sealed envelopes (``K_user`` present) bind
``owner_user_id`` into their AEAD AAD, so rewriting their owner would make them
undecryptable; they stay on the old account and are reported as skipped.

Each moved row gets ``user_id`` re-owned and every literal occurrence of the old
user id inside ``doc`` rewritten to the new id (``owner_user_id``, R2
``body_key`` prefixes, ...). The old id is a random 16-hex token, so a textual
replace cannot hit unrelated content.

Moved:
  chat_messages      all rows + their chat_turn_activity_events (R2-offloaded bodies are server-side copied to the
                     new owner's prefix first; the old object is then retired by
                     the existing chat_messages_retire_r2_body trigger)
  chat_daily_rollup  all rows (new account must have none for those days)
  memory_moments / memory_vectors
  perception_items   plaintext rows only
  perception_daily   rows whose (date, signal) the new account lacks
  voice_call_sessions all; voice_transcripts plaintext only
  user_blobs         identity, capture_state, memory_migration_state, dream_state
                     (the new account's own copy, if any, is replaced)
Not moved: frames, user_logs, traces, model_api routes/credentials, device/session
blobs, genesis persona/import artifacts (sealed), runtime state.

The chat triggers record a ``reset`` change event for both users, so backend chat
caches reload; after commit a best-effort ``feedling_wake`` notify refreshes the
other cached store sections (otherwise they converge within the store TTL).

Usage (DATABASE_URL and, for R2 copies, R2_* env as in the backend container):
  python tools/migrate_account_data.py --old usr_X --new usr_Y            # dry-run
  python tools/migrate_account_data.py --old usr_X --new usr_Y --apply
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

import psycopg

_UID = re.compile(r"^usr_[0-9a-f]{16}$")
_CHAT_PREFIXES = ("chatfiles", "chatimages")
_MOVE_BLOB_KINDS = ("identity", "capture_state", "memory_migration_state", "dream_state")
_SEALED = "doc::text NOT LIKE '%%\"K_user\"%%'"

# (table, extra WHERE for the old side, has_doc)
_SIMPLE_MOVES = (
    ("chat_daily_rollup", "", False),
    ("memory_moments", "", True),
    ("memory_vectors", "", False),
    ("perception_items", f"AND {_SEALED}", True),
    ("perception_daily",
     "AND NOT EXISTS (SELECT 1 FROM perception_daily n WHERE n.user_id=%(new)s "
     "AND n.date=t.date AND n.signal=t.signal)", True),
    ("voice_call_sessions", "", False),
)


def _count(cur, sql: str, params: dict) -> int:
    cur.execute(sql, params)
    return int(cur.fetchone()[0])


def _preflight(cur, p: dict) -> list[str]:
    errs = []
    cur.execute("SELECT user_id FROM users WHERE user_id IN (%(old)s, %(new)s)", p)
    found = {r[0] for r in cur.fetchall()}
    for k in ("old", "new"):
        if p[k] not in found:
            errs.append(f"{k} user {p[k]} not found")
    for table in ("chat_messages", "memory_moments", "chat_daily_rollup", "voice_call_sessions"):
        n = _count(cur, f"SELECT count(*) FROM {table} WHERE user_id=%(new)s", p)
        if n:
            errs.append(f"new account already has {n} {table} rows")
    return errs


def _plan(cur, p: dict) -> dict:
    plan: dict = {}
    plan["chat_messages"] = _count(cur, "SELECT count(*) FROM chat_messages WHERE user_id=%(old)s", p)
    plan["chat_messages.sealed_left"] = _count(
        cur, f"SELECT count(*) FROM chat_messages WHERE user_id=%(old)s AND NOT ({_SEALED})", p)
    cur.execute(
        "SELECT doc->>'body_key' FROM chat_messages WHERE user_id=%(old)s "
        "AND doc ? 'body_key' AND COALESCE(doc->>'body_key','')<>''", p)
    plan["r2_keys"] = [r[0] for r in cur.fetchall()]
    for table, extra, _ in _SIMPLE_MOVES:
        plan[table] = _count(cur, f"SELECT count(*) FROM {table} t WHERE user_id=%(old)s {extra}", p)
    plan["perception_items.sealed_left"] = _count(
        cur, f"SELECT count(*) FROM perception_items WHERE user_id=%(old)s AND NOT ({_SEALED})", p)
    plan["perception_daily.collide_left"] = _count(
        cur, "SELECT count(*) FROM perception_daily t WHERE user_id=%(old)s AND EXISTS "
        "(SELECT 1 FROM perception_daily n WHERE n.user_id=%(new)s AND n.date=t.date AND n.signal=t.signal)", p)
    plan["voice_transcripts"] = _count(
        cur, "SELECT count(*) FROM voice_transcripts WHERE user_id=%(old)s "
        "AND NOT transcript_envelope ? 'K_user'", p)
    plan["voice_transcripts.sealed_left"] = _count(
        cur, "SELECT count(*) FROM voice_transcripts WHERE user_id=%(old)s AND transcript_envelope ? 'K_user'", p)
    cur.execute(
        "SELECT o.kind, n.kind IS NOT NULL, o.doc::text LIKE '%%\"K_user\"%%' FROM user_blobs o "
        "LEFT JOIN user_blobs n ON n.user_id=%(new)s AND n.kind=o.kind "
        "WHERE o.user_id=%(old)s AND o.kind = ANY(%(kinds)s) ORDER BY 1",
        {**p, "kinds": list(_MOVE_BLOB_KINDS)})
    plan["blobs"] = [dict(kind=k, replaces_new=bool(r), sealed=bool(s)) for k, r, s in cur.fetchall()]
    return plan


def _new_key(key: str, old: str, new: str) -> str:
    for prefix in _CHAT_PREFIXES:
        head = f"{prefix}/{old}/"
        if key.startswith(head):
            return f"{prefix}/{new}/" + key[len(head):]
    raise SystemExit(f"refusing foreign/unknown R2 key layout: {key!r}")


def _r2_copy(keys: list[str], old: str, new: str) -> None:
    import boto3

    endpoint = os.environ.get("R2_ENDPOINT", "").strip()
    if not endpoint and os.environ.get("R2_ACCOUNT_ID", "").strip():
        endpoint = f"https://{os.environ['R2_ACCOUNT_ID'].strip()}.r2.cloudflarestorage.com"
    bucket = os.environ.get("R2_CHAT_FILES_BUCKET", "").strip() or "io-user-attachments"
    client = boto3.client(
        "s3", endpoint_url=endpoint, region_name="auto",
        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"].strip(),
        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"].strip())
    for i, key in enumerate(keys, 1):
        dst = _new_key(key, old, new)
        src_len = client.head_object(Bucket=bucket, Key=key)["ContentLength"]
        client.copy_object(Bucket=bucket, Key=dst, CopySource={"Bucket": bucket, "Key": key})
        dst_len = client.head_object(Bucket=bucket, Key=dst)["ContentLength"]
        if dst_len != src_len:
            raise SystemExit(f"R2 copy size mismatch for object #{i}")
    print(f"  r2: copied {len(keys)} objects to the new owner's prefix")


def _apply(conn, p: dict, copied: set[str]) -> dict:
    moved: dict = {}
    rewrite = "doc = replace(doc::text, %(old)s, %(new)s)::jsonb"
    with conn.transaction():
        cur = conn.cursor()
        errs = _preflight(cur, p)
        if errs:
            raise SystemExit("preflight failed inside txn: " + "; ".join(errs))
        cur.execute("SELECT doc->>'body_key' FROM chat_messages WHERE user_id=%(old)s "
                    "AND COALESCE(doc->>'body_key','')<>'' FOR UPDATE", p)
        uncopied = {r[0] for r in cur.fetchall()} - copied
        if uncopied:
            raise SystemExit(f"{len(uncopied)} R2 bodies appeared after the copy; rerun")
        # chat_turn_activity_events(user_id, turn_id) -> chat_messages is a
        # non-deferrable FK: park the children, move the parents, re-insert the
        # children (same ids) under the new owner.
        cur.execute("CREATE TEMP TABLE _mig_turn_activity ON COMMIT DROP AS "
                    "SELECT * FROM chat_turn_activity_events WHERE user_id=%(old)s", p)
        cur.execute("DELETE FROM chat_turn_activity_events WHERE user_id=%(old)s", p)
        parked = cur.rowcount
        cur.execute(f"UPDATE chat_messages SET user_id=%(new)s, {rewrite} "
                    f"WHERE user_id=%(old)s AND {_SEALED}", p)
        moved["chat_messages"] = cur.rowcount
        cur.execute("UPDATE _mig_turn_activity SET user_id=%(new)s", p)
        cur.execute("INSERT INTO chat_turn_activity_events SELECT * FROM _mig_turn_activity")
        if cur.rowcount != parked:
            raise SystemExit("chat_turn_activity_events re-insert count mismatch")
        moved["chat_turn_activity_events"] = parked
        for table, extra, has_doc in _SIMPLE_MOVES:
            sets = f"user_id=%(new)s{', ' + rewrite if has_doc else ''}"
            cur.execute(f"UPDATE {table} t SET {sets} WHERE user_id=%(old)s {extra}", p)
            moved[table] = cur.rowcount
        cur.execute(
            "UPDATE voice_transcripts SET user_id=%(new)s, transcript_envelope="
            "replace(transcript_envelope::text, %(old)s, %(new)s)::jsonb "
            "WHERE user_id=%(old)s AND NOT transcript_envelope ? 'K_user'", p)
        moved["voice_transcripts"] = cur.rowcount
        for kind in _MOVE_BLOB_KINDS:
            q = {**p, "kind": kind}
            cur.execute("SELECT doc::text LIKE '%%\"K_user\"%%' FROM user_blobs "
                        "WHERE user_id=%(old)s AND kind=%(kind)s", q)
            row = cur.fetchone()
            if row is None or row[0]:
                continue
            cur.execute("DELETE FROM user_blobs WHERE user_id=%(new)s AND kind=%(kind)s", q)
            cur.execute(f"UPDATE user_blobs SET user_id=%(new)s, {rewrite} "
                        "WHERE user_id=%(old)s AND kind=%(kind)s", q)
            moved[f"blob:{kind}"] = cur.rowcount
        leaked = _count(cur, "SELECT count(*) FROM chat_messages WHERE user_id=%(new)s "
                        "AND doc::text LIKE '%%' || %(old)s || '%%'", p)
        if leaked:
            raise SystemExit(f"post-check: {leaked} moved chat rows still reference old id")
    return moved


def _notify(conn, users: list[str]) -> None:
    for uid in users:
        for channel in ("chat", "blob", "proactive"):
            payload = json.dumps({"u": uid, "c": channel, "o": "account-migration"},
                                 separators=(",", ":"))
            conn.execute("SELECT pg_notify('feedling_wake', %s)", (payload,))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--old", required=True)
    ap.add_argument("--new", required=True)
    ap.add_argument("--apply", action="store_true", help="write (default: dry-run)")
    args = ap.parse_args()
    if not (_UID.match(args.old) and _UID.match(args.new)) or args.old == args.new:
        raise SystemExit("--old/--new must be two distinct usr_<16 hex> ids")
    p = {"old": args.old, "new": args.new}

    conn = psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=15, autocommit=True)
    if not args.apply:
        conn.read_only = True
    cur = conn.cursor()
    errs = _preflight(cur, p)
    plan = _plan(cur, p)
    keys = plan.pop("r2_keys")
    print(f"mode={'APPLY' if args.apply else 'DRY-RUN'} old={args.old} new={args.new}")
    for k, v in plan.items():
        print(f"  {k}: {v}")
    print(f"  r2 objects to copy: {len(keys)}")
    if errs:
        print("PREFLIGHT FAILED:\n  " + "\n  ".join(errs))
        return 2
    if not args.apply:
        print("(dry-run — no writes performed)")
        return 0
    if keys:
        _r2_copy(keys, args.old, args.new)
    moved = _apply(conn, p, set(keys))
    print("  moved: " + ", ".join(f"{k}={v}" for k, v in moved.items()))
    _notify(conn, [args.old, args.new])
    print("  notified feedling_wake for both users")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

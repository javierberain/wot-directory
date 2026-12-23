#!/usr/bin/env python3
"""
apply_recall.py - Apply a human DECISIONS file to the candidates that
recall_audit.py proposed (docs/recall_audit_spec.md). The audit never
decides; this script writes only what the decisions file says, and only when
the chapter text supports it.

    python scripts/apply_recall.py --db db/wot_book11.db --decisions data/recall_decisions_book11.json
    python scripts/apply_recall.py --db db/wot_book11.db --decisions data/recall_decisions_book11.json --commit

Decisions file: a JSON list. Each item has `kind`, `character` (primary name
at the time of review), `series_order`, `chapter_number`, `action`, `note`,
and action-specific fields:

  mention      name_used, context        INSERT OR IGNORE INTO mentions for
                                         that chapter. Skipped when the pair
                                         already has an appearance or mention.
  appearance   name_used, notable_actions
                                         Insert an appearances row with those
                                         two fields, the rest NULL; set
                                         first_chapter_id only if NULL. Skipped
                                         when the pair has an appearance; a
                                         mention for the pair is deleted in the
                                         same transaction (one list or the
                                         other, never both).
  fuller_name  fuller_name               reconcile.add_aliases (given_name),
                                         then reconcile.apply_promotion; the
                                         promotion is printed if one happens.
  dismiss      -                         No write. Exists so the audit stops
                                         proposing the candidate.

Rules: `character` resolves by exact primary name, else by an exact `primary`
or `given_name` alias owned by exactly one row (an earlier fuller_name item in
the same file may have renamed it); otherwise the item is unresolved and
skipped. Before any write, `name_used` (or `fuller_name`) must pass
directory_rules.name_in_text against that chapter's full_text, or the item is
refused. Chapters are keyed by (series_order, chapter_number), never by id.
fuller_name items run first, then the rest in file order. Dry-run by default
(everything runs inside one transaction that is rolled back); --commit writes
<db>.pre-recall.bak first and commits the single transaction. Idempotent.
Never creates, merges or deletes a character.
"""
import argparse
import json
import os
import pathlib
import shutil
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from directory_rules import name_in_text, norm  # noqa: E402
import reconcile  # noqa: E402

ACTIONS = ("mention", "appearance", "fuller_name", "dismiss")


def take_backup(db_path):
    p = pathlib.Path(db_path).resolve()
    bak = pathlib.Path(str(p) + ".pre-recall.bak")
    shutil.copy2(p, bak)
    for ext in ("-wal", "-shm"):
        s = pathlib.Path(str(p) + ext)
        if s.exists():
            shutil.copy2(s, pathlib.Path(str(bak) + ext))
    print(f"Backup written: {bak}")


def resolve_character(conn, name):
    """cid for an exact primary name, else for a primary/given_name alias owned
    by exactly one row; None otherwise."""
    r = conn.execute("SELECT character_id FROM characters WHERE primary_name = ?",
                     (name,)).fetchone()
    if r:
        return r[0]
    owners = {r[0] for r in conn.execute(
        "SELECT character_id FROM aliases WHERE alias_norm = ? "
        "AND alias_type IN ('primary', 'given_name')", (norm(name),))}
    return owners.pop() if len(owners) == 1 else None


def resolve_chapter(conn, series_order, chapter_number):
    r = conn.execute(
        "SELECT ch.chapter_id, ch.full_text FROM chapters ch "
        "JOIN books b ON b.book_id = ch.book_id "
        "WHERE b.series_order = ? AND ch.chapter_number = ?",
        (series_order, chapter_number)).fetchone()
    return (r[0], r[1] or "") if r else (None, None)


def apply(db_path, decisions_path, commit, quiet=False):
    """Apply the decisions. Returns a list of (status, message) per item:
    status in applied / skipped / refused / unresolved / dismissed / error."""
    with open(decisions_path, encoding="utf-8") as f:
        items = json.load(f)
    if not isinstance(items, list):
        sys.exit(f"{decisions_path}: expected a JSON list")

    ordered = ([i for i in items if i.get("action") == "fuller_name"]
               + [i for i in items if i.get("action") != "fuller_name"])

    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.isolation_level = None
    conn.execute("BEGIN")
    results = []

    def log(status, item, msg):
        results.append((status, msg))
        if not quiet:
            tag = f"[{status}]"
            print(f"  {tag:<12} {item.get('action', '?'):<11} "
                  f"'{item.get('character')}' Bk{item.get('series_order')}/"
                  f"Ch{item.get('chapter_number')}: {msg}")

    try:
        for item in ordered:
            action = item.get("action")
            if action not in ACTIONS:
                log("error", item, f"unknown action {action!r}")
                continue
            if action == "dismiss":
                log("dismissed", item, "no write (the audit stops proposing it)")
                continue
            cid = resolve_character(conn, item.get("character") or "")
            if cid is None:
                log("unresolved", item, "no row with that primary name or a unique "
                                        "primary/given_name alias; skipped")
                continue
            chapter_id, full_text = resolve_chapter(
                conn, item.get("series_order"), item.get("chapter_number"))
            if chapter_id is None:
                log("unresolved", item, "no such (series_order, chapter_number); skipped")
                continue
            primary = conn.execute(
                "SELECT primary_name FROM characters WHERE character_id = ?",
                (cid,)).fetchone()[0]
            text_name = item.get("fuller_name") if action == "fuller_name" \
                else item.get("name_used")
            if not (text_name or "").strip():
                log("refused", item, f"{'fuller_name' if action == 'fuller_name' else 'name_used'} missing")
                continue
            if not name_in_text([text_name], full_text):
                log("refused", item, f"'{text_name}' does not occur in the chapter text")
                continue

            has_app = conn.execute(
                "SELECT 1 FROM appearances WHERE character_id = ? AND chapter_id = ?",
                (cid, chapter_id)).fetchone() is not None
            has_mention = conn.execute(
                "SELECT 1 FROM mentions WHERE character_id = ? AND chapter_id = ?",
                (cid, chapter_id)).fetchone() is not None

            if action == "mention":
                if has_app or has_mention:
                    log("skipped", item, "pair already has "
                        + ("an appearance" if has_app else "a mention"))
                    continue
                conn.execute(
                    "INSERT OR IGNORE INTO mentions (character_id, chapter_id, "
                    "name_used, context) VALUES (?, ?, ?, ?)",
                    (cid, chapter_id, text_name, item.get("context")))
                log("applied", item, f"mention added for \"{primary}\" (cid {cid})")

            elif action == "appearance":
                if has_app:
                    log("skipped", item, "pair already has an appearance")
                    continue
                if has_mention:
                    conn.execute("DELETE FROM mentions WHERE character_id = ? "
                                 "AND chapter_id = ?", (cid, chapter_id))
                conn.execute(
                    "INSERT INTO appearances (character_id, chapter_id, name_used, "
                    "notable_actions) VALUES (?, ?, ?, ?)",
                    (cid, chapter_id, text_name, item.get("notable_actions")))
                conn.execute(
                    "UPDATE characters SET first_chapter_id = ? "
                    "WHERE character_id = ? AND first_chapter_id IS NULL",
                    (chapter_id, cid))
                log("applied", item, f"appearance added for \"{primary}\" (cid {cid})"
                    + ("; its mention for this chapter removed" if has_mention else ""))

            elif action == "fuller_name":
                already = conn.execute(
                    "SELECT 1 FROM aliases WHERE character_id = ? AND alias_norm = ?",
                    (cid, norm(text_name))).fetchone() is not None
                reconcile.add_aliases(conn, cid, [{
                    "alias_text": text_name, "alias_type": "given_name",
                    "notes": item.get("note") or
                    f"recall audit: fuller name in Bk{item.get('series_order')}/"
                    f"Ch{item.get('chapter_number')}"}])
                promoted = reconcile.apply_promotion(conn, cid)
                if promoted:
                    msg = f"alias added; primary_name promoted \"{primary}\" -> \"{promoted}\""
                    log("applied", item, msg)
                elif already:
                    log("skipped", item, "alias already present; nothing to promote")
                else:
                    log("applied", item, f"given_name alias added to \"{primary}\" "
                                         f"(no promotion)")
        if commit:
            conn.execute("COMMIT")
        else:
            conn.execute("ROLLBACK")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

    if not quiet:
        counts = {}
        for status, _ in results:
            counts[status] = counts.get(status, 0) + 1
        summary = ", ".join(f"{v} {k}" for k, v in sorted(counts.items()))
        print(f"\n{'COMMITTED' if commit else 'DRY RUN (rolled back)'}: {summary or 'nothing to do'}")
        if not commit:
            print("Re-run with --commit to write.")
    return results


def main():
    ap = argparse.ArgumentParser(
        description="Apply a recall-audit decisions file to a snapshot.")
    ap.add_argument("--db", required=True, help="snapshot, e.g. db/wot_book11.db")
    ap.add_argument("--decisions", required=True,
                    help="JSON list of decisions, e.g. data/recall_decisions_book11.json")
    ap.add_argument("--commit", action="store_true",
                    help="write changes (default: dry-run, rolled back)")
    args = ap.parse_args()
    for p in (args.db, args.decisions):
        if not os.path.exists(p):
            sys.exit(f"Not found: {p}")
    if args.commit:
        take_backup(args.db)
    apply(args.db, args.decisions, args.commit)


if __name__ == "__main__":
    main()

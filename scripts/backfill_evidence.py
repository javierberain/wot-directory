#!/usr/bin/env python3
"""
backfill_evidence.py - Give every character that has NO chapter evidence at
all a chapter of evidence, ADDITIVELY, by replaying the saved extraction JSON.

A character can exist in a snapshot with no appearances row and no mentions
row anywhere: the extractor put it in a chapter's `characters` list (traits,
factions, a note) but under neither `appearances` nor `mentions`, and
reconcile.py only wrote those two lists. The profile's thread is then blank
and nothing records which chapter the row came from (reference case: Akoure,
Winter's Heart ch 0).

This tool repairs exactly those rows, the same way reconcile.py now does at
ingest time, and with the same resolve-only discipline as
backfill_appearances.py:

  * SCOPE. It first computes the set of evidence-less characters: rows with
    no appearance and no mention in any chapter of the snapshot. Only these
    can receive evidence mentions. A row that already has evidence somewhere
    is never touched, even where another chapter lists it without an
    appearance or mention (its thread is not blank, and the older
    extractions for books 1-3 predate the `mentions` list, so replaying them
    would invent hundreds of offstage rows).
  * For every book in the snapshot's `books` table (series_order) and every
    chapter (chapter_number), it loads data/extractions/b{order}_c{n}.json if
    present. Chapters are matched by (series_order, chapter_number) in the
    TARGET db; the JSON's stored chapter_id is ignored. Missing files are
    counted, never fatal.
  * An entry whose note says outright that it is not a character (a ship, a
    place: directory_rules.note_declares_non_character) is skipped before
    anything else and counted as "declared non-character (skipped)". Such a
    row stays bare so hygiene Checks F and L keep flagging it.
  * Each remaining `characters` entry whose name is NOT under the JSON's
    `appearances` or `mentions` is resolved ONLY against rows that already exist
    (reconcile.Roster.resolve_existing, with the extractor's pointer).
    Unresolved or ambiguous names are logged and skipped. It NEVER creates a
    character and NEVER merges.
  * If the resolved row is evidence-less AND the name (or one of the row's
    aliases) occurs in the chapter's full_text, it writes an EVIDENCE
    MENTION: an ordinary mentions row whose context is the extractor's note
    cleaned of pipeline talk and hedging (directory_rules.evidence_context).
    One per chapter where the row is listed-only. INSERT OR IGNORE on the
    (character_id, chapter_id) key, so nothing existing is ever overwritten.
  * Then it fills characters.first_chapter_id WHERE IT IS NULL ONLY, for ALL
    rows, with the earliest chapter (by series_order, chapter_number) in
    which the row has an appearance or a mention. Non-NULL values are never
    touched.
  * Prequel chapters (books.is_prequel) are treated like any other: an
    evidence mention adds no traits and no factions, so the prequel guard in
    reconcile.py does not apply here.

Dry-run by default and idempotent (a second --commit run changes nothing).
With --commit it writes <db>.pre-evidence-backfill.bak first and runs in one
transaction. --log PATH also writes the report to PATH as UTF-8.

    python scripts/backfill_evidence.py --db db/wot_book9.db
    python scripts/backfill_evidence.py --db db/wot_book9.db --log docs/b9.log
    python scripts/backfill_evidence.py --db db/wot_book9.db --commit
"""
import argparse
import contextlib
import json
import os
import pathlib
import shutil
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(__file__))
from reconcile import Roster, dedupe_chapter_characters, norm  # noqa: E402
from directory_rules import (  # noqa: E402
    evidence_context, name_in_text, note_declares_non_character)

HERE = os.path.dirname(__file__)
EXTRACT_DIR = os.path.join(HERE, "..", "data", "extractions")

CONFIDENT = ("exact", "token_subset", "llm_pointer")


def take_backup(db_path):
    p = pathlib.Path(db_path).resolve()
    bak = pathlib.Path(str(p) + ".pre-evidence-backfill.bak")
    shutil.copy2(p, bak)
    for ext in ("-wal", "-shm"):
        s = pathlib.Path(str(p) + ext)
        if s.exists():
            shutil.copy2(s, pathlib.Path(str(bak) + ext))
    print(f"Backup written: {bak}")


def evidenceless_characters(conn):
    """cids with no appearances row and no mentions row in any chapter."""
    return {r[0] for r in conn.execute(
        "SELECT c.character_id FROM characters c "
        "WHERE NOT EXISTS (SELECT 1 FROM appearances a WHERE a.character_id = c.character_id) "
        "  AND NOT EXISTS (SELECT 1 FROM mentions m WHERE m.character_id = c.character_id)")}


def _primary(conn, cid):
    r = conn.execute("SELECT primary_name FROM characters WHERE character_id = ?",
                     (cid,)).fetchone()
    return r[0] if r else f"cid {cid}"


def backfill(db_path, commit, extract_dir=None, quiet=False):
    """Run the backfill. Returns the report dict (also printed unless quiet).

    report = {
      "scope": sorted cids that had no evidence anywhere at the start,
      "books": [{"series_order", "slot", "label", "title", "added", "unresolved",
                 "ambiguous", "not_in_text", "non_character", "out_of_scope",
                 "missing_files", "chapters"}],
      "covered": sorted cids that receive at least one evidence mention,
      "fills": [(cid, primary_name, chapter_id)],
      "residual": [(cid, primary_name, character_type, why)],
    }
    """
    extract_dir = extract_dir or EXTRACT_DIR
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON")
    roster = Roster(conn)   # resolve-only: no creates, so the index stays valid

    # chapter_id -> (series_order, chapter_number) for ordering first_chapter_id
    order = {r[0]: (r[1], r[2]) for r in conn.execute(
        "SELECT ch.chapter_id, b.series_order, ch.chapter_number "
        "FROM chapters ch JOIN books b ON b.book_id = ch.book_id")}

    # SCOPE: computed once, before any write. Only these rows may receive
    # evidence mentions.
    scope = evidenceless_characters(conn)

    report = {"scope": sorted(scope), "books": [], "covered": [],
              "fills": [], "residual": []}
    pending = {}           # cid -> set(chapter_id) evidence mentions (to be) added
    skip_reasons = {}      # cid or norm(name) -> [why ...] for the residual list

    for book in conn.execute(
        "SELECT book_id, series_order, slot, label, title, is_prequel "
        "FROM books ORDER BY series_order"
    ).fetchall():
        book_id, so, slot, label, title, _is_prequel = book
        rep = {"series_order": so, "slot": slot, "label": label, "title": title,
               "added": [], "unresolved": [], "ambiguous": [], "not_in_text": [],
               "non_character": [], "out_of_scope": 0, "missing_files": 0,
               "chapters": 0}
        report["books"].append(rep)

        for chapter_id, cn in conn.execute(
            "SELECT chapter_id, chapter_number FROM chapters WHERE book_id = ? "
            "ORDER BY chapter_number", (book_id,)
        ).fetchall():
            rep["chapters"] += 1
            path = os.path.join(extract_dir, f"b{so}_c{cn}.json")
            if not os.path.exists(path):
                rep["missing_files"] += 1
                continue
            with open(path, encoding="utf-8") as f:
                data = json.load(f)

            named = {norm(a.get("character") or "") for a in data.get("appearances", [])}
            named |= {norm(m.get("character") or "") for m in data.get("mentions", [])}
            named.discard("")
            full_text = None

            for char in dedupe_chapter_characters(data.get("characters", [])):
                name = (char.get("name_used_in_text") or "").strip()
                if not name or norm(name) in named:
                    continue
                if note_declares_non_character(char.get("notes")):
                    rep["non_character"].append((cn, name))
                    skip_reasons.setdefault(norm(name), []).append(
                        f"b{so}_c{cn}: '{name}' declared non-character in the "
                        f"extractor note (skipped)")
                    continue
                cid, method, cands = roster.resolve_existing(
                    name, pointer=char.get("likely_matches_existing"))
                if cid is None or method not in CONFIDENT:
                    why = f"b{so}_c{cn}: '{name}' {method}"
                    if method == "ambiguous":
                        rep["ambiguous"].append((cn, name, sorted(cands or {})))
                        why += f" between cids {sorted(cands or {})}"
                    else:
                        rep["unresolved"].append((cn, name))
                    skip_reasons.setdefault(norm(name), []).append(why)
                    continue
                if cid not in scope:
                    # listed-only here, but the row has evidence elsewhere
                    rep["out_of_scope"] += 1
                    continue
                if chapter_id in pending.get(cid, ()):
                    continue
                if full_text is None:
                    full_text = conn.execute(
                        "SELECT full_text FROM chapters WHERE chapter_id = ?",
                        (chapter_id,)).fetchone()[0] or ""
                candidates = [name] + [r[0] for r in conn.execute(
                    "SELECT alias_text FROM aliases WHERE character_id = ?", (cid,))]
                if not name_in_text(candidates, full_text):
                    rep["not_in_text"].append((cn, name, cid, _primary(conn, cid)))
                    skip_reasons.setdefault(cid, []).append(
                        f"b{so}_c{cn}: listed as '{name}' but not found in chapter text")
                    continue
                context = evidence_context(char.get("notes"))
                if commit:
                    conn.execute(
                        "INSERT OR IGNORE INTO mentions "
                        "(character_id, chapter_id, name_used, context) "
                        "VALUES (?, ?, ?, ?)",
                        (cid, chapter_id, name, context))
                pending.setdefault(cid, set()).add(chapter_id)
                rep["added"].append((cn, name, cid, _primary(conn, cid), context))

    report["covered"] = sorted(pending)

    # ----- first_chapter_id: fill NULLs only, from the earliest evidence -----
    for cid, pname in conn.execute(
        "SELECT character_id, primary_name FROM characters "
        "WHERE first_chapter_id IS NULL ORDER BY character_id"
    ).fetchall():
        chs = {r[0] for r in conn.execute(
            "SELECT chapter_id FROM appearances WHERE character_id = ? "
            "UNION SELECT chapter_id FROM mentions WHERE character_id = ?",
            (cid, cid))}
        chs |= pending.get(cid, set())
        chs = {c for c in chs if c in order}
        if not chs:
            continue
        earliest = min(chs, key=lambda c: order[c])
        if commit:
            conn.execute(
                "UPDATE characters SET first_chapter_id = ? "
                "WHERE character_id = ? AND first_chapter_id IS NULL",
                (earliest, cid))
        report["fills"].append((cid, pname, earliest))

    # ----- residual: rows that still have no appearance and no mention -----
    for cid in sorted(scope - set(pending)):
        pname, ctype = conn.execute(
            "SELECT primary_name, character_type FROM characters "
            "WHERE character_id = ?", (cid,)).fetchone()
        why = list(skip_reasons.get(cid) or [])
        for anorm, in conn.execute(
                "SELECT alias_norm FROM aliases WHERE character_id = ?", (cid,)):
            why += skip_reasons.get(anorm, [])
        if not why:
            why = ["never listed in a saved extraction's characters list without "
                   "an appearance/mention entry (extraction missing, or the row "
                   "came from a review-queue resolution)"]
        report["residual"].append((cid, pname, ctype, "; ".join(dict.fromkeys(why))))

    if commit:
        conn.commit()
    conn.close()

    if not quiet:
        _print_report(db_path, commit, report)
    return report


def _print_report(db_path, commit, report):
    mode = "COMMIT" if commit else "DRY RUN"
    total_added = sum(len(b["added"]) for b in report["books"])
    print(f"\n{mode}: {db_path}")
    print(f"Characters with no appearance and no mention anywhere (in scope): "
          f"{len(report['scope'])}")
    for b in report["books"]:
        print(f"\n{b['label']} ({b['title']}, order {b['series_order']}): "
              f"{len(b['added'])} evidence mention(s) "
              f"{'added' if commit else 'to add'}; "
              f"{len(b['unresolved'])} unresolved, {len(b['ambiguous'])} ambiguous, "
              f"{len(b['not_in_text'])} not in text, "
              f"{len(b['non_character'])} declared non-character (skipped), "
              f"{b['out_of_scope']} listed-only but with evidence elsewhere (skipped); "
              f"{b['missing_files']} of {b['chapters']} extraction file(s) missing")
        for cn, name, cid, pname, ctx in b["added"]:
            label = f"'{name}'" if norm(name) == norm(pname) else f"'{name}' -> \"{pname}\""
            print(f"  + ch{cn:<3} cid={cid:<5} {label}: {ctx or '(no context)'}")
        for cn, name in b["unresolved"]:
            print(f"  - ch{cn:<3} '{name}' unresolved (no confident existing match)")
        for cn, name, cands in b["ambiguous"]:
            print(f"  - ch{cn:<3} '{name}' ambiguous between cids {cands}")
        for cn, name, cid, pname in b["not_in_text"]:
            print(f"  - ch{cn:<3} cid={cid:<5} '{name}' not found in chapter text")
        for cn, name in b["non_character"]:
            print(f"  - ch{cn:<3} '{name}' declared non-character (skipped)")

    print(f"\nfirst_chapter_id values {'filled' if commit else 'to fill'}: "
          f"{len(report['fills'])}")
    for cid, pname, ch in report["fills"]:
        print(f"  cid={cid:<5} \"{pname}\" -> chapter_id {ch}")

    print(f"\nStill without appearance or mention afterwards: {len(report['residual'])}")
    for cid, pname, ctype, why in report["residual"]:
        print(f"  cid={cid:<5} \"{pname}\" [{ctype}]: {why}")

    print(f"\n  evidence mentions {'added' if commit else 'to add'}: {total_added} "
          f"(covering {len(report['covered'])} of {len(report['scope'])} "
          f"evidence-less characters)")
    if commit:
        print("  COMMITTED.")
    else:
        print("  Dry-run; re-run with --commit to write.")


class _Tee:
    """Write to the console and to a UTF-8 log file at the same time."""

    def __init__(self, console, log):
        self.console, self.log = console, log

    def write(self, s):
        self.console.write(s)
        self.log.write(s)

    def flush(self):
        self.console.flush()
        self.log.flush()


def main():
    ap = argparse.ArgumentParser(
        description="Record an evidence mention for every character with no "
                    "chapter evidence anywhere, and fill NULL first_chapter_id "
                    "from the earliest evidence.")
    ap.add_argument("--db", required=True, help="snapshot to repair, e.g. db/wot_book9.db")
    ap.add_argument("--commit", action="store_true",
                    help="write changes (default: dry-run report only)")
    ap.add_argument("--log", help="also write the report to this file as UTF-8")
    args = ap.parse_args()
    if not os.path.exists(args.db):
        sys.exit(f"Database not found: {args.db}")
    if args.commit:
        take_backup(args.db)
    if args.log:
        with open(args.log, "w", encoding="utf-8", newline="\n") as log, \
                contextlib.redirect_stdout(_Tee(sys.stdout, log)):
            backfill(args.db, args.commit)
    else:
        backfill(args.db, args.commit)


if __name__ == "__main__":
    main()

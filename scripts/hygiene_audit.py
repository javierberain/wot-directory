#!/usr/bin/env python3
"""
hygiene_audit.py - Read-only database hygiene auditor for the WoT character
directory.

IMPORTANT — THIS SCRIPT NEVER MODIFIES THE DATABASE.
The connection is opened with SQLite's mode=ro URI flag so any write attempt
raises immediately at the driver level. There is no "fix" or "apply" mode.
All findings are printed for human review; act on them by editing wot.db
directly.

Usage:
    python scripts/hygiene_audit.py              # run every check, print report
    python scripts/hygiene_audit.py --with-llm   # add advisory LLM suggestions for
                                                 # ambiguous rows (requires
                                                 # ANTHROPIC_API_KEY)
    python scripts/hygiene_audit.py --db PATH    # audit a specific snapshot file;
                                                 # omit to default to db/wot.db

Checks (all read-only, all advisory):
  A  generic aliases                 G  disguise map consistency
  B1 title/group primary names       H  article-only duplicate aliases
  B2 descriptor placeholders         I  rank-decorated duplicate aliases
  C  non-individual character rows   J  book slot/label integrity
  D  identity collisions             K  fuller-name duplicate rows
  E  fuzzy near-duplicate names      L  rows with no chapter evidence (no
  F  non-character candidates           appearance and no mention, any type)

Run after ingesting each book.  The wordlists and allow-lists near the top of
this file are the primary knobs to tune between runs.  They are intentionally
kept together and clearly labelled so they are easy to find and edit.
"""

import argparse
import difflib
import glob
import os
import pathlib
import re
import shutil
import sqlite3
import sys
from dotenv import load_dotenv
load_dotenv()

# Shared validation/normalization rules. norm(), the wordlists, and the
# classification predicates all live in directory_rules so this read-only
# auditor and the reconciler's write-time gate apply IDENTICAL logic — no more
# "keep these copies in sync" discipline.
from directory_rules import (
    slot_from_filename,
    SLOT_RE,
    is_fuller_proper_name,
    norm,
    GENERIC_ALIAS_EXACT,
    PRIMARY_NAME_ALLOWLIST,
    PLACEHOLDER_TAIL_WORDS,
    ROLE_NOUN_EXACT,
    is_placeholder_name,
    is_title_or_group_name,
    is_collective_name,
    strip_titles,
    is_rank_decorated_redundant,
)


# ── Paths (same conventions as reconcile.py) ──────────────────────────────────
DB_PATH  = os.path.join(os.path.dirname(__file__), "..", "db", "wot.db")
BAK_PATH = os.path.join(os.path.dirname(__file__), "..", "db",
                         "wot.db.pre-hygiene.bak")

# Model used for the optional LLM advisory pass (same as extract_chapter.py).
MODEL = "claude-sonnet-4-6"

# ── Tuning knobs ──────────────────────────────────────────────────────────────
# The wordlists and allow-list that used to live here (GENERIC_ALIAS_EXACT,
# PRIMARY_NAME_ALLOWLIST, PLACEHOLDER_TAIL_WORDS, ROLE_NOUN_EXACT) now live in
# scripts/directory_rules.py so the auditor and the reconciler share one
# source of truth. Tune them there.

# Dependency count above which a ⚠ marker is printed for B/C rows.
# Raise this number if you want fewer warnings.
HIGH_DEPENDENT_THRESHOLD = 3

# Maximum characters of chapter full_text sent to the LLM advisory prompt.
LLM_TEXT_LIMIT = 20_000

# ── Formatting helpers ────────────────────────────────────────────────────────
_SEP  = "-" * 60
_SEP2 = "=" * 60


def _header(title):
    print(f"{title:-<60}")


def _dep_line(apps, rels, facs):
    parts = []
    if apps:
        parts.append(f"{apps} appearance{'s' if apps != 1 else ''}")
    if rels:
        parts.append(f"{rels} relationship{'s' if rels != 1 else ''}")
    if facs:
        parts.append(f"{facs} faction link{'s' if facs != 1 else ''}")
    base = "    dependents: " + (", ".join(parts) if parts else "none")
    if apps > HIGH_DEPENDENT_THRESHOLD:
        base += "  [!] many appearances"
    return base


# ── Database helpers ──────────────────────────────────────────────────────────

def open_db():
    """Open wot.db in strict read-only mode via the SQLite URI interface.

    Any write attempt (INSERT/UPDATE/DELETE) raises OperationalError immediately
    at the driver level — this is enforced by SQLite itself, not just by
    convention.
    """
    db_path = pathlib.Path(DB_PATH).resolve()
    if not db_path.exists():
        sys.exit(f"Database not found: {db_path}")
    # as_uri() produces a well-formed file:/// URI with forward slashes,
    # which is required by SQLite's URI interface on all platforms.
    db_uri = db_path.as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(db_uri, uri=True)
    except sqlite3.OperationalError as exc:
        sys.exit(f"Cannot open database in read-only mode: {exc}\n  {db_path}")
    conn.row_factory = sqlite3.Row
    return conn


def take_backup():
    """Copy wot.db to wot.db.pre-hygiene.bak before touching anything."""
    db_path = pathlib.Path(DB_PATH).resolve()
    bak_path = pathlib.Path(BAK_PATH).resolve()
    if not db_path.exists():
        sys.exit(f"Database not found: {db_path}")
    shutil.copy2(db_path, bak_path)
    # Copy WAL/SHM sidecar files if they exist (preserves in-flight state).
    for ext in ("-wal", "-shm"):
        sidecar = pathlib.Path(str(db_path) + ext)
        if sidecar.exists():
            shutil.copy2(sidecar, pathlib.Path(str(bak_path) + ext))
            print(f"  (also backed up WAL sidecar {sidecar.name})")
    print(f"Backup written:  {bak_path}")


def ensure_distinct_pairs_table():
    """Create the distinct_pairs suppression table if a snapshot predates it.

    open_db() opens strictly read-only (mode=ro), so the create cannot happen
    there. This uses a SEPARATE writable connection and runs only CREATE TABLE
    IF NOT EXISTS — an existing table (with data) is untouched; a snapshot that
    lacks it gains an empty one so check_e can read it. Call this once at
    startup, before the read-only connection is opened.
    """
    db_path = pathlib.Path(DB_PATH).resolve()
    if not db_path.exists():
        sys.exit(f"Database not found: {db_path}")
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS distinct_pairs (
                cid_low    INTEGER NOT NULL REFERENCES characters(character_id),
                cid_high   INTEGER NOT NULL REFERENCES characters(character_id),
                note       TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                PRIMARY KEY (cid_low, cid_high),
                CHECK (cid_low < cid_high)
            )
        """)
        conn.commit()
    finally:
        conn.close()


def ensure_acknowledged_collisions_table():
    """Create the acknowledged_collisions suppression table if a snapshot
    predates it.

    Mirrors ensure_distinct_pairs_table(): open_db() is strictly read-only
    (mode=ro), so this uses a SEPARATE writable connection and runs only CREATE
    TABLE IF NOT EXISTS — existing data is untouched; an older snapshot gains an
    empty table so check_d can read it. Call once at startup, before the
    read-only connection is opened.
    """
    db_path = pathlib.Path(DB_PATH).resolve()
    if not db_path.exists():
        sys.exit(f"Database not found: {db_path}")
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS acknowledged_collisions (
                owner_cid  INTEGER NOT NULL REFERENCES characters(character_id),
                other_cid  INTEGER NOT NULL REFERENCES characters(character_id),
                alias_norm TEXT NOT NULL,
                note       TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                PRIMARY KEY (owner_cid, other_cid, alias_norm)
            )
        """)
        conn.commit()
    finally:
        conn.close()


def ensure_disguise_map_table():
    """Create the disguise_map registry table if a snapshot predates it.

    Mirrors ensure_distinct_pairs_table() / ensure_acknowledged_collisions_table():
    open_db() is strictly read-only (mode=ro), so this uses a SEPARATE writable
    connection and runs only CREATE TABLE IF NOT EXISTS — existing data is
    untouched; an older snapshot gains an empty table so check_g can read it.
    Call once at startup, before the read-only connection is opened.
    """
    db_path = pathlib.Path(DB_PATH).resolve()
    if not db_path.exists():
        sys.exit(f"Database not found: {db_path}")
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS disguise_map (
                persona_norm  TEXT    NOT NULL,
                true_cid      INTEGER NOT NULL REFERENCES characters(character_id),
                persona_name  TEXT    NOT NULL,
                true_name     TEXT    NOT NULL,
                reveal_book   INTEGER NOT NULL,
                persona_cid   INTEGER,
                note          TEXT,
                created_at    TEXT    NOT NULL DEFAULT (datetime('now')),
                PRIMARY KEY (persona_norm, true_cid)
            )
        """)
        conn.commit()
    finally:
        conn.close()


def dep_counts(conn, character_id):
    """Return (appearances, relationships, faction_links) for one character."""
    apps = conn.execute(
        "SELECT COUNT(*) FROM appearances WHERE character_id = ?",
        (character_id,),
    ).fetchone()[0]
    rels = conn.execute(
        "SELECT COUNT(*) FROM relationships "
        "WHERE character_a = ? OR character_b = ?",
        (character_id, character_id),
    ).fetchone()[0]
    facs = conn.execute(
        "SELECT COUNT(*) FROM character_factions WHERE character_id = ?",
        (character_id,),
    ).fetchone()[0]
    return apps, rels, facs


# ── Classification predicates ─────────────────────────────────────────────────

# These three predicates now delegate to directory_rules so the auditor's
# Check B2 / B1 / C classify rows identically to the reconciler's write-time
# gate. The shared functions take a raw primary_name (they normalise
# internally) and apply the PRIMARY_NAME_ALLOWLIST themselves.

def _is_b2(name):
    """Check B2 — descriptor placeholder for an unnamed walk-on."""
    return is_placeholder_name(name)


def _is_b1(name):
    """Check B1 — 'the ...' title/group name (allow-list + B2 already excluded)."""
    return is_title_or_group_name(name)


def _is_c(character_type, name):
    """Check C — collective/species label rather than a named individual."""
    return is_collective_name(name, character_type)


# ── The three checks ──────────────────────────────────────────────────────────

def check_a(conn):
    """Return list of alias dicts whose full normalised text is a generic form."""
    rows = conn.execute("""
        SELECT a.alias_id, a.alias_text, a.alias_norm, a.alias_type,
               c.character_id, c.primary_name
          FROM aliases a
          JOIN characters c ON c.character_id = a.character_id
         ORDER BY a.alias_norm, c.primary_name
    """).fetchall()

    flagged = []
    for r in rows:
        if r["alias_norm"] in GENERIC_ALIAS_EXACT:
            flagged.append({
                "alias_id":     r["alias_id"],
                "alias_text":   r["alias_text"],
                "alias_type":   r["alias_type"],
                "character_id": r["character_id"],
                "primary_name": r["primary_name"],
            })
    return flagged


def check_b(conn):
    """Return (b1_rows, b2_rows); each is a list of character dicts with dep counts.

    B1 — title or group names  (e.g. "the Amyrlin Seat", "the Trollocs")
    B2 — descriptor placeholders  (e.g. "the weaselly man", "the stableman")
    """
    rows = conn.execute(
        "SELECT character_id, primary_name, character_type "
        "FROM characters ORDER BY primary_name"
    ).fetchall()

    b1, b2 = [], []
    for r in rows:
        nn = norm(r["primary_name"])
        if nn in PRIMARY_NAME_ALLOWLIST:
            continue
        if _is_b2(nn):
            apps, rels, facs = dep_counts(conn, r["character_id"])
            b2.append({
                "character_id":   r["character_id"],
                "primary_name":   r["primary_name"],
                "character_type": r["character_type"],
                "apps": apps, "rels": rels, "facs": facs,
            })
        elif _is_b1(nn):
            apps, rels, facs = dep_counts(conn, r["character_id"])
            b1.append({
                "character_id":   r["character_id"],
                "primary_name":   r["primary_name"],
                "character_type": r["character_type"],
                "apps": apps, "rels": rels, "facs": facs,
            })
    return b1, b2


def check_c(conn):
    """Return list of character dicts that look like collectives or species labels."""
    rows = conn.execute(
        "SELECT character_id, primary_name, character_type "
        "FROM characters "
        "WHERE character_type IN ('trolloc', 'myrddraal') "
        "ORDER BY primary_name"
    ).fetchall()

    flagged = []
    for r in rows:
        nn = norm(r["primary_name"])
        if nn in PRIMARY_NAME_ALLOWLIST:
            continue
        if _is_c(r["character_type"], nn):
            apps, rels, facs = dep_counts(conn, r["character_id"])
            flagged.append({
                "character_id":   r["character_id"],
                "primary_name":   r["primary_name"],
                "character_type": r["character_type"],
                "apps": apps, "rels": rels, "facs": facs,
            })
    return flagged


def check_d(conn):
    """Identity collisions: an alias whose normalised text equals a DIFFERENT
    character's primary_name. Surfaces disguise reveals and mononym/full-name
    duplicates for a human merge decision. Bucketed by alias_type.

    Collisions a human has reviewed and decided to keep are suppressed via the
    acknowledged_collisions table, keyed to the exact (owner_cid, other_cid,
    alias_norm) so a genuinely new collision still flags.

    Returns (flagged, n_suppressed): the flagged list and how many collisions
    were suppressed via acknowledged_collisions this run."""
    prim = {}
    for r in conn.execute("SELECT character_id, primary_name FROM characters"):
        prim[norm(r["primary_name"])] = (r["character_id"], r["primary_name"])
    # Reviewed-and-kept collisions; keyed to the exact pair + colliding alias so
    # only that specific collision is silenced, never a new one.
    acknowledged = {
        (r["owner_cid"], r["other_cid"], r["alias_norm"])
        for r in conn.execute(
            "SELECT owner_cid, other_cid, alias_norm "
            "FROM acknowledged_collisions")
    }
    flagged = []
    n_suppressed = 0
    for r in conn.execute(
        "SELECT a.character_id, a.alias_text, a.alias_norm, a.alias_type, "
        "c.primary_name FROM aliases a "
        "JOIN characters c ON c.character_id = a.character_id "
        "WHERE a.is_primary = 0"
    ):
        tgt = prim.get(r["alias_norm"])
        if tgt and tgt[0] != r["character_id"]:
            if (r["character_id"], tgt[0], r["alias_norm"]) in acknowledged:
                n_suppressed += 1
                continue
            bucket = {"disguise": "disguise", "given_name": "possible-duplicate",
                      "title": "title"}.get(r["alias_type"], r["alias_type"])
            flagged.append({
                "owner_id": r["character_id"], "owner": r["primary_name"],
                "alias": r["alias_text"], "alias_type": r["alias_type"],
                "other_id": tgt[0], "other": tgt[1], "bucket": bucket,
            })
    flagged.sort(key=lambda x: (x["bucket"], x["owner"]))
    return flagged, n_suppressed


def check_e(conn, threshold=0.88):
    """Fuzzy near-duplicate primary names (e.g. 'Ravhin'/'Rahvin'), excluding
    pairs already linked by an alias (one name is an alias of the other) and
    pairs a human has confirmed distinct via distinct_pairs.

    Returns (flagged, n_suppressed): the flagged list and how many distinct
    near-duplicate pairs were suppressed via distinct_pairs this run."""
    chars = conn.execute(
        "SELECT character_id, primary_name FROM characters").fetchall()
    by_norm = {norm(c["primary_name"]): (c["character_id"], c["primary_name"])
               for c in chars}
    # alias norms per character, to skip already-linked pairs
    owned = {}
    for r in conn.execute("SELECT character_id, alias_norm FROM aliases"):
        owned.setdefault(r["character_id"], set()).add(r["alias_norm"])
    # Pairs a human has confirmed are different people; never re-flag them.
    # Stored canonically as (cid_low < cid_high), matching the sorted key below.
    suppressed = {(r["cid_low"], r["cid_high"]) for r in conn.execute(
        "SELECT cid_low, cid_high FROM distinct_pairs")}
    names = list(by_norm.keys())
    seen, suppressed_hit, flagged = set(), set(), []
    for n in names:
        for m in difflib.get_close_matches(n, names, n=4, cutoff=threshold):
            if m == n:
                continue
            a, b = by_norm[n], by_norm[m]
            key = tuple(sorted((a[0], b[0])))
            # skip pairs confirmed distinct by a human (distinct_pairs)
            if key in suppressed:
                suppressed_hit.add(key)
                continue
            if key in seen:
                continue
            # skip if one is already an alias of the other
            if m in owned.get(a[0], ()) or n in owned.get(b[0], ()):
                continue
            seen.add(key)
            ratio = difflib.SequenceMatcher(None, n, m).ratio()
            flagged.append({"a_id": a[0], "a": a[1], "b_id": b[0], "b": b[1],
                            "ratio": ratio})
    flagged.sort(key=lambda x: -x["ratio"])
    return flagged, len(suppressed_hit)


def check_f(conn):
    """Non-character candidates: character_type 'other' rows with NO
    appearances, mentions, relationships, or factions — the empty-shell shape of
    a mis-extracted object/place/ship (Spray, Mafal Dadaranell). Advisory only."""
    flagged = []
    for r in conn.execute(
        "SELECT character_id, primary_name FROM characters "
        "WHERE character_type = 'other' ORDER BY primary_name"
    ):
        if norm(r["primary_name"]) in PRIMARY_NAME_ALLOWLIST:
            continue   # the Creator / the Dark One etc. are legit entities
        cid = r["character_id"]
        apps, rels, facs = dep_counts(conn, cid)
        mens = conn.execute(
            "SELECT COUNT(*) FROM mentions WHERE character_id = ?", (cid,)
        ).fetchone()[0]
        if apps == 0 and rels == 0 and facs == 0 and mens == 0:
            flagged.append({"character_id": cid, "primary_name": r["primary_name"]})
    return flagged


def check_g(conn):
    """Disguise-map consistency: validate each disguise_map row against this
    snapshot's reveal state.

    A reveal-disguise persona is a SEPARATE character row BEFORE its reveal book
    and is MERGED into the true-identity row (persona name kept as an
    alias_type='disguise' alias) FROM the reveal book onward. For each row this
    check determines the snapshot's book (max series_order in books) and asserts:
      - snapshot_book >= reveal_book (should be MERGED): no standalone character
        row normalises to persona_norm, AND a disguise alias_norm=persona_norm
        exists on true_cid.
      - snapshot_book <  reveal_book (should be SEPARATE): a standalone character
        row normalises to persona_norm, AND no such disguise alias exists on
        true_cid (it would be a spoiler leak).

    Returns (flagged, n_rows): violations and the total disguise_map row count.
    Absence of the table (older snapshot) means zero rows, not an error."""
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='disguise_map'"
    ).fetchone() is not None
    if not has_table:
        return [], 0

    rows = conn.execute(
        "SELECT persona_norm, true_cid, persona_name, true_name, reveal_book, "
        "persona_cid, note FROM disguise_map "
        "ORDER BY reveal_book, persona_name").fetchall()
    if not rows:
        return [], 0

    snapshot_book = conn.execute(
        "SELECT MAX(series_order) FROM books").fetchone()[0]

    # primary_name (normalised) -> (cid, primary_name); primary_name is UNIQUE.
    prim_by_norm = {}
    for c in conn.execute("SELECT character_id, primary_name FROM characters"):
        prim_by_norm.setdefault(
            norm(c["primary_name"]), (c["character_id"], c["primary_name"]))

    flagged = []
    for r in rows:
        pnorm = r["persona_norm"]
        true_cid = r["true_cid"]
        # A standalone persona row = a character (other than the true identity)
        # whose primary_name normalises to persona_norm.
        persona_row = prim_by_norm.get(pnorm)
        if persona_row is not None and persona_row[0] == true_cid:
            persona_row = None
        has_alias = conn.execute(
            "SELECT 1 FROM aliases WHERE character_id = ? AND alias_norm = ? "
            "AND alias_type = 'disguise'", (true_cid, pnorm)).fetchone() is not None

        problems = []
        if snapshot_book is not None and snapshot_book >= r["reveal_book"]:
            expected = "merged"
            if persona_row is not None:
                problems.append(
                    f"persona still exists as separate row past reveal "
                    f"(cid={persona_row[0]} \"{persona_row[1]}\")")
            if not has_alias:
                problems.append(
                    f"disguise alias missing on true identity "
                    f"(cid={true_cid} \"{r['true_name']}\")")
        else:
            expected = "separate"
            if persona_row is None:
                problems.append(
                    f"persona row missing before reveal "
                    f"(expected a separate \"{r['persona_name']}\" row)")
            if has_alias:
                problems.append(
                    f"disguise alias present before reveal (spoiler leak) on "
                    f"cid={true_cid} \"{r['true_name']}\"")

        if problems:
            flagged.append({
                "persona_name":  r["persona_name"],
                "true_name":     r["true_name"],
                "true_cid":      true_cid,
                "reveal_book":   r["reveal_book"],
                "snapshot_book": snapshot_book,
                "expected":      expected,
                "problems":      problems,
            })
    return flagged, len(rows)


def check_h(conn):
    """Article-only duplicate aliases: the same character carries both 'the X'
    and a bare 'X'. The bare form should collapse into the 'the' form (see
    cleanup_aliases.py). Read-only; lists the pairs for review."""
    by_cid = {}          # cid -> {alias_norm: alias_text}
    primary = {}
    for r in conn.execute("SELECT character_id, primary_name FROM characters"):
        primary[r["character_id"]] = r["primary_name"]
    for r in conn.execute(
        "SELECT character_id, alias_text, alias_norm FROM aliases"
    ):
        by_cid.setdefault(r["character_id"], {})[r["alias_norm"]] = r["alias_text"]
    flagged = []
    for cid, norms in by_cid.items():
        for n, text in norms.items():
            if n.startswith("the ") and n[4:] in norms:
                flagged.append({
                    "character_id": cid,
                    "primary_name": primary.get(cid, "?"),
                    "the_form": text,
                    "bare_form": norms[n[4:]],
                })
    flagged.sort(key=lambda x: x["primary_name"])
    return flagged


def check_i(conn):
    """Rank-decorated duplicate aliases: a droppable alias whose rank/article-
    stripped core is a subset of the character's own name tokens ('Lord
    Agelmar', 'Verin Sedai', 'Mistress Mathwin'). Read-only; lists them for
    review (cleanup_aliases.py auto-drops these)."""
    name_toks = {}       # cid -> identity token set (primary + given_name cores)
    primary = {}
    for r in conn.execute(
        "SELECT character_id, primary_name FROM characters"
    ):
        primary[r["character_id"]] = r["primary_name"]
    for r in conn.execute(
        "SELECT character_id, alias_norm FROM aliases "
        "WHERE alias_type IN ('primary', 'given_name')"
    ):
        name_toks.setdefault(r["character_id"], set()).update(
            strip_titles(r["alias_norm"]).split())
    flagged = []
    for r in conn.execute(
        "SELECT character_id, alias_text, alias_norm, alias_type FROM aliases "
        "WHERE alias_type IN ('title', 'epithet', 'nickname')"
    ):
        nts = name_toks.get(r["character_id"], set())
        if nts and is_rank_decorated_redundant(r["alias_norm"], nts):
            flagged.append({
                "character_id": r["character_id"],
                "primary_name": primary.get(r["character_id"], "?"),
                "alias_text": r["alias_text"],
                "alias_type": r["alias_type"],
            })
    flagged.sort(key=lambda x: x["primary_name"])
    return flagged


# ── LLM advisory helpers ──────────────────────────────────────────────────────

def _get_first_chapter(conn, character_id):
    """Return a Row for the character's first chapter, or None."""
    # Prefer the first_chapter_id stored on the characters row.
    row = conn.execute("""
        SELECT ch.chapter_id, ch.title, ch.full_text
          FROM characters c
          JOIN chapters ch ON ch.chapter_id = c.first_chapter_id
         WHERE c.character_id = ?
    """, (character_id,)).fetchone()
    if row:
        return row
    # Fall back to the earliest appearance.
    row = conn.execute("""
        SELECT ch.chapter_id, ch.title, ch.full_text
          FROM appearances a
          JOIN chapters ch ON ch.chapter_id = a.chapter_id
         WHERE a.character_id = ?
         ORDER BY ch.chapter_id ASC
         LIMIT 1
    """, (character_id,)).fetchone()
    return row


_ADVISORY_PROMPT = """\
You are reviewing a single character-database entry for a Wheel of Time
character directory. A data-hygiene audit has flagged this entry as
potentially problematic.

FLAGGED ENTRY
  character_id : {character_id}
  primary_name : {primary_name}
  character_type: {character_type}

CHAPTER WHERE THIS CHARACTER FIRST APPEARS
  Title: {chapter_title}

CHAPTER TEXT ({text_limit} character limit shown below):
{chapter_text}

YOUR TASK
Based ONLY on the chapter text above, decide whether this database entry
should be kept or removed.

Rules you must follow:
  - Judge ONLY from what the chapter text above shows.
  - Do NOT invent facts or rely on any knowledge of the broader series.
  - KEEP     : the entity has individual presence in the chapter — distinct
               actions, dialogue, or traits that make it more than a
               background mention.
  - REMOVE   : this is a generic background element with no individual
               identity in the chapter text.
  - UNCERTAIN: the chapter text does not give enough information to decide.

Respond with exactly this format on a single line:
VERDICT: [KEEP|REMOVE|UNCERTAIN] — [one sentence reason citing the text]
"""


def llm_advisory(entry, chapter_title, chapter_text):
    """Call the Claude API for a keep-or-remove advisory. Returns a string.

    The result is purely advisory and does not affect what the script does.
    """
    try:
        import anthropic
    except ImportError:
        return "ERROR: anthropic package not installed (pip install anthropic)."

    excerpt = (chapter_text or "")[:LLM_TEXT_LIMIT]
    prompt = _ADVISORY_PROMPT.format(
        character_id=entry["character_id"],
        primary_name=entry["primary_name"],
        character_type=entry["character_type"],
        chapter_title=chapter_title,
        text_limit=LLM_TEXT_LIMIT,
        chapter_text=excerpt,
    )
    try:
        client = anthropic.Anthropic()
        resp = client.messages.create(
            model=MODEL,
            max_tokens=120,
            messages=[{"role": "user", "content": prompt}],
        )
        return "".join(b.text for b in resp.content if b.type == "text").strip()
    except Exception as exc:
        return f"ERROR calling API: {exc}"


# ── Report printing ───────────────────────────────────────────────────────────

def _print_char_row(r):
    print(f"  character_id={r['character_id']}  "
          f"\"{r['primary_name']}\"  [{r['character_type']}]")
    print(_dep_line(r["apps"], r["rels"], r["facs"]))


# ── Detail-mode and chapter-context helpers ───────────────────────────────────

def _resolve_chapter(conn, chapter_id):
    """Return 'Bk1/Ch14 "Title"' for a chapter_id, or a descriptive fallback."""
    if chapter_id is None:
        return "(null)"
    row = conn.execute("""
        SELECT ch.chapter_number, ch.title, b.series_order
          FROM chapters ch
          JOIN books b ON b.book_id = ch.book_id
         WHERE ch.chapter_id = ?
    """, (chapter_id,)).fetchone()
    if not row:
        return f"(chapter_id={chapter_id} not found in db)"
    return f"Bk{row['series_order']}/Ch{row['chapter_number']} \"{row['title']}\""


def _char_appearances_list(conn, character_id):
    """Return compact chapter labels for every chapter this character appears in.

    Format matches the extraction-file naming convention: b1_c14, b2_c3, etc.
    Ordered by book then chapter number.
    """
    rows = conn.execute("""
        SELECT b.series_order, ch.chapter_number
          FROM appearances ap
          JOIN chapters ch ON ch.chapter_id = ap.chapter_id
          JOIN books b ON b.book_id = ch.book_id
         WHERE ap.character_id = ?
         ORDER BY b.series_order, ch.chapter_number
    """, (character_id,)).fetchall()
    return [f"b{r['series_order']}_c{r['chapter_number']}" for r in rows]


def _print_char_row_with_chapters(conn, r):
    """Print the standard audit row, then add first_chapter_id and appearance list.

    Calls _print_char_row() first so its output is preserved exactly, then
    appends two lines: the resolved first_chapter_id pointer from the characters
    table, and the full list of chapters where this character actually has an
    appearances row (both from appearances joined to chapters/books).

    The two-source comparison is intentional: a mismatch between first_chapter_id
    and the earliest appearance chapter is itself a useful signal.
    """
    _print_char_row(r)
    # first_chapter_id is not in the check dicts; fetch it with a targeted query.
    fch_row = conn.execute(
        "SELECT first_chapter_id FROM characters WHERE character_id = ?",
        (r["character_id"],),
    ).fetchone()
    first_ch_id = fch_row["first_chapter_id"] if fch_row else None
    print(f"    first_chapter_id: {_resolve_chapter(conn, first_ch_id)}")
    chaps = _char_appearances_list(conn, r["character_id"])
    if chaps:
        print(f"    appears in: {', '.join(chaps)}")
    else:
        print("    appears in: (no appearance rows)")


# Column order mirrors schema.sql declaration order for the characters table.
_CHAR_COLS = (
    "character_id", "primary_name", "character_type", "nationality",
    "physical_traits", "age", "filiations", "associations", "personality",
    "description", "first_chapter_id", "created_at", "updated_at",
)


def print_detail(conn, character_id):
    """Print a complete read-only dossier for a single character.

    Covers every row in every table that references this character_id:
    the characters row itself, all aliases, all appearances (with resolved
    chapter context), all relationships (with the other party named), and
    all faction memberships.  Nothing is truncated.  This is the pre-deletion
    checklist: run it to see exactly what dependent data would be orphaned.
    """
    char = conn.execute(
        "SELECT * FROM characters WHERE character_id = ?",
        (character_id,),
    ).fetchone()
    if not char:
        sys.exit(
            f"No character with character_id={character_id} found in the database."
        )

    print()
    print(_SEP2)
    print(f"  CHARACTER DOSSIER  --  character_id={character_id}")
    print(_SEP2)

    # ── characters row ────────────────────────────────────────────────────────
    print()
    _header("CHARACTERS ROW ")
    for col in _CHAR_COLS:
        if col == "first_chapter_id":
            val = char[col]
            resolved = _resolve_chapter(conn, val)
            print(f"  {'first_chapter_id':<18}: {val}  {resolved}")
        else:
            val = char[col]
            print(f"  {col:<18}: {val if val is not None else '(null)'}")

    # ── aliases ───────────────────────────────────────────────────────────────
    aliases = conn.execute("""
        SELECT alias_id, alias_text, alias_norm, alias_type, is_primary, notes
          FROM aliases
         WHERE character_id = ?
         ORDER BY is_primary DESC, alias_type, alias_text
    """, (character_id,)).fetchall()
    print()
    _header(f"ALIASES ({len(aliases)}) ")
    if aliases:
        for a in aliases:
            primary_flag = "  [PRIMARY]" if a["is_primary"] else ""
            print(f"  alias_id={a['alias_id']}  "
                  f"\"{a['alias_text']}\"{primary_flag}")
            print(f"    alias_norm={a['alias_norm']}"
                  f"  type={a['alias_type']}"
                  f"  is_primary={a['is_primary']}")
            if a["notes"]:
                print(f"    notes: {a['notes']}")
    else:
        print("  (none)")

    # ── appearances ───────────────────────────────────────────────────────────
    apps = conn.execute("""
        SELECT ap.appearance_id, ap.name_used, ap.whereabouts,
               ap.notable_actions, ap.alliances_shown, ap.demeanor,
               ch.chapter_id, ch.chapter_number, ch.title AS ch_title,
               b.series_order, b.title AS book_title
          FROM appearances ap
          JOIN chapters ch ON ch.chapter_id = ap.chapter_id
          JOIN books b ON b.book_id = ch.book_id
         WHERE ap.character_id = ?
         ORDER BY b.series_order, ch.chapter_number
    """, (character_id,)).fetchall()
    print()
    _header(f"APPEARANCES ({len(apps)}) ")
    if apps:
        for ap in apps:
            print(f"  [Bk{ap['series_order']} Ch{ap['chapter_number']}:"
                  f" \"{ap['ch_title']}\"]")
            print(f"  name_used       : {ap['name_used'] or '(null)'}")
            print(f"  whereabouts     : {ap['whereabouts'] or '(null)'}")
            print(f"  notable_actions : {ap['notable_actions'] or '(null)'}")
            print(f"  alliances_shown : {ap['alliances_shown'] or '(null)'}")
            print(f"  demeanor        : {ap['demeanor'] or '(null)'}")
            print()
    else:
        print("  (none)")
        print()

    # ── relationships ─────────────────────────────────────────────────────────
    # The CASE expression resolves the "other" end of each edge regardless of
    # which column this character's id sits in.
    rels = conn.execute("""
        SELECT r.relationship_id, r.relationship_type, r.directed,
               r.description, r.first_chapter_id,
               CASE WHEN r.character_a = ? THEN r.character_b
                    ELSE r.character_a END AS other_id,
               c.primary_name AS other_name,
               ch.chapter_number AS first_ch_num,
               ch.title         AS first_ch_title,
               b.series_order   AS first_bk
          FROM relationships r
          JOIN characters c
            ON c.character_id = (CASE WHEN r.character_a = ?
                                       THEN r.character_b
                                       ELSE r.character_a END)
          LEFT JOIN chapters ch ON ch.chapter_id = r.first_chapter_id
          LEFT JOIN books    b  ON b.book_id = ch.book_id
         WHERE r.character_a = ? OR r.character_b = ?
         ORDER BY r.relationship_type, c.primary_name
    """, (character_id, character_id, character_id, character_id)).fetchall()
    print()
    _header(f"RELATIONSHIPS ({len(rels)}) ")
    if rels:
        for r in rels:
            directed_str = "directed" if r["directed"] else "undirected"
            print(f"  [{r['relationship_type']} / {directed_str}]")
            print(f"  other party     : character_id={r['other_id']}"
                  f"  \"{r['other_name']}\"")
            desc = r["description"] or "(null)"
            print(f"  description     : {desc}")
            if r["first_ch_num"] is not None:
                print(f"  first chapter   : Bk{r['first_bk']}/Ch{r['first_ch_num']}"
                      f" \"{r['first_ch_title']}\"")
            else:
                print("  first chapter   : (null)")
            print()
    else:
        print("  (none)")
        print()

    # ── factions ──────────────────────────────────────────────────────────────
    factions = conn.execute("""
        SELECT f.name AS faction_name, f.faction_type,
               cf.role, cf.notes, cf.first_chapter_id,
               ch.chapter_number AS first_ch_num,
               ch.title          AS first_ch_title,
               b.series_order    AS first_bk
          FROM character_factions cf
          JOIN factions f ON f.faction_id = cf.faction_id
          LEFT JOIN chapters ch ON ch.chapter_id = cf.first_chapter_id
          LEFT JOIN books    b  ON b.book_id = ch.book_id
         WHERE cf.character_id = ?
         ORDER BY f.name
    """, (character_id,)).fetchall()
    print()
    _header(f"FACTIONS ({len(factions)}) ")
    if factions:
        for f in factions:
            print(f"  \"{f['faction_name']}\"  [{f['faction_type']}]")
            print(f"  role: {f['role']}")
            if f["first_ch_num"] is not None:
                print(f"  first chapter: Bk{f['first_bk']}/Ch{f['first_ch_num']}"
                      f" \"{f['first_ch_title']}\"")
            else:
                print("  first chapter: (null)")
            if f["notes"]:
                print(f"  notes: {f['notes']}")
            print()
    else:
        print("  (none)")
        print()


def check_k(conn):
    """Fuller-name duplicates: a primary name that is a strict proper-name
    extension of ANOTHER character's primary name ('Blaeric Negina' next to
    'Blaeric', 'Careane Fransi' next to 'Careane'), with no alias linking the
    two and no distinct_pairs suppression. The matcher creates these when the
    extractor marks the full-name form as a new character. Same character_type
    only (a wolf 'Thunder Mist' never pairs with a horse 'Mist'; a human pair
    that is genuinely two people is suppressed via distinct_pairs).
    Returns (flagged, n_suppressed)."""
    rows = conn.execute(
        "SELECT character_id, primary_name, character_type FROM characters").fetchall()
    alias_norms = {}
    for r in conn.execute("SELECT character_id, alias_norm FROM aliases"):
        alias_norms.setdefault(r["character_id"], set()).add(r["alias_norm"])
    suppressed = {(r["cid_low"], r["cid_high"]) for r in conn.execute(
        "SELECT cid_low, cid_high FROM distinct_pairs")}
    # index single-token-ish primaries by their first cleaned token for speed
    by_tok = {}
    for r in rows:
        for t in set(strip_titles(norm(r["primary_name"])).split()):
            by_tok.setdefault(t, []).append(r)
    flagged, n_sup, seen = [], 0, set()
    for long_ in rows:
        toks = set(strip_titles(norm(long_["primary_name"])).split())
        if len(toks) < 2:
            continue
        cands = {c["character_id"]: c for t in toks for c in by_tok.get(t, [])}
        for short in cands.values():
            if short["character_id"] == long_["character_id"]:
                continue
            if short["character_type"] != long_["character_type"]:
                continue
            if not is_fuller_proper_name(long_["primary_name"], short["primary_name"]):
                continue
            # given-name rule: the long name must START with the short one.
            # A surname-only row ('Lewin', 'Mistress Ayellin') legitimately
            # sits beside every family member and is not a duplicate.
            s_toks = strip_titles(norm(short["primary_name"])).split()
            l_toks = strip_titles(norm(long_["primary_name"])).split()
            if l_toks[:len(s_toks)] != s_toks:
                continue
            key = tuple(sorted((short["character_id"], long_["character_id"])))
            if key in seen:
                continue
            seen.add(key)
            if key in suppressed:
                n_sup += 1
                continue
            # already linked: the short name is an alias of the long row or
            # the long name is an alias of the short row
            if norm(short["primary_name"]) in alias_norms.get(long_["character_id"], set()) \
               or norm(long_["primary_name"]) in alias_norms.get(short["character_id"], set()):
                continue
            flagged.append((short, long_))
    return flagged, n_sup


def check_l(conn):
    """Rows with no chapter evidence: a character of ANY character_type with
    zero appearances AND zero mentions. Nothing then records which chapter the
    row came from and the profile's thread is blank. The usual cause is a
    name in an extraction's `characters` list that got neither an appearance
    nor a mention (backfill_evidence.py repairs that from the saved JSON);
    the rest are review-queue resolutions and rows whose only trace is a
    character_factions.first_chapter_id. Allow-listed names are spared.
    Check F stays as the stricter 'other'-type empty-shell test."""
    flagged = []
    for r in conn.execute(
        "SELECT c.character_id, c.primary_name, c.character_type "
        "FROM characters c "
        "WHERE NOT EXISTS (SELECT 1 FROM appearances a "
        "                  WHERE a.character_id = c.character_id) "
        "  AND NOT EXISTS (SELECT 1 FROM mentions m "
        "                  WHERE m.character_id = c.character_id) "
        "ORDER BY c.character_id"
    ):
        if norm(r["primary_name"]) in PRIMARY_NAME_ALLOWLIST:
            continue
        cid = r["character_id"]
        _apps, rels, facs = dep_counts(conn, cid)
        fch = conn.execute(
            "SELECT cf.first_chapter_id FROM character_factions cf "
            "JOIN chapters ch ON ch.chapter_id = cf.first_chapter_id "
            "JOIN books b ON b.book_id = ch.book_id "
            "WHERE cf.character_id = ? "
            "ORDER BY b.series_order, ch.chapter_number LIMIT 1", (cid,)
        ).fetchone()
        flagged.append({
            "character_id": cid,
            "primary_name": r["primary_name"],
            "character_type": r["character_type"],
            "rels": rels,
            "facs": facs,
            "faction_chapter": _resolve_chapter(conn, fch[0]) if fch else None,
        })
    return flagged


def check_j(conn, db_path):
    """Book slot/label integrity (migration 004): every books row has a
    well-formed slot and a non-empty label, slots are unique, series_order is
    strictly increasing in book_id order (reading order), and the audited file
    is named db/wot_{slot}.db after the row with the highest series_order.
    Returns a list of problem strings (empty = clean). A snapshot without the
    slot column reports one problem telling you to run migration 004."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(books)")}
    if "slot" not in cols or "label" not in cols:
        return ["books.slot/label columns missing: run "
                "python scripts/apply_migration.py --migration 004 --commit"]
    rows = conn.execute(
        "SELECT book_id, series_order, slot, label, title FROM books "
        "ORDER BY series_order").fetchall()
    problems = []
    seen = set()
    for r in rows:
        slot, label = r["slot"], r["label"]
        if not slot or not SLOT_RE.match(slot):
            problems.append(f"order {r['series_order']} ({r['title']}): bad slot {slot!r}")
        elif slot in seen:
            problems.append(f"duplicate slot {slot!r}")
        seen.add(slot)
        if not label or not label.strip():
            problems.append(f"order {r['series_order']} ({r['title']}): empty label")
    if rows:
        top = rows[-1]
        file_slot = slot_from_filename(db_path)
        if file_slot is not None and file_slot != top["slot"]:
            problems.append(
                f"file is wot_{file_slot}.db but the highest-order book row is "
                f"slot {top['slot']!r} (order {top['series_order']})")
    return problems


def main():
    ap = argparse.ArgumentParser(
        description="Read-only hygiene audit for the WoT character database.",
    )
    ap.add_argument(
        "--with-llm", action="store_true",
        help="Add Claude API advisory suggestions for ambiguous flagged rows "
             "(requires ANTHROPIC_API_KEY).",
    )
    ap.add_argument(
        "--detail", type=int, metavar="CHARACTER_ID",
        help="Print a complete read-only dossier for one character and exit. "
             "Skips the full audit and the backup step.",
    )
    ap.add_argument(
        "--db", metavar="PATH",
        help="Path to the SQLite database file to audit. "
             "Defaults to db/wot.db (the live ingestion database).",
    )
    args = ap.parse_args()

    # ── Resolve DB/BAK paths ──────────────────────────────────────────────────
    # With --db, audit that file. Without it, default to the LATEST per-book
    # snapshot — the one whose books table reaches the highest series_order —
    # not the stale scratch db/wot.db. Slot names (wot_newspring.db) carry no
    # ordering, so the order is read from inside each candidate file.
    global DB_PATH, BAK_PATH
    if args.db is None:
        snaps = []
        for p in glob.glob(os.path.join(os.path.dirname(__file__), "..", "db",
                                        "wot_*.db")):
            if slot_from_filename(p) is None:
                continue
            try:
                c = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
                top = c.execute("SELECT MAX(series_order) FROM books").fetchone()[0]
                c.close()
            except sqlite3.Error:
                continue
            if top is not None:
                snaps.append((top, p))
        if snaps:
            args.db = sorted(snaps)[-1][1]
    if args.db is not None:
        DB_PATH = args.db
        BAK_PATH = args.db + ".pre-hygiene.bak"

    # ── Detail mode: read-only dossier for one character, then exit ───────────
    # Intentionally placed before the --with-llm check and the backup step.
    # --detail is a pure viewer; it does not imply any upcoming cleanup action.
    if args.detail is not None:
        conn = open_db()
        print_detail(conn, args.detail)
        conn.close()
        return

    if args.with_llm and not os.environ.get("ANTHROPIC_API_KEY"):
        sys.exit(
            "--with-llm requires the ANTHROPIC_API_KEY environment variable.\n"
            "Set it with:  export ANTHROPIC_API_KEY=sk-..."
        )

    # ── Step 0: ensure suppression/registry tables, then backup ───────────────
    # distinct_pairs (Check E), acknowledged_collisions (Check D), and
    # disguise_map (Check G) may be absent on snapshots created before those
    # features. Create them (empty) via a separate writable connection BEFORE
    # open_db()'s strict read-only connection, so the checks can read them.
    # open_db() itself stays ro.
    ensure_distinct_pairs_table()
    ensure_acknowledged_collisions_table()
    ensure_disguise_map_table()
    take_backup()

    # ── Open DB in strict read-only mode ──────────────────────────────────────
    conn = open_db()

    char_count  = conn.execute("SELECT COUNT(*) FROM characters").fetchone()[0]
    alias_count = conn.execute("SELECT COUNT(*) FROM aliases").fetchone()[0]

    print()
    print(_SEP2)
    print("  WoT CHARACTER DIRECTORY -- HYGIENE AUDIT")
    print(f"  {char_count} characters  |  {alias_count} aliases")
    print(_SEP2)
    print()

    # ── Check A ───────────────────────────────────────────────────────────────
    a_rows = check_a(conn)

    _header("CHECK A: GENERIC ALIASES ")
    print("Aliases whose entire normalised text is a generic form of address.")
    print("These pollute the matching index and should be removed from aliases.")
    print()
    if a_rows:
        for r in a_rows:
            print(f"  alias_id={r['alias_id']}  "
                  f"\"{r['alias_text']}\"  [{r['alias_type']}]")
            print(f"    -> character_id={r['character_id']}"
                  f"  \"{r['primary_name']}\"")
        print()
    else:
        print("  (none found)")
        print()

    # ── Check B1 ──────────────────────────────────────────────────────────────
    b1_rows, b2_rows = check_b(conn)

    _header("CHECK B1: TITLE / GROUP PRIMARY NAMES ")
    print("Primary names that look like formal titles or group/organisation names")
    print("rather than individual character names.  Allow-listed names are spared.")
    print()
    if b1_rows:
        for r in b1_rows:
            _print_char_row_with_chapters(conn, r)
        print()
    else:
        print("  (none found)")
        print()

    # ── Likely renames sub-section ────────────────────────────────────────────
    rename_candidates = [r for r in b1_rows if r["apps"] > 2]
    _header("LIKELY RENAMES, NOT REMOVALS ")
    print("Heuristic: a B1 character with more than 2 appearances is almost")
    print("certainly a real character with a wrong primary_name, not a row to")
    print("delete.  Resolve by finding the proper name and updating primary_name.")
    print()
    if rename_candidates:
        for r in rename_candidates:
            print(f"  character_id={r['character_id']}  \"{r['primary_name']}\""
                  f"  [{r['character_type']}]  --  {r['apps']} appearances")
        print()
    else:
        print("  (none -- all B1 rows have 2 or fewer appearances)")
        print()

    # ── Check B2 ──────────────────────────────────────────────────────────────
    _header("CHECK B2: DESCRIPTOR PLACEHOLDERS ")
    print("Primary names that look like extractor-invented placeholders for")
    print("unnamed walk-on characters.  Each may or may not deserve a row.")
    print()
    if b2_rows:
        for r in b2_rows:
            _print_char_row_with_chapters(conn, r)
        print()
    else:
        print("  (none found)")
        print()

    # ── Check C ───────────────────────────────────────────────────────────────
    c_rows = check_c(conn)

    _header("CHECK C: NON-INDIVIDUAL CHARACTER ROWS ")
    print("Rows whose character_type and name together suggest a collective,")
    print("species label, or generic creature rather than a named individual.")
    print("(Named individuals like Narg are not flagged.)")
    print()
    if c_rows:
        for r in c_rows:
            _print_char_row_with_chapters(conn, r)
        print()
    else:
        print("  (none found)")
        print()

    # ── Check D ───────────────────────────────────────────────────────────────
    d_rows, d_suppressed = check_d(conn)
    _header("CHECK D: IDENTITY COLLISIONS (alias == another primary_name) ")
    print("An alias that equals a different character's primary name. Disguise")
    print("reveals and mononym/full-name duplicates surface here for a human")
    print("merge decision (the matcher deliberately does not auto-merge these).")
    print(f"({d_suppressed} collision(s) suppressed via acknowledged_collisions)")
    print()
    if d_rows:
        for r in d_rows:
            print(f"  [{r['bucket']}] \"{r['alias']}\" [{r['alias_type']}] on "
                  f"cid={r['owner_id']} \"{r['owner']}\"  ==  primary of "
                  f"cid={r['other_id']} \"{r['other']}\"")
        print()
    else:
        print("  (none found)")
        print()

    # ── Check E ───────────────────────────────────────────────────────────────
    e_rows, e_suppressed = check_e(conn)
    _header("CHECK E: FUZZY NEAR-DUPLICATE PRIMARY NAMES ")
    print("Pairs of primary names that are >=88% similar and not already linked")
    print("by an alias (catches misspellings like 'Ravhin'/'Rahvin').")
    print(f"({e_suppressed} pair(s) suppressed via distinct_pairs)")
    print()
    if e_rows:
        for r in e_rows:
            print(f"  {r['ratio']:.0%}  cid={r['a_id']} \"{r['a']}\"  ~  "
                  f"cid={r['b_id']} \"{r['b']}\"")
        print()
    else:
        print("  (none found)")
        print()

    # ── Check F ───────────────────────────────────────────────────────────────
    f_rows = check_f(conn)
    _header("CHECK F: NON-CHARACTER CANDIDATES ")
    print("character_type 'other' rows with no appearances/mentions/relationships/")
    print("factions — the empty-shell shape of a mis-extracted object/place/ship.")
    print()
    if f_rows:
        for r in f_rows:
            print(f"  cid={r['character_id']}  \"{r['primary_name']}\"")
        print()
    else:
        print("  (none found)")
        print()

    # ── Check G ───────────────────────────────────────────────────────────────
    g_rows, g_count = check_g(conn)
    _header("CHECK G: DISGUISE MAP CONSISTENCY ")
    print("Validates reveal-disguise data: a persona is a SEPARATE row before its")
    print("reveal book and MERGED (persona kept as a 'disguise' alias on the true")
    print("identity) from the reveal book on. Flags any snapshot that disagrees.")
    print(f"({g_count} row(s) in disguise_map)")
    print()
    if g_rows:
        for r in g_rows:
            print(f"  \"{r['persona_name']}\" -> \"{r['true_name']}\"  "
                  f"(cid={r['true_cid']}, reveal Bk{r['reveal_book']}; snapshot "
                  f"Bk{r['snapshot_book']}, expected {r['expected']})")
            for p in r["problems"]:
                print(f"      - {p}")
        print()
    else:
        print("  (all consistent)")
        print()

    # ── Check H ───────────────────────────────────────────────────────────────
    h_rows = check_h(conn)
    _header("CHECK H: ARTICLE-ONLY DUPLICATE ALIASES ")
    print("A character carrying both 'the X' and a bare 'X'. The bare form should")
    print("collapse into the 'the' form (cleanup_aliases.py does this).")
    print()
    if h_rows:
        for r in h_rows:
            print(f"  cid={r['character_id']} \"{r['primary_name']}\": "
                  f"\"{r['the_form']}\"  vs  \"{r['bare_form']}\"")
        print()
    else:
        print("  (none found)")
        print()

    # ── Check I ───────────────────────────────────────────────────────────────
    i_rows = check_i(conn)
    _header("CHECK I: RANK-DECORATED DUPLICATE ALIASES ")
    print("An alias that is just the character's own name wearing rank/article")
    print("decoration ('Lord Agelmar', 'Verin Sedai', 'Mistress Mathwin').")
    print()
    if i_rows:
        for r in i_rows:
            print(f"  cid={r['character_id']} \"{r['primary_name']}\": "
                  f"\"{r['alias_text']}\" [{r['alias_type']}]")
        print()
    else:
        print("  (none found)")
        print()

    # ── Check K ───────────────────────────────────────────────────────────────
    k_rows, k_sup = check_k(conn)
    _header("CHECK K: FULLER-NAME DUPLICATE ROWS ")
    print("A primary name that strictly extends another row's primary name of the")
    print("same type ('Blaeric Negina' next to 'Blaeric') with no alias linking")
    print("them: usually the same person created twice. Merge (canonical = the")
    print("older row, --duplicate-alias-type given_name) or suppress via")
    print("distinct_pairs if they are two people.")
    if k_sup:
        print(f"({k_sup} pair(s) suppressed via distinct_pairs)")
    print()
    if k_rows:
        for short, long_ in k_rows:
            print(f"  cid={short['character_id']} \"{short['primary_name']}\"  <->  "
                  f"cid={long_['character_id']} \"{long_['primary_name']}\"  [{short['character_type']}]")
        print()
    else:
        print("  (none found)")
        print()

    # ── Check L ───────────────────────────────────────────────────────────────
    l_rows = check_l(conn)
    _header("CHECK L: ROWS WITH NO CHAPTER EVIDENCE ")
    print("A character (any type) with no appearance and no mention in any chapter,")
    print("so nothing records where the row came from and its thread is blank.")
    print("scripts/backfill_evidence.py recovers the ones the saved extraction JSON")
    print("still lists; the remainder need a human look (review-queue resolutions,")
    print("names the text never uses).")
    print()
    if l_rows:
        for r in l_rows:
            print(f"  cid={r['character_id']}  \"{r['primary_name']}\"  "
                  f"[{r['character_type']}]  {r['rels']} relationship(s), "
                  f"{r['facs']} faction link(s); faction first chapter: "
                  f"{r['faction_chapter'] or '(none)'}")
        print()
    else:
        print("  (none found)")
        print()

    # ── Check J ───────────────────────────────────────────────────────────────
    j_rows = check_j(conn, DB_PATH)
    _header("CHECK J: BOOK SLOT / LABEL INTEGRITY ")
    print("books.slot (storage identity, wot_{slot}.db) and books.label (display)")
    print("must be present, well-formed and unique; the file name must match the")
    print("highest-order book's slot.")
    print()
    if j_rows:
        for msg in j_rows:
            print(f"  {msg}")
        print()
    else:
        print("  (none found)")
        print()

    # ── LLM advisory ──────────────────────────────────────────────────────────
    if args.with_llm:
        # Ambiguous = B2 rows (walk-on placeholders: could be meaningful)
        #           + B1 rows that have at least one appearance (worth checking)
        # NOT ambiguous: C rows (clearly collective/species labels)
        # NOT ambiguous: B1 rows with zero appearances (dead data, obvious)
        ambiguous = list(b2_rows) + [r for r in b1_rows if r["apps"] > 0]

        print()
        _header("ADVISORY (--with-llm) ")
        print("Claude's keep-or-remove suggestion for each ambiguous flagged row.")
        print("THIS IS ADVISORY ONLY.  The script has not modified the database.")
        print()

        if not ambiguous:
            print("  (no ambiguous rows identified for LLM review)")
            print()
        else:
            for r in ambiguous:
                ch = _get_first_chapter(conn, r["character_id"])
                print(f"  character_id={r['character_id']}"
                      f"  \"{r['primary_name']}\"")
                if not ch:
                    print("    first chapter: (none found)")
                    print("    ADVISORY: UNCERTAIN — no chapter text available.")
                    print()
                    continue
                print(f"    first chapter: \"{ch['title']}\"")
                verdict = llm_advisory(r, ch["title"], ch["full_text"])
                # Indent multi-line verdicts consistently.
                indented = verdict.replace("\n", "\n    ")
                print(f"    ADVISORY: {indented}")
                print()

    # ── Summary ───────────────────────────────────────────────────────────────
    unique_chars = len({
        r["character_id"]
        for lst in (b1_rows, b2_rows, c_rows)
        for r in lst
    })

    print(_SEP2)
    print("  SUMMARY")
    print(_SEP2)
    print(f"  Check A  - generic aliases:          {len(a_rows):4d} flagged")
    print(f"  Check B1 - title/group names:        {len(b1_rows):4d} flagged")
    print(f"  Check B2 - placeholder names:        {len(b2_rows):4d} flagged")
    print(f"  Check C  - non-individual rows:      {len(c_rows):4d} flagged")
    print(f"  Check D  - identity collisions:      {len(d_rows):4d} flagged")
    print(f"  Check E  - fuzzy near-duplicates:    {len(e_rows):4d} flagged")
    print(f"  Check F  - non-character candidates: {len(f_rows):4d} flagged")
    print(f"  Check G  - disguise map issues:      {len(g_rows):4d} flagged")
    print(f"  Check H  - article-only dup aliases: {len(h_rows):4d} flagged")
    print(f"  Check I  - rank-decorated dup aliases:{len(i_rows):4d} flagged")
    print(f"  Check J  - book slot/label issues:   {len(j_rows):4d} flagged")
    print(f"  Check K  - fuller-name duplicate rows:{len(k_rows):4d} flagged")
    print(f"  Check L  - no chapter evidence:      {len(l_rows):4d} flagged")
    print(f"  Unique characters to review (B+C):   {unique_chars:4d}")
    print()
    print("  Action: review the above and edit wot.db directly.")
    print("  This script has not modified the database.")
    print()

    conn.close()


if __name__ == "__main__":
    main()

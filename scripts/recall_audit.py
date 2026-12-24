#!/usr/bin/env python3
"""
recall_audit.py - READ-ONLY audit for character references the extractor
missed entirely (docs/recall_audit_spec.md).

The extractor sometimes skips a character: no `characters` entry, no
appearance, no mention. reconcile, the evidence guard and hygiene all work
from what the extractor listed, so nothing downstream can notice. This tool
reads the ground truth, `chapters.full_text`, and PROPOSES candidates. It never
decides and never writes to the database (the DB is opened with mode=ro). A
human decision file (data/recall_decisions_<slot>.json) drives every write,
through scripts/apply_recall.py.

    python scripts/recall_audit.py --db db/wot_book11.db --book book11
    python scripts/recall_audit.py --db db/wot_book11.db --all-books

Output: a console summary plus data/recall_candidates_<slot>.json (UTF-8).
The candidate file contains book-text snippets: it is gitignored and must
never be committed or exported.

TERM INDEX. For every character the match terms are its primary name and its
aliases of type `primary` or `given_name` only (titles, epithets, nicknames
and disguises are not match terms). Terms that directory_rules.is_noisy_term
rejects (shorter than 4 characters or a common English word) are dropped.
Characters whose primary name is in directory_rules.PRIMARY_NAME_ALLOWLIST
(the Creator, the Dark One) have no match terms.

ORDINARY WORDS. Once per run the set of lowercase words that occur at least
ORDINARY_MIN_COUNT times IN LOWERCASE across the snapshot's chapters.full_text
is built. A single-token match term whose lowercase form is in that set
(Burn, Wind, Quick, Smoke, Mist, Lion, Arrow, Tell) is not a match term;
multi-token terms are unaffected. A fuller_name candidate is rejected when any
token it ADDS to the primary name is in that set ("If Arymilla", "King
Alsalam", "Lion Throne", "White Lion" go; "Akoure Vayet", "Arymilla Marne"
stay).

LONGEST MATCH WINS. Each chapter is scanned once. At each position the longest
term that matches as a whole word (case-insensitive, straight and curly
apostrophes equal, the boundary rules of directory_rules.name_in_text) is
taken, the occurrence is attributed to that term's owner and the span is
consumed, so "Lirene Doirellin" never also counts for the row "Doirellin". A
term owned by more than one character records an AMBIGUOUS occurrence and is
attributed to nobody.

CANDIDATE KINDS
  missing_reference  a (character, chapter) pair with at least one attributed
                     occurrence and no appearances row and no mentions row.
  fuller_name        a capitalised name sequence of 2-4 tokens in the text for
                     which directory_rules.is_fuller_proper_name(sequence,
                     primary_name) holds for exactly one character, whose
                     normalised form is not yet an alias of any character.
                     `sentence_start` is true when every occurrence begins a
                     sentence or a quotation (a common source of false hits).

SUPPRESSION. Every data/recall_decisions_*.json that exists (plus any file
given with --decisions) is loaded; a candidate matching a decision with
"action": "dismiss" on (kind, character, series_order, chapter_number, and
fuller_name where present) is omitted and counted as suppressed.
"""
import argparse
import glob
import json
import os
import re
import sys
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from directory_rules import (  # noqa: E402
    PRIMARY_NAME_ALLOWLIST, is_fuller_proper_name, is_noisy_term,
    is_placeholder_name, is_title_or_group_name, norm, resolve_book)
from mention_audit import open_db_ro  # noqa: E402

DATA_DIR = os.path.join(HERE, "..", "data")

MATCH_TERM_ALIAS_TYPES = ("primary", "given_name")
ORDINARY_MIN_COUNT = 3          # lowercase occurrences that make a word ordinary
_LOWER_WORD_RE = re.compile(r"(?<![\w'])[a-z]+(?:'[a-z]+)*(?![\w'])")
SNIPPET_CHARS = 240
MAX_SNIPPETS = 2

_CURLY = str.maketrans({"\u2019": "'", "\u2018": "'"})
# the boundary logic of directory_rules.name_in_text: an apostrophe is part
# of the word when letters sit on both sides (al'Thor), a possessive is not.
_LEFT_BOUNDARY = r"(?<!\w)(?<!\w')"
_RIGHT_BOUNDARY = r"(?!\w)(?!'\w{2})"
# a capitalised name token, or a lowercase particle fused by apostrophe to a
# capitalised name (al'Thor, a'Lordeine); particles is_fuller_proper_name
# accepts lowercase are allowed inside a sequence
_CAP_TOKEN = r"(?:[A-Z](?:[\w']*\w)?|[a-z]{1,3}'[A-Z](?:[\w']*\w)?)"
_PARTICLES = {"do", "a", "ni", "t", "si", "din", "al", "of", "son", "the"}
_NAME_RUN_RE = re.compile(
    _LEFT_BOUNDARY + _CAP_TOKEN
    + r"(?:[ \t]+(?:" + _CAP_TOKEN + r"|" + "|".join(sorted(_PARTICLES)) + r"))*"
    + _RIGHT_BOUNDARY)
_SENTENCE_OPENERS = set('.!?"\'\u201c\u2018')


def _term_pattern(term_norm):
    return r"\s+".join(re.escape(tok) for tok in term_norm.split())


def _snippet(text, start, end):
    half = (SNIPPET_CHARS - (end - start)) // 2
    lo, hi = max(0, start - half), min(len(text), end + half)
    snip = " ".join(text[lo:hi].split())
    return snip[:SNIPPET_CHARS]


def _begins_sentence(text, pos):
    before = text[:pos].rstrip()
    return not before or before[-1] in _SENTENCE_OPENERS


# ── loading ───────────────────────────────────────────────────────────────────

def load_books(conn, book=None, all_books=False):
    """[{book_id, series_order, slot, label, title}] to audit; plus the
    snapshot's own slot (its highest-order book)."""
    rows = [dict(r) for r in conn.execute(
        "SELECT book_id, series_order, slot, label, title FROM books "
        "ORDER BY series_order")]
    if not rows:
        sys.exit("No books in this database.")
    snapshot_slot = rows[-1]["slot"]
    if all_books:
        return rows, snapshot_slot
    if book is None:
        return [rows[-1]], snapshot_slot
    b = resolve_book(conn, book)
    return [r for r in rows if r["book_id"] == b["book_id"]], snapshot_slot


def load_chapters(conn, book_ids):
    q = ",".join("?" * len(book_ids))
    return [dict(r) for r in conn.execute(
        f"SELECT ch.chapter_id, ch.chapter_number, ch.title, ch.full_text, "
        f"b.series_order, b.slot, b.label FROM chapters ch "
        f"JOIN books b ON b.book_id = ch.book_id WHERE ch.book_id IN ({q}) "
        f"ORDER BY b.series_order, ch.chapter_number", book_ids)]


def load_characters(conn):
    """{cid: {primary_name, character_type, primary_norm}}"""
    return {r["character_id"]: {
        "primary_name": r["primary_name"],
        "character_type": r["character_type"],
        "primary_norm": norm(r["primary_name"]),
    } for r in conn.execute(
        "SELECT character_id, primary_name, character_type FROM characters")}


def build_ordinary_words(conn, min_count=ORDINARY_MIN_COUNT):
    """Lowercase words that occur at least `min_count` times IN LOWERCASE
    across every chapter of the snapshot. 'burn', 'wind', 'tell' and 'king'
    qualify; a name that is only ever capitalised does not."""
    counts = {}
    for (text,) in conn.execute("SELECT full_text FROM chapters"):
        for w in _LOWER_WORD_RE.findall((text or "").translate(_CURLY)):
            counts[w] = counts.get(w, 0) + 1
    return {w for w, n in counts.items() if n >= min_count}


def build_term_index(conn, characters, ordinary=frozenset()):
    """{term_norm: {"text": display text, "owners": set(cid)}} from primary
    names and primary/given_name aliases, minus noisy terms, minus single-token
    terms that are ordinary words, and with no terms at all for allow-listed
    primaries (the Creator, the Dark One)."""
    index = {}

    def add(text, cid):
        text = " ".join((text or "").translate(_CURLY).split())
        if not text or is_noisy_term(text):
            return
        key = norm(text)
        if " " not in key and key in ordinary:
            return
        entry = index.setdefault(key, {"text": text, "owners": set()})
        entry["owners"].add(cid)

    skip = {cid for cid, c in characters.items()
            if c["primary_norm"] in PRIMARY_NAME_ALLOWLIST}
    for cid, c in characters.items():
        if cid in skip:
            continue
        add(c["primary_name"], cid)
    q = ",".join("?" * len(MATCH_TERM_ALIAS_TYPES))
    for r in conn.execute(
        f"SELECT character_id, alias_text FROM aliases WHERE alias_type IN ({q})",
        MATCH_TERM_ALIAS_TYPES,
    ):
        if r["character_id"] in characters and r["character_id"] not in skip:
            add(r["alias_text"], r["character_id"])
    return index


def load_pairs(conn, table):
    return {(r[0], r[1]) for r in conn.execute(
        f"SELECT character_id, chapter_id FROM {table}")}


def load_all_alias_norms(conn):
    norms = {r[0] for r in conn.execute("SELECT alias_norm FROM aliases")}
    norms |= {norm(r[0]) for r in conn.execute("SELECT primary_name FROM characters")}
    return norms


def load_decisions(extra_files=None):
    """{(kind, character, series_order, chapter_number, fuller_name|None)}
    for every "dismiss" decision found."""
    files = sorted(glob.glob(os.path.join(DATA_DIR, "recall_decisions_*.json")))
    files += list(extra_files or [])
    dismissed = set()
    for path in files:
        if not os.path.exists(path):
            continue
        with open(path, encoding="utf-8") as f:
            for item in json.load(f):
                if item.get("action") != "dismiss":
                    continue
                dismissed.add((item.get("kind"), item.get("character"),
                               item.get("series_order"), item.get("chapter_number"),
                               item.get("fuller_name")))
    return dismissed, files


# ── scanning ──────────────────────────────────────────────────────────────────

def scan_chapter_terms(text, index):
    """Longest-match scan of one chapter. Returns
    ({cid: {term_norm: [(start, end), ...]}}, ambiguous_count)."""
    text_cmp = text.translate(_CURLY)
    lower = text_cmp.lower()
    live = [t for t in index if t in lower]          # cheap substring reject
    if not live:
        return {}, 0
    live.sort(key=len, reverse=True)                 # longest alternative first
    pattern = re.compile(
        _LEFT_BOUNDARY + "(" + "|".join(_term_pattern(t) for t in live) + ")"
        + _RIGHT_BOUNDARY, re.IGNORECASE)
    hits, ambiguous = {}, 0
    for m in pattern.finditer(text_cmp):
        key = norm(m.group(1))
        entry = index.get(key)
        if entry is None:
            continue
        if len(entry["owners"]) != 1:
            ambiguous += 1
            continue
        (cid,) = entry["owners"]
        hits.setdefault(cid, {}).setdefault(key, []).append((m.start(), m.end()))
    return hits, ambiguous


def _is_possessive(token):
    """True for a token ending in 's with a straight or curly apostrophe."""
    return token.lower().endswith(("'s", "\u2019s"))


def scan_chapter_fuller_names(text, characters, alias_norms, primary_token_index,
                              ordinary=frozenset()):
    """{fuller_norm: {"text", "cid", "spans": [(start, end)]}} for capitalised
    sequences of 2-4 tokens that extend exactly one character's primary name
    and are not yet an alias of anybody. A window must start and end on a
    capitalised token (never on a particle such as 'of' or 'the'), and for
    each run of capitalised tokens only the LONGEST qualifying window per
    owner is kept ('Parede Black Wing', not also 'Black Wing'). A window is
    rejected when any token it adds to the primary name is an ordinary word
    ('If Arymilla', 'King Alsalam', 'White Lion') or a possessive ending in
    's, straight or curly ("Sheriam's Arinvar", "Morvrin's Jori")."""
    text_cmp = text.translate(_CURLY)
    found = {}
    for m in _NAME_RUN_RE.finditer(text_cmp):
        run = m.group(0)
        toks = run.split()
        if len(toks) < 2:
            continue
        # token offsets inside the run
        offsets, pos = [], 0
        for tok in toks:
            i = run.index(tok, pos)
            offsets.append((i, i + len(tok)))
            pos = i + len(tok)
        taken = set()                      # owners already given a window
        for size in (4, 3, 2):
            for i in range(0, len(toks) - size + 1):
                if toks[i].lower() in _PARTICLES or toks[i + size - 1].lower() in _PARTICLES:
                    continue
                seq = " ".join(toks[i:i + size])
                seq_norm = norm(seq)
                if seq_norm in alias_norms:
                    continue
                cands = set()
                for tok in seq_norm.split():
                    cands |= primary_token_index.get(tok, set())
                owners = [cid for cid in cands - taken
                          if is_fuller_proper_name(seq, characters[cid]["primary_name"])]
                if len(owners) != 1:
                    continue
                primary_toks = set(characters[owners[0]]["primary_norm"].split())
                added = set(seq_norm.split()) - primary_toks
                if added & ordinary:
                    continue
                if any(_is_possessive(tok) for tok in toks[i:i + size]
                       if norm(tok) not in primary_toks):
                    continue
                taken.add(owners[0])
                start = m.start() + offsets[i][0]
                end = m.start() + offsets[i + size - 1][1]
                entry = found.setdefault(seq_norm, {"text": seq, "cid": owners[0],
                                                    "spans": []})
                entry["spans"].append((start, end))
    return found


# ── audit ─────────────────────────────────────────────────────────────────────

def run_audit(db_path, book=None, all_books=False, out_path=None,
              decision_files=None, quiet=False):
    """Run the audit; write the candidate JSON; return the report dict."""
    conn = open_db_ro(db_path)
    books, snapshot_slot = load_books(conn, book, all_books)
    chapters = load_chapters(conn, [b["book_id"] for b in books])
    characters = load_characters(conn)
    ordinary = build_ordinary_words(conn)
    index = build_term_index(conn, characters, ordinary)
    appearances = load_pairs(conn, "appearances")
    mentions = load_pairs(conn, "mentions")
    alias_norms = load_all_alias_norms(conn)
    conn.close()

    # primary-name token -> cids, to shortlist fuller-name owners cheaply.
    # Noisy primaries (Red, Lan) are left out: every capitalised word after
    # them would otherwise look like a fuller name. So are placeholder,
    # title/group and lowercase-led primaries ('first Aes Sedai'): they have
    # no proper name to extend.
    primary_token_index = {}
    for cid, c in characters.items():
        first_tok = c["primary_name"].split()[0] if c["primary_name"].split() else ""
        if (is_noisy_term(c["primary_name"])
                or is_placeholder_name(c["primary_name"])
                or is_title_or_group_name(c["primary_name"])
                or (first_tok[:1].islower() and first_tok.lower() not in _PARTICLES)):
            continue
        for tok in c["primary_norm"].split():
            primary_token_index.setdefault(tok, set()).add(cid)

    dismissed, decision_files_used = load_decisions(decision_files)

    per_book = {b["series_order"]: {
        "series_order": b["series_order"], "slot": b["slot"], "label": b["label"],
        "title": b["title"], "chapters": 0, "missing_reference": 0,
        "fuller_name": 0, "ambiguous": 0, "suppressed": 0} for b in books}
    candidates = []

    for ch in chapters:
        text = ch["full_text"] or ""
        summary = per_book[ch["series_order"]]
        summary["chapters"] += 1

        hits, ambiguous = scan_chapter_terms(text, index)
        summary["ambiguous"] += ambiguous
        for cid, by_term in hits.items():
            pair = (cid, ch["chapter_id"])
            if pair in appearances or pair in mentions:
                continue
            c = characters[cid]
            best = max(by_term.items(), key=lambda kv: len(kv[1]))
            spans = sorted(s for lst in by_term.values() for s in lst)
            cand = {
                "kind": "missing_reference",
                "character": c["primary_name"],
                "character_type": c["character_type"],
                "series_order": ch["series_order"],
                "chapter_number": ch["chapter_number"],
                "chapter_title": ch["title"],
                "term": index[best[0]]["text"],
                "occurrences": len(spans),
                "snippets": [_snippet(text, s, e) for s, e in spans[:MAX_SNIPPETS]],
            }
            if ("missing_reference", c["primary_name"], ch["series_order"],
                    ch["chapter_number"], None) in dismissed:
                summary["suppressed"] += 1
                continue
            summary["missing_reference"] += 1
            candidates.append(cand)

        for seq_norm, f in scan_chapter_fuller_names(
                text, characters, alias_norms, primary_token_index, ordinary).items():
            c = characters[f["cid"]]
            spans = sorted(f["spans"])
            cand = {
                "kind": "fuller_name",
                "character": c["primary_name"],
                "fuller_name": f["text"],
                "series_order": ch["series_order"],
                "chapter_number": ch["chapter_number"],
                "chapter_title": ch["title"],
                "occurrences": len(spans),
                "sentence_start": all(_begins_sentence(text, s) for s, _ in spans),
                "snippets": [_snippet(text, s, e) for s, e in spans[:MAX_SNIPPETS]],
            }
            if ("fuller_name", c["primary_name"], ch["series_order"],
                    ch["chapter_number"], f["text"]) in dismissed:
                summary["suppressed"] += 1
                continue
            summary["fuller_name"] += 1
            candidates.append(cand)

    candidates.sort(key=lambda c: (-c["occurrences"], c["series_order"],
                                   c["chapter_number"], c["kind"], c["character"]))

    slot = snapshot_slot if all_books else books[0]["slot"]
    report = {
        "db": os.path.basename(db_path),
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "scope": "all-books" if all_books else slot,
        "decision_files": [os.path.basename(p) for p in decision_files_used],
        "ordinary_words": len(ordinary),
        "match_terms": len(index),
        "books": [per_book[k] for k in sorted(per_book)],
        "candidates": candidates,
    }
    out_path = out_path or os.path.join(DATA_DIR, f"recall_candidates_{slot}.json")
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    with open(out_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    report["out_path"] = out_path

    if not quiet:
        _print_report(db_path, report)
    return report


def _print_report(db_path, report):
    print(f"\nRECALL AUDIT (read-only): {db_path}")
    print(f"{report['match_terms']} match terms; {report['ordinary_words']} ordinary "
          f"words (lowercase, {ORDINARY_MIN_COUNT}+ occurrences) excluded from "
          f"single-token terms and fuller-name additions")
    print(f"{'book':<12}{'chapters':>9}{'missing refs':>14}{'fuller names':>14}"
          f"{'ambiguous':>11}{'suppressed':>12}")
    for b in report["books"]:
        print(f"{b['label']:<12}{b['chapters']:>9}{b['missing_reference']:>14}"
              f"{b['fuller_name']:>14}{b['ambiguous']:>11}{b['suppressed']:>12}")
    print(f"\nCandidates ({len(report['candidates'])}), most occurrences first:")
    for c in report["candidates"]:
        where = f"Bk{c['series_order']}/Ch{c['chapter_number']}"
        if c["kind"] == "missing_reference":
            print(f"  [missing_reference] {c['character']:<28} {where:<10} "
                  f"x{c['occurrences']:<3} term '{c['term']}'")
        else:
            flag = " (sentence start)" if c["sentence_start"] else ""
            print(f"  [fuller_name]       {c['character']:<28} {where:<10} "
                  f"x{c['occurrences']:<3} -> '{c['fuller_name']}'{flag}")
    print(f"\nCandidate file (contains book text; never commit or export): "
          f"{report['out_path']}")


def main():
    ap = argparse.ArgumentParser(
        description="Read-only audit of character references the extractor missed.")
    ap.add_argument("--db", required=True, help="snapshot to audit, e.g. db/wot_book11.db")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--book", help="book slot (default: the snapshot's highest-order book)")
    g.add_argument("--all-books", action="store_true", help="audit every book in the snapshot")
    ap.add_argument("--decisions", action="append", default=[], metavar="PATH",
                    help="extra decisions file(s) to honour besides data/recall_decisions_*.json")
    args = ap.parse_args()
    try:
        run_audit(args.db, book=args.book, all_books=args.all_books,
                  decision_files=args.decisions)
    except LookupError as exc:
        sys.exit(str(exc))


if __name__ == "__main__":
    main()

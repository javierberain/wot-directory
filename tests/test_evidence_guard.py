#!/usr/bin/env python3
"""
Tests for the chapter-evidence guard (docs/no_evidence_characters_spec.md):
a character in an extraction's `characters` list that gets neither an
appearance nor a mention must still leave a trace of the chapter it came from.

Runs standalone (`python tests/test_evidence_guard.py`) or under pytest. Fresh
schema DB, synthetic extraction JSON, chapters with real full_text, no API.

Covers:
  1. a new listed-only character gets ONE mention row with the cleaned note as
     context, and first_chapter_id set to that chapter;
  2. a character with an appearance gets no evidence mention;
  3. a character with an extractor-written mention keeps exactly that row;
  4. a listed name absent from full_text gets no mention row;
  5. evidence_context (pipeline talk AND hedging) / name_in_text edge cases;
  6. backfill_evidence on an Akoure-shaped DB adds the mention(s), fills
     first_chapter_id, and is idempotent;
  7. hygiene_audit.check_l flags a bare row and stops after the backfill;
  8. SCOPE: a character with an appearance in another chapter gets no evidence
     mention when listed-only elsewhere (reconcile pass and backfill alike),
     while an evidence-less character gets one per listed-only chapter;
  9. an entry whose note declares it is not a character (a ship, a place) gets
     no evidence mention in either pass and is counted as
     "declared non-character (skipped)"; note_declares_non_character is tested
     against the real Spray (b2_c9, b2_c46) and Mafal Dadaranell (b1_c47) notes.
"""

import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import reconcile  # noqa: E402
import backfill_evidence  # noqa: E402
import hygiene_audit  # noqa: E402
import directory_rules as dr  # noqa: E402

SCHEMA = os.path.join(os.path.dirname(__file__), "..", "db", "schema.sql")
EXTRACTIONS = os.path.join(os.path.dirname(__file__), "..", "data", "extractions")

SPRAY_NOTE = "Domon's ship waiting at the harbor. Not a character but a named vessel."

AKOURE_NOTE = "One of the 51 captured Aes Sedai at the Black Tower. Not on roster."
AKOURE_CTX = "One of the 51 captured Aes Sedai at the Black Tower."

CH0_TEXT = (
    "Snow fell on the Black Tower. Akoure stood stout among the captured "
    "sisters while Elaida's order was read aloud. They spoke of Logain in "
    "whispers, and Mair watched from the door. Rand al\u2019Thor was far away."
)
CH1_TEXT = ("Elaida paced the Amyrlin's study and thought of Akoure. "
            "Siuan was long gone. Nobody else was named.")


def _setup(tmp):
    """Fresh schema DB with one book (order 9, slot book9) and chapters 0-1."""
    db = os.path.join(tmp, "scratch.db")
    conn = sqlite3.connect(db)
    conn.executescript(open(SCHEMA, encoding="utf-8").read())
    conn.execute("INSERT INTO books (series_order, slot, label, title) "
                 "VALUES (9, 'book9', 'Book 9', 'Winter''s Heart')")
    bid = conn.execute("SELECT book_id FROM books").fetchone()[0]
    ch_ids = {}
    for n, title, text in [(0, "Snow", CH0_TEXT), (1, "Leaving", CH1_TEXT)]:
        cur = conn.execute(
            "INSERT INTO chapters (book_id, chapter_number, title, full_text) "
            "VALUES (?, ?, ?, ?)", (bid, n, title, text))
        ch_ids[n] = cur.lastrowid
    conn.commit()
    conn.close()
    reconcile.DB_PATH = db
    reconcile.OUT_DIR = tmp
    reconcile._CREATED_THIS_RUN.clear()   # process-global; keep tests independent
    return db, ch_ids


def _char(name, notes=None, pointer=None, new=True, factions=None):
    return {"name_used_in_text": name, "is_new_character": new,
            "likely_matches_existing": pointer, "confidence": "high",
            "character_type": "human", "aliases_observed": [],
            "factions": factions or [], "stable_traits": {}, "notes": notes}


def _write_extract(tmp, chapter, chapter_id, characters,
                   appearances=None, mentions=None):
    data = {
        "_meta": {"chapter_id": chapter_id, "chapter_title": f"Ch {chapter}",
                  "book_order": 9, "chapter_number": chapter},
        "characters": characters,
        "appearances": appearances or [],
        "mentions": mentions or [],
        "relationships": [],
    }
    with open(os.path.join(tmp, f"b9_c{chapter}.json"), "w",
              encoding="utf-8") as f:
        json.dump(data, f)


def _cid(conn, name):
    r = conn.execute("SELECT character_id FROM characters WHERE primary_name = ?",
                     (name,)).fetchone()
    return r[0] if r else None


def _count(conn, table, cid):
    return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE character_id = ?",
                        (cid,)).fetchone()[0]


def _add_character(conn, name, ctype="human"):
    cur = conn.execute("INSERT INTO characters (primary_name, character_type) "
                       "VALUES (?, ?)", (name, ctype))
    cid = cur.lastrowid
    conn.execute("INSERT INTO aliases (character_id, alias_text, alias_norm, "
                 "alias_type, is_primary) VALUES (?, ?, ?, 'primary', 1)",
                 (cid, name, dr.norm(name)))
    return cid


# ── 1-4, 8: the reconcile evidence pass ───────────────────────────────────────

def test_reconcile_evidence_pass():
    with tempfile.TemporaryDirectory() as tmp:
        db, ch = _setup(tmp)
        # Siuan already exists with an appearance in ch1: evidence elsewhere.
        conn = sqlite3.connect(db)
        siuan = _add_character(conn, "Siuan")
        conn.execute("INSERT INTO appearances (character_id, chapter_id, name_used) "
                     "VALUES (?, ?, 'Siuan')", (siuan, ch[1]))
        conn.commit()
        conn.close()
        text0 = CH0_TEXT + " Siuan had written to them once. The Spray rode at anchor."
        conn = sqlite3.connect(db)
        conn.execute("UPDATE chapters SET full_text = ? WHERE chapter_id = ?",
                     (text0, ch[0]))
        conn.commit()
        conn.close()

        _write_extract(tmp, 0, ch[0], characters=[
            _char("Akoure", notes=AKOURE_NOTE),
            _char("Elaida"),
            _char("Logain"),
            _char("Malar", notes="A sister seen at the door. Not on roster."),
            _char("Siuan", new=False, notes="Wrote to the captives once."),
            _char("Spray", notes=SPRAY_NOTE),
        ], appearances=[
            {"character": "Elaida", "whereabouts": "the Tower",
             "notable_actions": "issues an order", "demeanor": "cold"},
        ], mentions=[
            {"character": "Logain", "context": "Spoken of in whispers."},
        ])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            reconcile.reconcile("book9", 0, auto=True)
        log = out.getvalue()

        conn = sqlite3.connect(db)
        # 1. listed-only Akoure: one evidence mention, cleaned context, origin set
        akoure = _cid(conn, "Akoure")
        assert akoure, "Akoure should have been created"
        assert _count(conn, "appearances", akoure) == 0
        rows = conn.execute("SELECT chapter_id, name_used, context FROM mentions "
                            "WHERE character_id = ?", (akoure,)).fetchall()
        assert rows == [(ch[0], "Akoure", AKOURE_CTX)], rows
        first = conn.execute("SELECT first_chapter_id FROM characters WHERE "
                             "character_id = ?", (akoure,)).fetchone()[0]
        assert first == ch[0], f"first_chapter_id should be ch0, got {first}"
        assert "[evidence] 'Akoure' has no appearance or mention anywhere; " \
               "recorded as a mention for this chapter." in log, log

        # 2. Elaida has an appearance -> no evidence mention
        elaida = _cid(conn, "Elaida")
        assert _count(conn, "appearances", elaida) == 1
        assert _count(conn, "mentions", elaida) == 0

        # 3. Logain's extractor mention is the only row, untouched
        logain = _cid(conn, "Logain")
        rows = conn.execute("SELECT context FROM mentions WHERE character_id = ?",
                            (logain,)).fetchall()
        assert rows == [("Spoken of in whispers.",)], rows

        # 4. 'Malar' is not in the text (the text says 'Mair') -> no row
        malar = _cid(conn, "Malar")
        assert malar, "Malar is still created (that is resolve_one's call)"
        assert _count(conn, "mentions", malar) == 0
        assert _count(conn, "appearances", malar) == 0
        assert "[no-evidence] 'Malar' has no appearance or mention anywhere and " \
               "is not found in chapter text; no evidence row written." in log, log

        # 8. Siuan is listed-only here AND named in the text, but she has an
        #    appearance in ch1 -> out of scope, no evidence mention
        assert _cid(conn, "Siuan") == siuan, "Siuan must resolve to the existing row"
        assert _count(conn, "mentions", siuan) == 0
        assert _count(conn, "appearances", siuan) == 1
        assert "'Siuan' has no appearance" not in log, log

        # 9. Spray: in the text, no evidence anywhere, but the note says it is
        #    not a character -> no evidence mention, logged as skipped
        spray = _cid(conn, "Spray")
        assert spray, "Spray is still created (that is resolve_one's call)"
        assert _count(conn, "mentions", spray) == 0
        assert _count(conn, "appearances", spray) == 0
        assert "[non-character] 'Spray' declared non-character (skipped)" in log, log

        assert "Committed: 1 appearances, 1 mentions (+1 evidence), " \
               "0 relationships." in log, log
        conn.close()


# ── 5: the pure helpers ───────────────────────────────────────────────────────

def test_evidence_context():
    assert dr.evidence_context(AKOURE_NOTE) == AKOURE_CTX
    assert dr.evidence_context("Not on roster.") is None
    assert dr.evidence_context("Likely matches existing Verin; same as above.") is None
    assert dr.evidence_context(None) is None
    assert dr.evidence_context("   ") is None
    assert dr.evidence_context("Elaida's Keeper. New character, high confidence. "
                               "Wears a red-fringed shawl!") == \
        "Elaida's Keeper. Wears a red-fringed shawl!"
    # a story sentence that merely contains 'same' or 'extra' is kept
    assert dr.evidence_context("She wore the same dress as before.") == \
        "She wore the same dress as before."
    assert dr.evidence_context("Extracted a promise from Mat.") is None  # 'extract'


def test_evidence_context_drops_hedging():
    # every hedge / identity / presence pattern drops its sentence, in any case
    hedges = [
        "Likely the same woman as before.", "Presumably a false Dragon.",
        "Probably an Aes Sedai.", "Possibly Black Ajah.", "Perhaps a Warder.",
        "Apparently a merchant.", "This may be the innkeeper.",
        "She might be the Wisdom.", "He may not be a Darkfriend.",
        "The text suggests he is a soldier.", "Her allegiance is unclear.",
        "Age uncertain.", "Faction not specified.", "Unspecified rank.",
        "Role not fully specified.", "Same person as Verin.",
        "The same character as the earlier Hu.", "Treating as a new character.",
        "May refer to the same man as in ch2.", "Full name given here.",
        "Not present in this chapter.", "Not physically present.",
        "Not a physical presence but a story figure.",
        "Does not appear directly.", "Not actually in the scene.",
        "Mentioned only in passing.", "Only mentioned by Tam.",
        "No on-page action.", "Does not qualify as an appearance.",
        "PRESUMABLY DEAD.", "a character who LIKELY left.",
        # second review round
        "This appears to be the name of a Waygate.", "Potentially a place-name.",
        "Treating cautiously as a stedding.", "The text implies he is dead.",
        "Implying a Warder bond.", "I should not include this.",
        "Removing.", "Given the rules that say a ship is not a character.",
        "APPEARS TO BE an Ogier.", "so i should skip it.",
    ]
    for sentence in hedges:
        assert dr.evidence_context(sentence) is None, sentence
        assert dr.evidence_context("Keeps his horses well. " + sentence) == \
            "Keeps his horses well.", sentence
    # story sentences that do not hedge survive intact
    kept = [
        "Historical figure named by Ba'alzamon as one used by the White Tower.",
        "Jon Thane's oldest son.", "Known for her lamb stew and honeycakes.",
        "Cut down Avendoraldera, causing a war.",
        "One of the 51 captured Aes Sedai at the Black Tower.",
        "Maybe is not in the list, so this survives.",
        "Hashi shouldered the door open.",       # 'i should' needs a word start
        "Potent herbs in her bag.",               # not 'potentially'
        "He appeared at dawn.",                   # not 'appears to be'
    ]
    for sentence in kept:
        assert dr.evidence_context(sentence) == sentence, sentence


def _real_note(fname, who):
    with open(os.path.join(EXTRACTIONS, fname), encoding="utf-8") as f:
        data = json.load(f)
    for c in data["characters"]:
        if c.get("name_used_in_text") == who:
            return c.get("notes")
    raise AssertionError(f"{who} not in {fname}")


def test_note_declares_non_character():
    # the three real notes from data/extractions that the review found
    spray_c9 = _real_note("b2_c9.json", "Spray")
    spray_c46 = _real_note("b2_c46.json", "Spray")
    mafal = _real_note("b1_c47.json", "Mafal Dadaranell")
    for note in (spray_c9, spray_c46, mafal):
        assert dr.note_declares_non_character(note), note
    # the Mafal note is all hedging: no context left. The c9 Spray note opens
    # with the plain "Domon's ship.", which evidence_context keeps; it is the
    # non-character guard, not the hedge filter, that blocks Spray.
    assert dr.evidence_context(mafal) is None, dr.evidence_context(mafal)
    assert (dr.evidence_context(spray_c9) or "").startswith("Domon's ship."), \
        dr.evidence_context(spray_c9)
    # every pattern on its own, case-insensitive, curly apostrophe accepted
    for note in [
        "Not a character.", "A banner rather than a character.",
        "Treating as a place-name.", "A place name near Fal Dara.",
        "The name of a location.", "A named vessel.", "Domon's ship.",
        "Bayle Domon\u2019s vessel.", "I should not include this.",
        "NOT A CHARACTER BUT A HORSE.",
    ]:
        assert dr.note_declares_non_character(note), note
    # ordinary notes, empty notes
    for note in [AKOURE_NOTE, "Orban's horse, named Lion.", "Captain of a ship.",
                 "A character from Thom's story.", "", None, "   "]:
        assert not dr.note_declares_non_character(note), note
    # mixed: hedges fall away, facts stay in order
    assert dr.evidence_context(
        "Historical figure named by Ba'alzamon. Presumably a false Dragon. "
        "Cut down Avendoraldera. Not present in this chapter. New character.") == \
        "Historical figure named by Ba'alzamon. Cut down Avendoraldera."


def test_name_in_text():
    text = "Then Rand al\u2019Thor rose; Mair watched. The Creator is silent."
    assert dr.name_in_text(["Rand al'Thor"], text)          # curly vs straight
    assert dr.name_in_text(["rand AL\u2019thor"], text)      # case-insensitive
    assert dr.name_in_text(["Mair"], text)
    assert not dr.name_in_text(["Malar"], text)
    assert not dr.name_in_text(["Rand al"], text)             # whole word only
    assert not dr.name_in_text(["Thor"], text)                # inside al'Thor
    assert not dr.name_in_text(["Mai"], text)
    assert not dr.name_in_text(["al"], "al al al")            # < 3 chars ignored
    assert dr.name_in_text(["Akoure"], "Akoure\u2019s shawl")  # possessive ok
    assert dr.name_in_text(["Thom Merrilin"], "Thom\n   Merrilin spoke")
    assert not dr.name_in_text(["Rand"], "")
    assert not dr.name_in_text([], text)


# ── 6-7: backfill_evidence and Check L ────────────────────────────────────────

def _akoure_shaped_db(tmp):
    """Mimic the real case: rows exist (from an earlier reconcile) with no
    appearance and no mention; the extraction JSON lists them under
    `characters` only (Akoure in ch0 AND ch1). Plus one row (Elaida) whose
    first_chapter_id is NULL although it has an appearance in ch1, and which
    ch0 lists without an appearance or mention: she exercises the fill and
    the SCOPE rule (evidence elsewhere -> no evidence mention)."""
    db, ch = _setup(tmp)
    conn = sqlite3.connect(db)
    add = lambda name: _add_character(conn, name)  # noqa: E731

    akoure = add("Akoure")
    desandre = add("Desandre")        # listed, but the text never names her
    elaida = add("Elaida")            # has an appearance, NULL first_chapter_id
    spray = add("Spray")              # bare row; the note says it is a ship
    conn.execute("INSERT INTO appearances (character_id, chapter_id, name_used) "
                 "VALUES (?, ?, 'Elaida')", (elaida, ch[1]))
    conn.execute("INSERT INTO factions (name, name_norm, faction_type) "
                 "VALUES ('Gray Ajah', 'gray ajah', 'ajah')")
    fid = conn.execute("SELECT faction_id FROM factions").fetchone()[0]
    for cid in (akoure, desandre):
        conn.execute("INSERT INTO character_factions (character_id, faction_id, "
                     "first_chapter_id) VALUES (?, ?, ?)", (cid, fid, ch[0]))
    conn.commit()
    conn.close()

    extr = os.path.join(tmp, "extr")
    os.makedirs(extr)
    data0 = {
        "_meta": {"chapter_id": 999, "book_order": 9, "chapter_number": 0},
        "characters": [
            _char("Akoure", notes=AKOURE_NOTE, new=True),
            _char("Desandre", notes="Another captive. Not on roster.", new=True),
            _char("Carniele", notes="A third captive.", new=True),   # no row
            # listed-only here and named in CH0_TEXT, but has an appearance
            # in ch1 -> out of scope
            _char("Elaida", new=False, notes="Her order is read aloud."),
            # bare row, named in CH0_TEXT below via the test's text, but the
            # note declares it a ship -> skipped before resolution
            _char("Spray", new=True, notes=SPRAY_NOTE),
        ],
        "appearances": [],
        "mentions": [],
        "relationships": [],
    }
    data1 = {
        "_meta": {"chapter_id": 998, "book_order": 9, "chapter_number": 1},
        "characters": [
            _char("Elaida", new=False),
            _char("Akoure", new=False,
                  notes="Thought of by Elaida. Presumably still captive."),
        ],
        "appearances": [{"character": "Elaida"}],
        "mentions": [],
        "relationships": [],
    }
    for cn, data in ((0, data0), (1, data1)):
        with open(os.path.join(extr, f"b9_c{cn}.json"), "w", encoding="utf-8") as f:
            json.dump(data, f)
    return db, ch, extr, {"akoure": akoure, "desandre": desandre,
                          "elaida": elaida, "spray": spray}


def _check_l_names(db):
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    rows = hygiene_audit.check_l(conn)
    conn.close()
    return rows


def test_backfill_evidence_and_check_l():
    with tempfile.TemporaryDirectory() as tmp:
        db, ch, extr, ids = _akoure_shaped_db(tmp)

        # 7a. Check L flags all three bare rows before the backfill
        before = _check_l_names(db)
        assert [r["primary_name"] for r in before] == ["Akoure", "Desandre", "Spray"], before
        assert before[0]["facs"] == 1 and before[0]["rels"] == 0
        assert before[0]["faction_chapter"] == 'Bk9/Ch0 "Snow"', before[0]

        # 6a. dry-run: reports the work, writes nothing
        rep = backfill_evidence.backfill(db, commit=False, extract_dir=extr, quiet=True)
        b9 = rep["books"][0]
        # scope = rows with no evidence anywhere; Elaida (appearance in ch1) is out
        assert rep["scope"] == sorted([ids["akoure"], ids["desandre"], ids["spray"]]), \
            rep["scope"]
        assert rep["covered"] == [ids["akoure"]], rep["covered"]
        # 9. Spray: declared non-character -> counted, never resolved or written
        assert b9["non_character"] == [(0, "Spray")], b9["non_character"]
        # 8. Akoure: one evidence mention per listed-only chapter (ch0 and ch1,
        #    the ch1 hedge "Presumably still captive." dropped from the context);
        #    Elaida: listed-only in ch0 and in its text, but skipped (out of scope)
        assert [(cn, n, cid, ctx) for cn, n, cid, _p, ctx in b9["added"]] == [
            (0, "Akoure", ids["akoure"], AKOURE_CTX),
            (1, "Akoure", ids["akoure"], "Thought of by Elaida."),
        ], b9["added"]
        assert b9["out_of_scope"] == 1, b9
        assert [(cn, n) for cn, n in b9["unresolved"]] == [(0, "Carniele")], b9["unresolved"]
        assert [(cn, n, cid) for cn, n, cid, _p in b9["not_in_text"]] == \
            [(0, "Desandre", ids["desandre"])], b9["not_in_text"]
        # first_chapter_id fill still covers ALL rows with a NULL, Elaida included
        assert sorted(rep["fills"]) == sorted([
            (ids["akoure"], "Akoure", ch[0]), (ids["elaida"], "Elaida", ch[1])]), rep["fills"]
        assert [(cid, n) for cid, n, _t, _w in rep["residual"]] == \
            [(ids["desandre"], "Desandre"), (ids["spray"], "Spray")], rep["residual"]
        assert "not found in chapter text" in rep["residual"][0][3]
        assert "declared non-character" in rep["residual"][1][3], rep["residual"][1]
        conn = sqlite3.connect(db)
        assert conn.execute("SELECT COUNT(*) FROM mentions").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM characters WHERE first_chapter_id "
                            "IS NOT NULL").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM characters").fetchone()[0] == 4, \
            "backfill must never create a character"
        conn.close()

        # 6b. commit: mention added, first_chapter_id filled, nothing else
        backfill_evidence.backfill(db, commit=True, extract_dir=extr, quiet=True)
        conn = sqlite3.connect(db)
        rows = conn.execute("SELECT character_id, chapter_id, name_used, context "
                            "FROM mentions ORDER BY chapter_id").fetchall()
        assert rows == [(ids["akoure"], ch[0], "Akoure", AKOURE_CTX),
                        (ids["akoure"], ch[1], "Akoure", "Thought of by Elaida.")], rows
        assert conn.execute("SELECT COUNT(*) FROM mentions WHERE character_id = ?",
                            (ids["elaida"],)).fetchone()[0] == 0, \
            "a row with evidence elsewhere must get no evidence mention"
        firsts = dict(conn.execute("SELECT primary_name, first_chapter_id FROM characters"))
        assert firsts == {"Akoure": ch[0], "Elaida": ch[1], "Desandre": None,
                          "Spray": None}, firsts
        assert conn.execute("SELECT COUNT(*) FROM characters").fetchone()[0] == 4
        snapshot = conn.execute("SELECT * FROM mentions").fetchall() + \
            conn.execute("SELECT * FROM characters").fetchall() + \
            conn.execute("SELECT * FROM appearances").fetchall()
        conn.close()

        # 6c. idempotent: a second commit run changes nothing
        rep2 = backfill_evidence.backfill(db, commit=True, extract_dir=extr, quiet=True)
        assert rep2["books"][0]["added"] == [] and rep2["fills"] == [], rep2
        conn = sqlite3.connect(db)
        snapshot2 = conn.execute("SELECT * FROM mentions").fetchall() + \
            conn.execute("SELECT * FROM characters").fetchall() + \
            conn.execute("SELECT * FROM appearances").fetchall()
        conn.close()
        assert snapshot == snapshot2, "second run must be a no-op"

        # 7b. Check L stops flagging Akoure; Desandre (not in text) and Spray
        #     (declared non-character) stay flagged
        after = _check_l_names(db)
        assert [r["primary_name"] for r in after] == ["Desandre", "Spray"], after


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  PASS  {name}")
            except AssertionError as e:
                failures += 1
                print(f"  FAIL  {name}: {e}")
    print()
    if failures:
        sys.exit(f"{failures} test(s) failed")
    print("All evidence-guard tests passed.")

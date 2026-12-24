#!/usr/bin/env python3
"""
Tests for the recall audit (docs/recall_audit_spec.md): recall_audit.py
proposes references the extractor missed, apply_recall.py writes only what a
human decisions file says. Fresh schema DB, real-looking chapter text, no API.
Runs standalone or under pytest.

Covers:
  1. a character named in a chapter with no appearance and no mention is a
     missing_reference; one with either row is not;
  2. longest match: rows 'Doirellin' and 'Lirene Doirellin', text "Lirene
     Doirellin" -> no occurrence for 'Doirellin';
  3. a term shared by two characters is ambiguous and yields no candidate;
  4. a noisy term (row 'Red') yields no candidate;
  5. 'Akoure Vayet' in text with row 'Akoure' -> fuller_name candidate; an
     existing alias suppresses it;
  6. a dismissed decision suppresses its candidate;
  7. apply_recall: mention adds the row; fuller_name adds the alias and
     promotes the primary name; appearance replaces an existing mention; a
     name absent from the text is refused; a second run changes nothing;
  8. ordinary words: a single-token term whose lowercase form occurs 3+ times
     in lowercase in the snapshot text is not a match term (multi-token terms
     are unaffected); a fuller_name that adds an ordinary word is rejected;
  9. allow-listed primaries (the Dark One) yield no missing_reference.
"""

import json
import os
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import recall_audit  # noqa: E402
import apply_recall  # noqa: E402
import directory_rules as dr  # noqa: E402

SCHEMA = os.path.join(os.path.dirname(__file__), "..", "db", "schema.sql")

CH0_TEXT = (
    "Embers fell on dry grass. \u201cWe heard from Akoure Vayet,\u201d Yukiri said. "
    "Nobody knew when Akoure\u2019s letter had arrived. A Cairhienin named "
    "Doirellin spoke in a high voice, and Lirene Doirellin answered him. "
    "Red Ajah sisters watched. Then Sparrow the horse stamped, and Siuan "
    "frowned at Siuan\u2019s own reflection. The Red banner hung still."
)
CH1_TEXT = (
    "Later that day, Lirene Doirellin said that Elaida had made a mistake. "
    "Lirene left no opening. Akoure was not there."
)


def _setup(tmp):
    db = os.path.join(tmp, "scratch.db")
    conn = sqlite3.connect(db)
    conn.executescript(open(SCHEMA, encoding="utf-8").read())
    conn.execute("INSERT INTO books (series_order, slot, label, title) "
                 "VALUES (12, 'book11', 'Book 11', 'Knife of Dreams')")
    bid = conn.execute("SELECT book_id FROM books").fetchone()[0]
    ch = {}
    for n, title, text in [(0, "Embers", CH0_TEXT), (1, "Honey", CH1_TEXT)]:
        cur = conn.execute(
            "INSERT INTO chapters (book_id, chapter_number, title, full_text) "
            "VALUES (?, ?, ?, ?)", (bid, n, title, text))
        ch[n] = cur.lastrowid
    conn.commit()
    return db, conn, ch


def _add(conn, name, ctype="human", aliases=()):
    cid = conn.execute("INSERT INTO characters (primary_name, character_type) "
                       "VALUES (?, ?)", (name, ctype)).lastrowid
    conn.execute("INSERT INTO aliases (character_id, alias_text, alias_norm, "
                 "alias_type, is_primary) VALUES (?, ?, ?, 'primary', 1)",
                 (cid, name, dr.norm(name)))
    for text, atype in aliases:
        conn.execute("INSERT INTO aliases (character_id, alias_text, alias_norm, "
                     "alias_type) VALUES (?, ?, ?, ?)", (cid, text, dr.norm(text), atype))
    return cid


def _world(tmp):
    """The shared fixture: Akoure (bare), Doirellin, Lirene Doirellin (with
    given_name 'Lirene'), two Siuans (ambiguous term), Red (noisy), Sparrow
    the horse with a mention in ch0, Elaida with an appearance in ch1."""
    db, conn, ch = _setup(tmp)
    ids = {
        "akoure": _add(conn, "Akoure"),
        "doirellin": _add(conn, "Doirellin"),
        "lirene": _add(conn, "Lirene Doirellin", aliases=[("Lirene", "given_name")]),
        "siuan1": _add(conn, "Siuan Sanche", aliases=[("Siuan", "given_name")]),
        "siuan2": _add(conn, "Siuan the cook", aliases=[("Siuan", "given_name")]),
        "red": _add(conn, "Red"),
        "sparrow": _add(conn, "Sparrow", ctype="horse"),
        "elaida": _add(conn, "Elaida"),
    }
    conn.execute("INSERT INTO mentions (character_id, chapter_id, name_used) "
                 "VALUES (?, ?, 'Sparrow')", (ids["sparrow"], ch[0]))
    conn.execute("INSERT INTO appearances (character_id, chapter_id, name_used) "
                 "VALUES (?, ?, 'Elaida')", (ids["elaida"], ch[1]))
    conn.commit()
    conn.close()
    return db, ch, ids


def _audit(db, tmp, **kw):
    out = os.path.join(tmp, "cands.json")
    return recall_audit.run_audit(db, book="book11", out_path=out, quiet=True, **kw)


def _refs(rep, kind="missing_reference"):
    return {(c["character"], c["chapter_number"]): c for c in rep["candidates"]
            if c["kind"] == kind}


# ── 1-5: the audit ────────────────────────────────────────────────────────────

def test_missing_reference_and_existing_rows():
    with tempfile.TemporaryDirectory() as tmp:
        db, ch, ids = _world(tmp)
        rep = _audit(db, tmp)
        refs = _refs(rep)
        # 1. Akoure: named twice in ch0 (full name + possessive), no rows
        a = refs[("Akoure", 0)]
        assert a["occurrences"] == 2 and a["term"] == "Akoure", a
        assert a["character_type"] == "human" and a["chapter_title"] == "Embers"
        assert 1 <= len(a["snippets"]) <= 2 and all(len(s) <= 240 for s in a["snippets"])
        assert "Akoure Vayet" in a["snippets"][0]
        # Akoure in ch1 too ("Akoure was not there")
        assert refs[("Akoure", 1)]["occurrences"] == 1
        # Sparrow has a mention in ch0, Elaida an appearance in ch1 -> not proposed
        assert ("Sparrow", 0) not in refs
        assert ("Elaida", 1) not in refs
        # Lirene Doirellin is in both chapters with no rows -> proposed, via the
        # longest term in ch0 and 'Lirene' (given_name) + full name in ch1
        assert refs[("Lirene Doirellin", 0)]["occurrences"] == 1
        assert refs[("Lirene Doirellin", 1)]["occurrences"] == 2
        assert rep["books"][0]["missing_reference"] == len(refs)
        assert os.path.exists(rep["out_path"])
        data = json.load(open(rep["out_path"], encoding="utf-8"))
        assert data["candidates"] == rep["candidates"]


def test_longest_match_wins():
    with tempfile.TemporaryDirectory() as tmp:
        db, ch, ids = _world(tmp)
        refs = _refs(_audit(db, tmp))
        # 2. ch1 has only "Lirene Doirellin": nothing for the row 'Doirellin'
        assert ("Doirellin", 1) not in refs
        # ch0 names Doirellin alone once AND "Lirene Doirellin" once: the bare
        # row gets exactly the one bare occurrence
        assert refs[("Doirellin", 0)]["occurrences"] == 1


def test_ambiguous_and_noisy_terms():
    with tempfile.TemporaryDirectory() as tmp:
        db, ch, ids = _world(tmp)
        rep = _audit(db, tmp)
        refs = _refs(rep)
        # 3. 'Siuan' is a given_name of two rows: 2 ambiguous occurrences, no candidate
        assert rep["books"][0]["ambiguous"] == 2, rep["books"][0]
        assert not any(k[0].startswith("Siuan") for k in refs), refs.keys()
        # 4. 'Red' is noisy: no candidate although "Red" occurs twice
        assert ("Red", 0) not in refs
        assert dr.is_noisy_term("Red") and dr.is_noisy_term("Lan")
        assert not dr.is_noisy_term("Akoure")


def test_fuller_name_candidate_and_alias_suppression():
    with tempfile.TemporaryDirectory() as tmp:
        db, ch, ids = _world(tmp)
        rep = _audit(db, tmp)
        fuller = _refs(rep, "fuller_name")
        # 5. Akoure Vayet extends Akoure, once, mid-sentence (after a quote mark
        #    and 'from', so not a sentence start)
        f = fuller[("Akoure", 0)]
        assert f["fuller_name"] == "Akoure Vayet" and f["occurrences"] == 1, f
        assert f["sentence_start"] is False
        # "Lirene Doirellin" is already a primary name -> never a fuller name
        assert ("Doirellin", 0) not in fuller and ("Doirellin", 1) not in fuller
        # 'Red Ajah' must not become a fuller name of the noisy row 'Red'
        assert ("Red", 0) not in fuller
        # an existing alias suppresses the candidate
        conn = sqlite3.connect(db)
        conn.execute("INSERT INTO aliases (character_id, alias_text, alias_norm, "
                     "alias_type) VALUES (?, 'Akoure Vayet', 'akoure vayet', 'given_name')",
                     (ids["akoure"],))
        conn.commit()
        conn.close()
        assert ("Akoure", 0) not in _refs(_audit(db, tmp), "fuller_name")


def test_sentence_start_flag():
    with tempfile.TemporaryDirectory() as tmp:
        db, conn, ch = _setup(tmp)
        _add(conn, "Rolan")
        conn.execute("UPDATE chapters SET full_text = ? WHERE chapter_id = ?",
                     ("He waited. Perhaps Rolan would come. \u201cSurely Rolan knows.\u201d",
                      ch[0]))
        conn.commit()
        conn.close()
        rep = _audit(db, tmp)
        rolan = {c["fuller_name"]: c["sentence_start"] for c in rep["candidates"]
                 if c["kind"] == "fuller_name" and c["character"] == "Rolan"}
        assert rolan == {"Perhaps Rolan": True, "Surely Rolan": True}, rolan


# ── 8-9: ordinary words and the allowlist ─────────────────────────────────────

def test_ordinary_word_terms():
    with tempfile.TemporaryDirectory() as tmp:
        db, conn, ch = _setup(tmp)
        _add(conn, "Burn", ctype="wolf")
        _add(conn, "Tell Lewin", aliases=[("Tell", "given_name")])
        _add(conn, "Stepper", ctype="horse")
        conn.execute("UPDATE chapters SET full_text = ? WHERE chapter_id = ?", (
            "Burn ran ahead. The fire would burn, and burn, and burn again. "
            "Tell Lewin was told to tell them; tell him and tell her. "
            "Stepper stamped. A stepper is not a horse, nor a stepper.",
            ch[0]))
        conn.execute("UPDATE chapters SET full_text = ? WHERE chapter_id = ?",
                     ("Burn watched. Tell came. Stepper waited.", ch[1]))
        conn.commit()
        conn.close()
        rep = _audit(db, tmp)
        refs = _refs(rep)
        # 'burn' occurs 3x in lowercase -> Burn is not a match term anywhere
        assert not any(k[0] == "Burn" for k in refs), refs.keys()
        # 'tell' 4x -> the bare given_name 'Tell' is dropped (ch1 has only
        # "Tell"), but the two-token primary 'Tell Lewin' still matches in ch0
        assert ("Tell Lewin", 0) in refs and refs[("Tell Lewin", 0)]["occurrences"] == 1
        assert ("Tell Lewin", 1) not in refs
        # 'stepper' only 2x in lowercase -> still a match term in both chapters
        # (matching is case-insensitive, so the two lowercase hits count too)
        assert refs[("Stepper", 0)]["occurrences"] == 3 and ("Stepper", 1) in refs
        assert rep["ordinary_words"] > 0
        # the builder itself: lowercase forms only, 3+ occurrences
        conn = sqlite3.connect(db)
        words = recall_audit.build_ordinary_words(conn)
        conn.close()
        assert {"burn", "tell", "and"} <= words, words
        assert "stepper" not in words and "lewin" not in words


def test_fuller_name_rejects_added_ordinary_word():
    with tempfile.TemporaryDirectory() as tmp:
        db, conn, ch = _setup(tmp)
        _add(conn, "Arymilla")
        _add(conn, "Alsalam")
        _add(conn, "Lion", ctype="horse")
        conn.execute("UPDATE chapters SET full_text = ? WHERE chapter_id = ?", (
            "If Arymilla came, Arymilla Marne would say so; if not now, if "
            "ever, if at all. "
            "King Alsalam ruled; a king is a king is a king. "
            "The White Lion flew over the Lion Throne; white, white, white; "
            "a throne, the throne, his throne.", ch[0]))
        conn.commit()
        conn.close()
        fuller = {(c["character"], c["fuller_name"]) for c in _audit(db, tmp)["candidates"]
                  if c["kind"] == "fuller_name"}
        assert fuller == {("Arymilla", "Arymilla Marne")}, fuller


def test_fuller_name_rejects_added_possessive():
    with tempfile.TemporaryDirectory() as tmp:
        db, conn, ch = _setup(tmp)
        _add(conn, "Arinvar")
        _add(conn, "Jori")
        _add(conn, "Akoure")
        conn.execute("UPDATE chapters SET full_text = ? WHERE chapter_id = ?", (
            "Sheriam's Arinvar stood by the door. "
            "Morvrin\u2019s Jori waited outside. "
            "Akoure Vayet said nothing.", ch[0]))
        conn.commit()
        conn.close()
        fuller = {(c["character"], c["fuller_name"]) for c in _audit(db, tmp)["candidates"]
                  if c["kind"] == "fuller_name"}
        assert fuller == {("Akoure", "Akoure Vayet")}, fuller
        assert recall_audit._is_possessive("Sheriam's") and recall_audit._is_possessive("Morvrin\u2019s")
        assert not recall_audit._is_possessive("Vayet") and not recall_audit._is_possessive("al'Thor")


def test_allowlisted_primary_yields_no_reference():
    with tempfile.TemporaryDirectory() as tmp:
        db, conn, ch = _setup(tmp)
        _add(conn, "the Dark One", ctype="other")
        _add(conn, "the Creator", ctype="other")
        _add(conn, "Dark Dancer", ctype="other")
        conn.execute("UPDATE chapters SET full_text = ? WHERE chapter_id = ?",
                     ("The Dark One stirred and the Creator was silent; the "
                      "Dark Dancer laughed.", ch[0]))
        conn.commit()
        conn.close()
        refs = _refs(_audit(db, tmp))
        assert set(k[0] for k in refs) == {"Dark Dancer"}, refs.keys()


# ── 6: suppression by decisions ───────────────────────────────────────────────

def test_dismissed_decision_suppresses():
    with tempfile.TemporaryDirectory() as tmp:
        db, ch, ids = _world(tmp)
        dec = os.path.join(tmp, "recall_decisions_test.json")
        json.dump([
            {"kind": "missing_reference", "character": "Doirellin", "series_order": 12,
             "chapter_number": 0, "action": "dismiss", "note": "another Doirellin"},
            {"kind": "fuller_name", "character": "Akoure", "fuller_name": "Akoure Vayet",
             "series_order": 12, "chapter_number": 0, "action": "dismiss", "note": "x"},
            {"kind": "fuller_name", "character": "Akoure", "fuller_name": "Akoure Other",
             "series_order": 12, "chapter_number": 0, "action": "dismiss", "note": "no-op"},
        ], open(dec, "w", encoding="utf-8"))
        before = _audit(db, tmp)
        after = _audit(db, tmp, decision_files=[dec])
        assert ("Doirellin", 0) in _refs(before) and ("Doirellin", 0) not in _refs(after)
        assert ("Akoure", 0) in _refs(before, "fuller_name")
        assert ("Akoure", 0) not in _refs(after, "fuller_name")
        assert after["books"][0]["suppressed"] == 2, after["books"][0]
        assert len(after["candidates"]) == len(before["candidates"]) - 2


# ── 7: apply_recall ───────────────────────────────────────────────────────────

def _snapshot(db):
    conn = sqlite3.connect(db)
    rows = []
    for t in ("characters", "aliases", "appearances", "mentions", "review_queue"):
        rows.append(conn.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall())
    conn.close()
    return rows


def test_apply_recall():
    with tempfile.TemporaryDirectory() as tmp:
        db, ch, ids = _world(tmp)
        dec = os.path.join(tmp, "decisions.json")
        json.dump([
            # written as the reviewer saw it ('Akoure'); the fuller_name item
            # runs first and renames the row, the mention then resolves via alias
            {"kind": "missing_reference", "character": "Akoure", "series_order": 12,
             "chapter_number": 0, "action": "mention", "name_used": "Akoure",
             "context": "Yukiri reports a letter from her.", "note": "ok"},
            {"kind": "fuller_name", "character": "Akoure", "fuller_name": "Akoure Vayet",
             "series_order": 12, "chapter_number": 0, "action": "fuller_name", "note": "ok"},
            # Sparrow has a mention in ch0 -> appearance replaces it
            {"kind": "missing_reference", "character": "Sparrow", "series_order": 12,
             "chapter_number": 0, "action": "appearance", "name_used": "Sparrow",
             "notable_actions": "stamps", "note": "on page"},
            # name absent from the chapter text (Elaida is only in ch1) -> refused
            {"kind": "missing_reference", "character": "Elaida", "series_order": 12,
             "chapter_number": 0, "action": "mention", "name_used": "Elaida",
             "context": "x", "note": "wrong chapter"},
            # unknown character -> unresolved
            {"kind": "missing_reference", "character": "Nobody", "series_order": 12,
             "chapter_number": 0, "action": "mention", "name_used": "Nobody", "note": ""},
            {"kind": "missing_reference", "character": "Doirellin", "series_order": 12,
             "chapter_number": 0, "action": "dismiss", "note": "leave it"},
        ], open(dec, "w", encoding="utf-8"))

        # dry run writes nothing
        before = _snapshot(db)
        res = apply_recall.apply(db, dec, commit=False, quiet=True)
        assert _snapshot(db) == before, "dry run must not write"
        statuses = [s for s, _ in res]
        assert statuses == ["applied", "applied", "applied", "refused",
                            "unresolved", "dismissed"], res
        assert "does not occur in the chapter text" in res[3][1], res[3]

        # commit
        res = apply_recall.apply(db, dec, commit=True, quiet=True)
        assert "promoted" in res[0][1] and "Akoure Vayet" in res[0][1], res[0]
        conn = sqlite3.connect(db)
        prim = conn.execute("SELECT primary_name FROM characters WHERE character_id = ?",
                            (ids["akoure"],)).fetchone()[0]
        assert prim == "Akoure Vayet", prim
        al = conn.execute("SELECT alias_text, alias_type, is_primary FROM aliases "
                          "WHERE character_id = ? ORDER BY alias_text", (ids["akoure"],)).fetchall()
        assert al == [("Akoure", "given_name", 0), ("Akoure Vayet", "primary", 1)], al
        m = conn.execute("SELECT chapter_id, name_used, context FROM mentions "
                         "WHERE character_id = ?", (ids["akoure"],)).fetchall()
        assert m == [(ch[0], "Akoure", "Yukiri reports a letter from her.")], m
        # Sparrow: appearance in, mention out, first_chapter_id set
        assert conn.execute("SELECT COUNT(*) FROM mentions WHERE character_id = ?",
                            (ids["sparrow"],)).fetchone()[0] == 0
        app = conn.execute("SELECT chapter_id, name_used, notable_actions, whereabouts "
                           "FROM appearances WHERE character_id = ?", (ids["sparrow"],)).fetchall()
        assert app == [(ch[0], "Sparrow", "stamps", None)], app
        assert conn.execute("SELECT first_chapter_id FROM characters WHERE character_id = ?",
                            (ids["sparrow"],)).fetchone()[0] == ch[0]
        # refused / unresolved wrote nothing
        assert conn.execute("SELECT COUNT(*) FROM mentions WHERE character_id = ?",
                            (ids["elaida"],)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM characters").fetchone()[0] == len(ids), \
            "apply_recall must never create a character"
        conn.close()

        # idempotent: a second commit run changes nothing
        snap = _snapshot(db)
        res2 = apply_recall.apply(db, dec, commit=True, quiet=True)
        assert _snapshot(db) == snap, "second run must be a no-op"
        assert [s for s, _ in res2] == ["skipped", "skipped", "skipped", "refused",
                                        "unresolved", "dismissed"], res2

        # the audit no longer proposes what was applied or dismissed
        rep = _audit(db, tmp, decision_files=[dec])
        assert ("Akoure Vayet", 0) not in _refs(rep) and ("Akoure", 0) not in _refs(rep)
        assert not any(c["character"].startswith("Akoure") for c in rep["candidates"]
                       if c["kind"] == "fuller_name")
        assert ("Doirellin", 0) not in _refs(rep)
        assert ("Akoure Vayet", 1) in _refs(rep), "ch1 reference still open"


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
    print("All recall-audit tests passed.")

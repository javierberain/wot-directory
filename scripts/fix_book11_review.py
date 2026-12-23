#!/usr/bin/env python3
"""
fix_book11_review.py - One-off repairs for wrong auto-matches made while
ingesting Knife of Dreams (slot book11). Every fix below was verified against
chapter text in db/wot_book11.db. Scope: db/wot_book11.db ONLY.

Run order:
    python scripts/fix_book11_review.py --phase pre            # dry-run
    python scripts/fix_book11_review.py --phase pre --commit
    python scripts/resolve_review.py --db db/wot_book11.db --decisions data/review_decisions_b11.json --commit
    python scripts/fix_book11_review.py --phase post           # dry-run
    python scripts/fix_book11_review.py --phase post --commit

Dry-run by default; --commit writes. A .bak is taken before the first write.
Characters are looked up by name, never by hardcoded id. Each step checks its
own preconditions and reports SKIP (already done / not applicable) instead of
guessing, so the script is safe to re-run.

PRE
  P1  Remove alias 'Mandevwin' from Bertain Gallenne. Mandevwin is a one-eyed
      Cairhienin captain of the Band (ch27, ch37); Gallenne is the one-eyed
      Mayener. The alias was added during this run and makes review item #221
      resolve its relationships onto Gallenne.

POST
  1   Doirellin / Lirene Doirellin. The prologue's Doirellin is a male
      Cairhienin Child of the Light; ch24's Lirene Doirellin is a sister in
      the White Tower. They were merged and the man's row renamed after her.
      Rename the row back to 'Doirellin', create 'Lirene Doirellin', and move
      her ch24 appearance and Tower factions to the new row.
  2   Mandevwin. Move Gallenne's ch37 appearance (Mat's battle; 'Gallenne'
      does not occur in ch37) and his ch27 'Band of the Red Hand' membership
      to Mandevwin.
  3   Kurin. 'Kurin' (Sea Folk Windfinder, TPoD ch2-3) and 'Mezar Kurin'
      (Domani Asha'man, WH prologue) are different people. Move the
      Windfinder's appearances (WH ch11, KoD ch32), the Atha'an Miere
      membership, the 'Windfinder' alias and the Sea Folk personality line
      off Mezar Kurin.
  3b  Mair. The extractor wrote 'Malar' for the Accepted the text calls
      'Mair'; correct the appearance label.
  4   Marah (only with --novice-marah-name). WH ch19 Marah is Setalle Anan's
      daughter; KoD ch24 Marah is a Murandian novice. primary_name is UNIQUE,
      so the novice needs a distinguishing name chosen by the curator.
  5   distinct_pairs for every look-alike pair confirmed distinct.
"""
import argparse
import os
import shutil
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from reconcile import norm  # noqa: E402

DB = os.path.join(HERE, "..", "db", "wot_book11.db")
SLOT = "book11"


class Fixer:
    def __init__(self, conn, dry):
        self.c, self.dry = conn, dry

    def say(self, tag, msg):
        print(f"  [{tag}] {msg}")

    def cid(self, name):
        r = self.c.execute("SELECT character_id FROM characters "
                           "WHERE primary_name = ?", (name,)).fetchone()
        return r[0] if r else None

    def chap(self, slot, num):
        r = self.c.execute(
            "SELECT ch.chapter_id FROM chapters ch JOIN books b "
            "ON b.book_id = ch.book_id WHERE b.slot = ? AND "
            "ch.chapter_number = ?", (slot, num)).fetchone()
        if not r:
            sys.exit(f"chapter not found: {slot} ch{num}")
        return r[0]

    def run(self, sql, args=()):
        if not self.dry:
            self.c.execute(sql, args)

    def del_alias(self, cid, text):
        r = self.c.execute("SELECT alias_id FROM aliases WHERE character_id=? "
                           "AND alias_norm=?", (cid, norm(text))).fetchone()
        if not r:
            return self.say("SKIP", f"alias '{text}' not on cid {cid}")
        self.say("DO", f"delete alias '{text}' from cid {cid}")
        self.run("DELETE FROM aliases WHERE alias_id=?", (r[0],))

    def add_alias(self, cid, text, atype, primary=0, notes=None):
        r = self.c.execute("SELECT 1 FROM aliases WHERE character_id=? AND "
                           "alias_norm=?", (cid, norm(text))).fetchone()
        if r:
            return self.say("SKIP", f"alias '{text}' already on cid {cid}")
        self.say("DO", f"add alias '{text}' ({atype}) to cid {cid}")
        self.run("INSERT INTO aliases (character_id, alias_text, alias_norm, "
                 "alias_type, is_primary, notes) VALUES (?,?,?,?,?,?)",
                 (cid, text, norm(text), atype, primary, notes))

    def move_appearance(self, src, dst, chapter_id, label):
        a = self.c.execute("SELECT appearance_id FROM appearances WHERE "
                           "character_id=? AND chapter_id=?",
                           (src, chapter_id)).fetchone()
        if not a:
            return self.say("SKIP", f"{label}: no appearance on source")
        if dst is None:
            return self.say("DO", f"{label}: move appearance to the new row")
        if self.c.execute("SELECT 1 FROM appearances WHERE character_id=? AND "
                          "chapter_id=?", (dst, chapter_id)).fetchone():
            self.say("DO", f"{label}: target already has this chapter; "
                           f"deleting the misattributed duplicate")
            return self.run("DELETE FROM appearances WHERE appearance_id=?",
                            (a[0],))
        self.say("DO", f"{label}: move appearance cid {src} -> {dst}")
        self.run("UPDATE appearances SET character_id=? WHERE appearance_id=?",
                 (dst, a[0]))

    def fix_name_used(self, cid, chapter_id, wrong, right):
        r = self.c.execute("SELECT appearance_id FROM appearances WHERE "
                           "character_id=? AND chapter_id=? AND name_used=?",
                           (cid, chapter_id, wrong)).fetchone()
        if not r:
            return self.say("SKIP", f"no appearance labelled '{wrong}' on "
                                    f"cid {cid}")
        self.say("DO", f"appearance label '{wrong}' -> '{right}' (cid {cid})")
        self.run("UPDATE appearances SET name_used=? WHERE appearance_id=?",
                 (right, r[0]))

    def move_faction(self, src, dst, faction, label, only_chapter=None):
        q = ("SELECT cf.faction_id, cf.first_chapter_id FROM character_factions"
             " cf JOIN factions f USING(faction_id) WHERE cf.character_id=? "
             "AND f.name=?")
        r = self.c.execute(q, (src, faction)).fetchone()
        if not r:
            return self.say("SKIP", f"{label}: '{faction}' not on source")
        if only_chapter is not None and r[1] != only_chapter:
            return self.say("SKIP", f"{label}: '{faction}' on source predates "
                                    f"this book; left alone")
        if dst is not None and self.c.execute(
                "SELECT 1 FROM character_factions WHERE character_id=? AND "
                "faction_id=?", (dst, r[0])).fetchone():
            self.say("DO", f"{label}: target already in '{faction}'; "
                           f"removing it from source")
            return self.run("DELETE FROM character_factions WHERE "
                            "character_id=? AND faction_id=?", (src, r[0]))
        self.say("DO", f"{label}: move faction '{faction}' cid {src} -> "
                       f"{dst if dst is not None else 'new row'}")
        if dst is not None:
            self.run("UPDATE character_factions SET character_id=? WHERE "
                     "character_id=? AND faction_id=?", (dst, src, r[0]))

    def create(self, name, ctype, nationality, first_chapter_id, aliases):
        self.say("DO", f"create character '{name}' ({ctype}, {nationality})")
        if self.dry:
            return None
        cur = self.c.execute(
            "INSERT INTO characters (primary_name, character_type, "
            "nationality, first_chapter_id) VALUES (?,?,?,?)",
            (name, ctype, nationality, first_chapter_id))
        new = cur.lastrowid
        self.add_alias(new, name, "primary", 1)
        for text, atype in aliases:
            self.add_alias(new, text, atype)
        return new

    def distinct(self, a, b, note):
        ia, ib = self.cid(a), self.cid(b)
        if not ia or not ib:
            return self.say("SKIP", f"distinct {a} / {b}: row missing "
                                    f"({ia}, {ib})")
        lo, hi = sorted((ia, ib))
        if self.c.execute("SELECT 1 FROM distinct_pairs WHERE cid_low=? AND "
                          "cid_high=?", (lo, hi)).fetchone():
            return self.say("SKIP", f"distinct {a} / {b}: already recorded")
        self.say("DO", f"distinct_pairs: {a} ({ia}) / {b} ({ib})")
        self.run("INSERT INTO distinct_pairs (cid_low, cid_high, note) "
                 "VALUES (?,?,?)", (lo, hi, f"{a} / {b}: {note}"))


def phase_pre(f):
    print("\nP1  Gallenne: remove alias 'Mandevwin'")
    g = f.cid("Bertain Gallenne")
    if not g:
        sys.exit("Bertain Gallenne not found")
    f.del_alias(g, "Mandevwin")


def phase_post(f, novice_marah_name):
    c = f.c
    ch0, ch24 = f.chap(SLOT, 0), f.chap(SLOT, 24)
    ch27, ch32, ch37 = f.chap(SLOT, 27), f.chap(SLOT, 32), f.chap(SLOT, 37)

    # ---- 1. Doirellin / Lirene Doirellin ---------------------------------
    print("\n1   Doirellin / Lirene Doirellin")
    man, lirene = f.cid("Doirellin"), f.cid("Lirene Doirellin")
    if man and lirene:
        f.say("SKIP", "both rows already exist")
    elif lirene and not man:
        row = c.execute("SELECT first_chapter_id FROM characters WHERE "
                        "character_id=?", (lirene,)).fetchone()
        if row[0] != ch0:
            sys.exit("'Lirene Doirellin' does not start in the prologue; "
                     "state is not what this fix expects. Stopping.")
        merged = lirene
        f.say("DO", f"rename cid {merged} 'Lirene Doirellin' -> 'Doirellin'")
        f.run("UPDATE characters SET primary_name='Doirellin', "
              "updated_at=datetime('now') WHERE character_id=?", (merged,))
        f.del_alias(merged, "Lirene Doirellin")
        f.del_alias(merged, "Lirene")
        f.say("DO", "mark alias 'Doirellin' as the primary alias")
        f.run("UPDATE aliases SET alias_type='primary', is_primary=1 WHERE "
              "character_id=? AND alias_norm=?", (merged, norm("Doirellin")))
        new = f.create("Lirene Doirellin", "human", "Cairhien", ch24,
                       [("Lirene", "given_name")])
        f.move_appearance(merged, new, ch24, "ch24 Lirene")
        for fac in ("White Tower", "Red Ajah"):
            f.move_faction(merged, new, fac, "ch24 Lirene", only_chapter=ch24)
    else:
        f.say("SKIP", "neither row found; nothing to split")

    # ---- 2. Mandevwin ----------------------------------------------------
    print("\n2   Mandevwin / Bertain Gallenne")
    g, m = f.cid("Bertain Gallenne"), f.cid("Mandevwin")
    if not m:
        f.say("SKIP", "no 'Mandevwin' row yet. Run resolve_review.py with "
                      "data/review_decisions_b11.json first (item #221).")
    else:
        f.move_appearance(g, m, ch37, "ch37 Mandevwin")
        f.fix_name_used(m, ch37, "Bertain Gallenne", "Mandevwin")
        f.move_faction(g, m, "Band of the Red Hand", "ch27 Mandevwin",
                       only_chapter=ch27)
        f.del_alias(g, "Mandevwin")

    # ---- 3. Kurin / Mezar Kurin ------------------------------------------
    print("\n3   Kurin (Windfinder) / Mezar Kurin (Asha'man)")
    k, mk = f.cid("Kurin"), f.cid("Mezar Kurin")
    if not k or not mk:
        f.say("SKIP", f"row missing (Kurin={k}, Mezar Kurin={mk})")
    else:
        f.move_appearance(mk, k, ch32, "KoD ch32 Windfinder")
        f.move_appearance(mk, k, f.chap("book9", 11), "WH ch11 Windfinder")
        f.move_faction(mk, k, "Atha'an Miere", "Windfinder")
        f.del_alias(mk, "Windfinder")
        sea = "Contemptuous of land-dwellers; stone-faced"
        p = c.execute("SELECT personality FROM characters WHERE "
                      "character_id=?", (mk,)).fetchone()[0]
        pk = c.execute("SELECT personality FROM characters WHERE "
                       "character_id=?", (k,)).fetchone()[0]
        if p == sea:
            f.say("DO", "move the Sea Folk personality line from Mezar Kurin "
                        "to Kurin")
            f.run("UPDATE characters SET personality=NULL WHERE "
                  "character_id=?", (mk,))
            if not pk:
                f.run("UPDATE characters SET personality=? WHERE "
                      "character_id=?", (sea, k))
        else:
            f.say("SKIP", "Mezar Kurin personality is not the Sea Folk line")

    print("\n3b  Mair: appearance label")
    mair = f.cid("Mair")
    if mair:
        f.fix_name_used(mair, ch24, "Malar", "Mair")
    else:
        f.say("SKIP", "no 'Mair' row yet (review item #219)")

    # ---- 4. Marah --------------------------------------------------------
    print("\n4   Marah (Anan's daughter) / Marah (Murandian novice)")
    marah = f.cid("Marah")
    if not novice_marah_name:
        f.say("SKIP", "no --novice-marah-name given; ch24 appearance stays on "
                      "Setalle Anan's daughter until a name is chosen")
    elif f.cid(novice_marah_name):
        f.say("SKIP", f"'{novice_marah_name}' already exists")
    elif not marah:
        f.say("SKIP", "'Marah' not found")
    else:
        new = f.create(novice_marah_name, "human", "Murandy", ch24,
                       [("Marah", "given_name")])
        f.move_appearance(marah, new, ch24, "ch24 novice Marah")
        f.move_faction(marah, new, "White Tower", "ch24 novice Marah",
                       only_chapter=ch24)
        age = c.execute("SELECT age FROM characters WHERE character_id=?",
                        (marah,)).fetchone()[0]
        if age == "about 15":
            f.say("DO", "restore Anan's daughter's age to 'young'; move "
                        "'about 15' to the novice")
            f.run("UPDATE characters SET age='young' WHERE character_id=?",
                  (marah,))
            if new is not None:
                f.run("UPDATE characters SET age='about 15', physical_traits="
                      "'stocky, mischievous blue eyes' WHERE character_id=?",
                      (new,))

    # ---- 5. distinct pairs -----------------------------------------------
    print("\n5   distinct_pairs")
    pairs = [
        ("Doirellin", "Lirene Doirellin",
         "Child of the Light (KoD prologue) vs Tower sister (KoD ch24)"),
        ("Mandevwin", "Bertain Gallenne",
         "one-eyed Band captain (Cairhien) vs one-eyed Winged Guards captain"),
        ("Kurin", "Mezar Kurin", "Sea Folk Windfinder vs Domani Asha'man"),
        ("Norie", "Norine", "damane (KoD ch4) vs White sister"),
        ("Camrin", "Carin", "Altaran man in Maderin vs Tarasin Palace woman"),
        ("Mistress Heilin", "Mistress Wellin",
         "Maderin innkeeper vs Tower clerk (New Spring)"),
        ("Jera", "Jeral", "Maderin serving maid vs Child of the Light"),
        ("Fireheart", "Cowin Gemallan",
         "Elayne's gelding vs Cowin 'Fairheart'"),
        ("Mistress Anford", "Reene Harfor", "Map Room clerk vs First Maid"),
        ("Mair", "Alar", "Arafellin Accepted vs Ogier Elder"),
        ("Aldin", "Caldin", "Amadician bookkeeper vs Aiel"),
    ]
    if novice_marah_name:
        pairs.append(("Marah", novice_marah_name,
                      "Setalle Anan's daughter vs Murandian novice"))
    for a, b, note in pairs:
        f.distinct(a, b, note)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", choices=("pre", "post"), required=True)
    ap.add_argument("--db", default=DB)
    ap.add_argument("--novice-marah-name",
                    help="primary name for the Murandian novice Marah (ch24)")
    ap.add_argument("--commit", action="store_true")
    a = ap.parse_args()
    if not os.path.exists(a.db):
        sys.exit(f"DB not found: {a.db}")
    dry = not a.commit
    if not dry:
        bak = a.db + f".pre-b11-review-fixes-{a.phase}.bak"
        shutil.copy2(a.db, bak)
        print(f"Backup -> {bak}")
    conn = sqlite3.connect(a.db)
    f = Fixer(conn, dry)
    print(f"{'DRY-RUN' if dry else 'COMMIT'}  phase={a.phase}  db={a.db}")
    if a.phase == "pre":
        phase_pre(f)
    else:
        phase_post(f, a.novice_marah_name)
    if dry:
        print("\nDry-run complete. Re-run with --commit to apply.")
    else:
        conn.commit()
        print("\nCommitted.")
    conn.close()


if __name__ == "__main__":
    main()

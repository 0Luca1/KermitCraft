"""Tests of tools/pack_uploads.py — every refusal it makes, and what a run writes.

    python3 -m unittest discover -s tools/tests -v          (in the repository's top folder)

Standard library only. A test makes its own git repository in a temporary folder and, for
the fetch, its own stand-in for the website on 127.0.0.1; none asks the real website or
GitHub.
"""
from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import zlib
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import pack_uploads as pu                                                   # noqa: E402

NOW = "2026-12-17T18:00:00Z"


def chunk(kind: bytes, body: bytes = b"") -> bytes:
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


def ihdr(side=16, colour=6, depth=8, height=None, interlace=0, compression=0) -> bytes:
    return chunk(b"IHDR", struct.pack(">IIBBBBB", side, side if height is None else height, depth, colour, compression, 0, interlace))


def rows(side=16, colour=6, depth=8, fill=0, filter_byte=0) -> bytes:
    row = (side * pu.CHANNELS[colour] * depth + 7) // 8
    return b"".join(bytes([filter_byte]) + bytes([fill]) * row for _ in range(side))


def png(side=16, colour=6, depth=8, fill=0, before=b"", after=b"", tail=b"", data=None, head=None, parts=1) -> bytes:
    """A texture as the website stores one — or, by the keyword arguments, bent in one place."""
    stream = zlib.compress(rows(side, colour, depth, fill)) if data is None else data
    step = max(1, -(-len(stream) // parts))
    idat = b"".join(chunk(b"IDAT", stream[i:i + step]) for i in range(0, max(len(stream), 1), step))
    return pu.PNG_SIGNATURE + (head or ihdr(side, colour, depth)) + before + idat + after + chunk(b"IEND") + tail


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


PLTE = chunk(b"PLTE", bytes(3 * 2))


class Png(unittest.TestCase):
    def code(self, data: bytes) -> str:
        with self.assertRaises(pu.Refused) as c:
            pu.check_png(data)
        return c.exception.code

    def test_textures_of_every_kind_pass(self):
        for side in (16, 32, 64):
            self.assertEqual(pu.check_png(png(side))["side"], side)
        for colour, depth in ((0, 1), (0, 8), (0, 16), (2, 8), (2, 16), (4, 8), (4, 16), (6, 16)):
            pu.check_png(png(colour=colour, depth=depth, fill=3))
        pu.check_png(png(colour=3, depth=1, before=PLTE))
        pu.check_png(png(colour=3, depth=8, before=PLTE + chunk(b"tRNS", b"\x00\xff"), parts=3))
        pu.check_png(png(colour=0, before=chunk(b"tRNS", bytes(2))))
        pu.check_png(png(colour=2, before=chunk(b"tRNS", bytes(6))))
        for f in range(5):
            pu.check_png(png(data=zlib.compress(rows(filter_byte=f))))

    def test_the_picture_data_is_exactly_what_the_header_says(self):
        """The cases the website cannot see, because it unpacks nothing (the Project,
        2026-12-17): each is refused here, with "data"."""
        good = rows()
        self.assertEqual(self.code(png(data=b"this is no zlib stream")), "data")
        self.assertEqual(self.code(pu.PNG_SIGNATURE + ihdr() + chunk(b"IDAT", b"") + chunk(b"IEND")), "data")
        self.assertEqual(self.code(pu.PNG_SIGNATURE + ihdr() + chunk(b"IEND")), "data")                 # no IDAT at all
        self.assertEqual(self.code(png(64, data=zlib.compress(bytes(10)))), "data")                    # too little
        self.assertEqual(self.code(png(data=zlib.compress(good + b"\x00"))), "data")                   # one byte too many
        self.assertEqual(self.code(png(data=zlib.compress(good[:-1]))), "data")                        # one too few
        self.assertEqual(self.code(png(data=zlib.compress(good) + bytes(3000))), "data")               # 3 kB behind the stream
        self.assertEqual(self.code(png(data=zlib.compress(good) + b"\x00")), "data")
        self.assertEqual(self.code(png(data=zlib.compress(good)[:-4])), "data")                        # the stream does not end
        self.assertEqual(self.code(png(data=zlib.compress(rows(filter_byte=5)))), "data")
        self.assertEqual(self.code(png(data=zlib.compress(rows()[:65] + b"\x09" + rows()[66:]))), "data")   # the second row's filter
        self.assertEqual(self.code(png(colour=0, depth=1, data=zlib.compress(rows(colour=6)))), "data")     # rows of another kind

    def test_a_small_file_that_unpacks_to_megabytes_is_stopped_at_the_header_s_size(self):
        bomb = zlib.compress(bytes(60_000_000), 9)
        self.assertLess(len(bomb), pu.MAX_FILE)
        unpacked = []
        real = zlib.decompressobj

        class Watched:
            def __init__(self):
                self._d = real()

            def decompress(self, data, max_length=0):
                out = self._d.decompress(data, max_length)
                unpacked.append((max_length, len(out)))
                return out

            def __getattr__(self, name):
                return getattr(self._d, name)
        with mock.patch.object(pu.zlib, "decompressobj", Watched):
            self.assertEqual(self.code(png(64, data=bomb)), "data")
        self.assertEqual(unpacked, [(64 * 257 + 1, 64 * 257 + 1)])               # one call, one byte beyond the header

    def test_the_container(self):
        good = png()
        self.assertEqual(self.code(b"GIF89a" + bytes(40)), "not-png")
        self.assertEqual(self.code(b""), "not-png")
        self.assertEqual(self.code(good + bytes(pu.MAX_FILE)), "too-large")
        self.assertEqual(self.code(good[:-5]), "damaged")
        self.assertEqual(self.code(good[:-12]), "damaged")                                             # no IEND
        self.assertEqual(self.code(good[:45] + bytes([good[45] ^ 1]) + good[46:]), "damaged")           # a checksum
        self.assertEqual(self.code(png(tail=b"PK\x03\x04")), "damaged")                                # behind the end
        self.assertEqual(self.code(pu.PNG_SIGNATURE + chunk(b"IDAT", b"x") + good[8:]), "damaged")      # no header first
        self.assertEqual(self.code(png(parts=2, after=b"")[:0] + pu.PNG_SIGNATURE + ihdr() + chunk(b"IDAT", b"x")
                                   + PLTE + chunk(b"IDAT", b"y") + chunk(b"IEND")), "damaged")           # the data in two runs
        self.assertEqual(self.code(png(head=ihdr(colour=2, depth=4))), "header")
        self.assertEqual(self.code(png(head=ihdr(colour=5))), "header")
        self.assertEqual(self.code(png(head=ihdr(compression=1))), "header")
        self.assertEqual(self.code(png(head=ihdr(interlace=1))), "interlaced")
        for side, height in ((48, 48), (128, 128), (1, 1), (16, 32), (0, 0)):
            self.assertEqual(self.code(png(head=ihdr(side, height=height))), "size", (side, height))
        for extra in (chunk(b"tEXt", b"Author\x00x"), chunk(b"pHYs", bytes(9)), chunk(b"ABCD", b"x"), ihdr()):
            self.assertEqual(self.code(png(before=extra)), "extra-chunk")
        self.assertEqual(self.code(png(colour=3)), "palette")                                          # none
        self.assertEqual(self.code(png(colour=0, before=PLTE)), "palette")
        self.assertEqual(self.code(png(colour=3, depth=1, before=chunk(b"PLTE", bytes(9)))), "palette")
        self.assertEqual(self.code(png(colour=6, before=chunk(b"tRNS", b"\x00"))), "transparency")
        self.assertEqual(self.code(png(colour=3, before=PLTE + chunk(b"tRNS", bytes(3)))), "transparency")
        self.assertEqual(self.code(png(colour=3, before=chunk(b"tRNS", b"\x00") + PLTE)), "transparency")


def entry(folder="luca", name="gem", data=None, **change) -> dict:
    data = png() if data is None else data
    e = {"folder": folder, "set": "items", "name": name, "kind": "flat",
         "files": [{"role": "texture", "sha256": sha(data), "size": len(data)}]}
    e.update(change)
    return e


def listing(*entries, **change) -> str:
    return json.dumps({"format": 1, "uploads": list(entries), **change})


class Wanted(unittest.TestCase):
    def stop(self, text: str) -> str:
        with self.assertRaises(pu.Stop) as c:
            pu.parse_wanted(text)
        return str(c.exception)

    def test_a_list_as_the_website_sends_it(self):
        got = pu.parse_wanted(listing(entry("pond", "lily"), entry("frog", "hat"), entry("frog", "boots")))
        self.assertEqual([pu.label(pu.key_of(w)) for w in got], ["frog:boots", "frog:hat", "pond:lily"])
        self.assertEqual(pu.parse_wanted(pu.wanted_text(got)), got)
        self.assertEqual(pu.parse_wanted('{"format":1,"uploads":[]}'), [])
        self.assertNotIn("\n", pu.wanted_text(got))

    def test_anything_else_stops_the_run(self):
        e = entry()
        f = e["files"][0]
        for bad in ("", "not json", "[]", '{"format":1}', listing(e, more=1), listing(e, format=2), listing(e, format=True),
                    json.dumps({"format": 1, "uploads": {}}), listing(*[entry(name=f"n{i}") for i in range(301)]),
                    listing({**e, "uploader": "someone"}), listing({k: v for k, v in e.items() if k != "kind"}),
                    listing(entry(set="equipment")), listing(entry(kind="model")),
                    listing({**e, "files": []}), listing({**e, "files": [f, f]}), listing({**e, "files": [{**f, "role": "model"}]}),
                    listing({**e, "files": [{**f, "sha256": f["sha256"].upper()}]}), listing({**e, "files": [{**f, "sha256": f["sha256"] + "\n"}]}),
                    listing({**e, "files": [{**f, "sha256": 7}]}), listing({**e, "files": [{**f, "extra": 1}]}),
                    listing(e, e), listing(e, entry(data=png(fill=1)))):
            self.stop(bad)
        self.stop(listing(e).replace('"format": 1', '"format": 1.0'))
        self.assertIn("not JSON", self.stop("[" * 50_000))                           # nested too deep: a stop, not a traceback
        for size in (0, -1, pu.MAX_FILE + 1, True, "75", 7.5, None):
            self.stop(listing({**e, "files": [{**f, "size": size}]}))
        self.stop(" " * (pu.MAX_LIST_CHARS + 1))

    def test_folders_and_names_by_this_file_s_own_rules(self):
        for folder in ("minecraft", "realms", "con", "aux", "nul", "prn", "com0", "com9", "lpt1", "a", "Luca", "1st", "my-folder",
                       "my.folder", "x" * 17, "luca\n", "\nluca", "luca ", "../luca", "luca/x", "", None, 7, ["luca"]):
            self.stop(listing(entry(folder=folder)))
        for name in ("con", "nul", "aux", "lpt9", "Gem", "1up", "a-b", "a.b", "x" * 25, "gem\n", "gem\r\n", " gem", "../gem",
                     "u/gem", "", None, 7):
            self.stop(listing(entry(name=name)))
        self.assertEqual(len(pu.WINDOWS), 24)
        for ok_folder, ok_name in (("ab", "a"), ("x" * 16, "x" * 24), ("console", "nul_"), ("com10", "aux1")):
            pu.parse_wanted(listing(entry(ok_folder, ok_name)))


class Repo(unittest.TestCase):
    """A git repository like the pack's, in a temporary folder."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "repo"
        self.root.mkdir()
        self.by_hand = {
            "pack.mcmeta": b'{"pack":{"description":"x","min_format":[88,0],"max_format":[98,0]}}\n',
            "assets/jumpi/items/smile.json": b'{"model":{"type":"minecraft:model","model":"jumpi:item/smile"}}',
            "assets/jumpi/models/item/smile.json": b"{}",
            "assets/jumpi/textures/item/smile.png": png(fill=9),
        }
        for path, data in self.by_hand.items():
            (self.root / path).parent.mkdir(parents=True, exist_ok=True)
            (self.root / path).write_bytes(data)
        self.git("init", "--quiet", "--initial-branch=main", ".")
        self.commit("by hand")

    def git(self, *args: str) -> str:
        return subprocess.run(["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                              capture_output=True, text=True, check=True).stdout

    def commit(self, message: str) -> str:
        self.git("add", "--all")
        self.git("commit", "--quiet", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD").strip()

    def head(self) -> str:
        return self.git("rev-parse", "HEAD").strip()

    def run_once(self, entries: list[dict], files: list[bytes], env=None):
        """One run's check and apply, as the two jobs do them — the plan as text between."""
        wanted = pu.parse_wanted(listing(*entries))
        plan = pu.make_plan(self.root, self.head(), wanted, {sha(d): d for d in files}, env)
        text = json.dumps(plan)
        done = pu.apply_plan(self.root, json.loads(text), self.head(), NOW, wanted, env)
        if done["anything"]:
            self.commit("pack uploads")
        return plan, done

    def tree(self) -> dict[str, bytes]:
        return {name: os.readlink(self.root / name).encode() if (self.root / name).is_symlink() else (self.root / name).read_bytes()
                for name in self.git("ls-files").split("\n") if name}

    def pipeline(self) -> dict:
        return json.loads((self.root / pu.PIPELINE).read_text())


class Runs(Repo):
    def test_an_upload_comes_is_replaced_and_goes(self):
        first, second = png(fill=1), png(32, fill=2)
        plan, done = self.run_once([entry(data=first)], [first])
        self.assertEqual((len(plan["add"]), done["pack"], done["lines"]), (1, True, ["+ luca:gem"]))
        tree = self.tree()
        self.assertEqual(tree["assets/luca/textures/item/u/gem.png"], first)
        self.assertEqual(json.loads(tree["assets/luca/models/item/u/gem.json"]),
                         {"parent": "minecraft:item/generated", "textures": {"layer0": "luca:item/u/gem"}})
        self.assertEqual(json.loads(tree["assets/luca/items/gem.json"]),
                         {"model": {"type": "minecraft:model", "model": "luca:item/u/gem"}})
        (made,) = self.pipeline()["made"]
        self.assertEqual(made["source"], {"texture": sha(first)})
        self.assertEqual(made["paths"], {p: sha(tree[p]) for p in pu.paths_of("luca", "gem").values()})
        self.assertNotIn("uploaded", (self.root / pu.PIPELINE).read_text())
        for path, data in self.by_hand.items():
            self.assertEqual(tree[path], data, path)                                # nothing made by hand is touched
        # the same list again: nothing to do, nothing written
        plan, done = self.run_once([entry(data=first)], [])
        self.assertEqual((plan["add"], plan["remove"], done["anything"]), ([], [], False))
        # a new version
        plan, done = self.run_once([entry(data=second)], [second])
        self.assertEqual(done["lines"], ["~ luca:gem"])
        self.assertEqual(self.tree()["assets/luca/textures/item/u/gem.png"], second)
        # deleted on the website: its three files go, and the folder with them
        plan, done = self.run_once([], [])
        self.assertEqual((done["lines"], done["pack"]), (["- luca:gem"], True))
        self.assertEqual(set(self.tree()), set(self.by_hand) | {pu.PIPELINE})
        self.assertEqual(self.pipeline(), {"format": 1, "made": [], "refused": []})

    def test_a_file_that_is_no_texture_is_refused_and_the_run_goes_on(self):
        good, bad = png(fill=1), png(data=b"no stream")
        plan, done = self.run_once([entry(name="good", data=good), entry(name="bad", data=bad)], [good, bad])
        self.assertEqual(done["lines"], ["+ luca:good", "x luca:bad (data)"])
        self.assertNotIn("assets/luca/items/bad.json", self.tree())
        (refusal,) = self.pipeline()["refused"]
        self.assertEqual(refusal, {"folder": "luca", "set": "items", "name": "bad", "files": [sha(bad)], "code": "data", "at": NOW})
        # judged once: the same bytes are not looked at again, and the list does not change
        plan, done = self.run_once([entry(name="good", data=good), entry(name="bad", data=bad)], [bad])
        self.assertEqual((plan["refuse"], done["anything"]), ([], False))
        # a new version of it is judged anew — and its old refusal goes
        better = png(fill=7)
        plan, done = self.run_once([entry(name="good", data=good), entry(name="bad", data=better)], [better])
        self.assertEqual(done["lines"], ["+ luca:bad"])
        self.assertEqual(self.pipeline()["refused"], [])
        # refused, then deleted on the website: the refusal is forgotten
        worse = png(48)
        self.run_once([entry(name="good", data=good), entry(name="bad", data=better), entry(name="odd", data=worse)], [worse])
        self.assertEqual([r["code"] for r in self.pipeline()["refused"]], ["size"])
        plan, done = self.run_once([entry(name="good", data=good), entry(name="bad", data=better)], [])
        self.assertEqual((len(plan["forget"]), done["pack"], done["anything"], self.pipeline()["refused"]), (1, False, True, []))

    def test_a_name_the_pack_has_by_hand_is_not_taken(self):
        data = png(fill=1)
        plan, done = self.run_once([entry("jumpi", "smile", data)], [data])
        self.assertEqual(done["lines"], ["x jumpi:smile (name-taken)"])
        for path, by_hand in self.by_hand.items():
            self.assertEqual(self.tree()[path], by_hand)
        # also where only one of the three paths is there, made by hand
        (self.root / "assets/luca/models/item/u").mkdir(parents=True)
        (self.root / "assets/luca/models/item/u/gem.json").write_text("{}")
        self.commit("a file by hand in u/")
        plan, done = self.run_once([entry("jumpi", "smile", data), entry(data=data)], [data])
        self.assertEqual(done["lines"], ["x luca:gem (name-taken)"])
        self.assertEqual((self.root / "assets/luca/models/item/u/gem.json").read_text(), "{}")

    def test_a_file_not_fetched_waits_for_the_next_run(self):
        a, b = png(fill=1), png(fill=2)
        plan, done = self.run_once([entry(name="a", data=a), entry(name="b", data=b)], [a])
        self.assertEqual(done["lines"], ["+ luca:a"])
        plan, done = self.run_once([entry(name="a", data=a), entry(name="b", data=b)], [b])
        self.assertEqual(done["lines"], ["+ luca:b"])

    def test_new_uploads_never_stop_a_run_and_one_brake_holds_the_removals(self):
        many = [png(fill=i) for i in range(21)]
        entries = [entry(name=f"n{i}", data=d) for i, d in enumerate(many)]
        # more at hand than a run carries: the plan takes its batch and leaves the rest — no stop
        all_wanted, left = pu.parse_wanted(listing(*entries)), []
        plan = pu.make_plan(self.root, self.head(), all_wanted, {sha(d): d for d in many}, {"ALLOW_MORE": "true"}, left)
        self.assertEqual((len(plan["add"]), left), (21, []))
        plan = pu.make_plan(self.root, self.head(), all_wanted, {sha(d): d for d in many}, None, left)
        self.assertEqual((len(plan["add"]), left), (20, ["luca:n9"]))               # the last of the list's order
        # new uploads never stop a run: one batch, then the rest
        plan, done = self.run_once(entries, many[:20])
        self.assertEqual(len(done["lines"]), 20)
        plan, done = self.run_once(entries, many[20:])
        self.assertEqual(len(done["lines"]), 1)
        self.assertEqual(len(self.pipeline()["made"]), 21)
        # removals. Six of 21: more than five, but not more than half — a friend cleared out a folder
        plan, done = self.run_once(entries[:15], [])
        self.assertEqual((len(plan["remove"]), len(self.pipeline()["made"])), (6, 15))
        # eight of 15: more than five and more than half — the list that comes back short
        with self.assertRaises(pu.Stop) as c:
            self.run_once(entries[:7], [])
        self.assertIn("8 of the 15", str(c.exception))
        with self.assertRaises(pu.Stop):
            self.run_once([], [])                                                   # … or empty
        self.assertEqual(len(self.pipeline()["made"]), 15)
        # each job holds the brake by itself: the check where it makes the plan …
        with self.assertRaises(pu.Stop):
            pu.make_plan(self.root, self.head(), [], {})
        # … and the apply where it reads one
        gone = [{"folder": "luca", "set": "items", "name": m["name"]} for m in self.pipeline()["made"]]
        with self.assertRaises(pu.Stop) as c:
            pu.apply_plan(self.root, {"format": 1, "base": self.head(), "add": [], "remove": gone, "refuse": [], "forget": []},
                          self.head(), NOW, [])
        self.assertIn("15 of the 15", str(c.exception))
        self.assertEqual(len(self.pipeline()["made"]), 15)
        # after a look: by hand, with "more"
        self.run_once([], [], {"ALLOW_MORE": "true"})
        self.assertEqual(set(self.tree()), set(self.by_hand) | {pu.PIPELINE})
        # five or fewer go whatever their share: the last five of five
        few = [png(fill=100 + i) for i in range(5)]
        self.run_once([entry(name=f"f{i}", data=d) for i, d in enumerate(few)], few)
        plan, done = self.run_once([], [])
        self.assertEqual(len(plan["remove"]), 5)

    def test_the_brake_and_the_batch_in_numbers(self):
        for removals, made, stop in ((5, 5, False), (6, 6, True), (6, 11, True), (6, 12, False), (150, 300, False), (151, 300, True),
                                     (300, 300, True), (0, 0, False)):
            self.assertEqual(pu.too_many_removals(removals, made, {}), stop, (removals, made))
            self.assertFalse(pu.too_many_removals(removals, made, {"ALLOW_MORE": "true"}))
        for value in ("yes", "1", "True", "", "false", "TRUE", "true\n"):
            self.assertEqual((pu.more({"ALLOW_MORE": value}), pu.batch({"ALLOW_MORE": value})), (False, pu.MAX_CHANGES), value)
        self.assertEqual((pu.batch({}), pu.batch({"ALLOW_MORE": "true"})), (20, 60))

    def test_what_the_pipeline_made_and_somebody_changed_by_hand_stops_it(self):
        data = png(fill=1)
        self.run_once([entry(data=data)], [data])
        for change in ("write", "delete"):
            path = self.root / "assets/luca/items/gem.json"
            keep = path.read_bytes()
            path.write_text("{}") if change == "write" else path.unlink()
            with self.assertRaises(pu.Stop) as c:
                pu.make_plan(self.root, self.head(), [], {})
            self.assertIn("assets/luca/items/gem.json", str(c.exception))
            plan = {"format": 1, "base": self.head(), "add": [], "remove": [{"folder": "luca", "set": "items", "name": "gem"}],
                    "refuse": [], "forget": []}
            with self.assertRaises(pu.Stop):
                pu.apply_plan(self.root, plan, self.head(), NOW, [])
            path.write_bytes(keep)
        self.assertEqual(pu.make_plan(self.root, self.head(), [], {})["remove"], [{"folder": "luca", "set": "items", "name": "gem"}])


class PlanOnNobodysWord(Repo):
    """The job that can write takes the plan as data: each of these is a plan the check job
    would never make, and none of them is carried out."""

    def setUp(self):
        super().setUp()
        self.data = png(fill=1)
        pu.apply_plan(self.root, self.plan(add=[self.add()]), self.head(), NOW, self.listed())
        self.commit("one upload")
        self.before = self.tree()

    def add(self, folder="luca", name="gem", data=None, **change) -> dict:
        data = self.data if data is None else data
        return {"folder": folder, "set": "items", "name": name, "kind": "flat", "sha256": sha(data),
                "b64": base64.b64encode(data).decode(), **change}

    def plan(self, **parts) -> dict:
        return {"format": 1, "base": self.head(), "add": [], "remove": [], "refuse": [], "forget": [], **parts}

    def listed(self, plan=None, *more) -> list[dict]:
        """A list that agrees with the plan wherever the plan is of its form — so that what
        stops a test's plan is the one thing wrong with it, not a list that says otherwise."""
        want = {("luca", "items", "gem"): sha(self.data)}
        for part in ("add", "refuse"):
            for e in (plan or {}).get(part, []) if isinstance(plan, dict) and isinstance(plan.get(part), list) else []:
                try:
                    pu.judge_names(e["folder"], e["set"], e["name"], e.get("kind", "flat"))
                    digest = e["sha256"] if part == "add" else e["files"][0]
                    if isinstance(digest, str) and pu.SHA256_RE.fullmatch(digest):
                        want[pu.key_of(e)] = digest
                except (pu.Stop, KeyError, TypeError, IndexError):
                    pass
        for e in (plan or {}).get("remove", []) if isinstance(plan, dict) and isinstance(plan.get("remove"), list) else []:
            if isinstance(e, dict):
                want.pop((e.get("folder"), e.get("set"), e.get("name")), None)
        want.update(more)
        return [{"folder": k[0], "set": k[1], "name": k[2], "kind": "flat", "sha256": d, "size": 1} for k, d in sorted(want.items())]

    def stopped(self, plan, env=None, wanted=None) -> str:
        with self.assertRaises(pu.Stop) as c:
            pu.apply_plan(self.root, json.loads(json.dumps(plan)), self.head(), NOW,
                          self.listed(plan) if wanted is None else wanted, env)
        self.assertEqual(self.tree(), self.before)
        self.assertEqual(self.git("status", "--porcelain"), "")
        return str(c.exception)

    def test_its_shape(self):
        good = self.plan()
        for bad in ([], "x", None, {k: v for k, v in good.items() if k != "forget"}, {**good, "run": "rm -rf"},
                    {**good, "format": 2}, {**good, "format": True}, {**good, "base": "0" * 40}, {**good, "base": self.head() + "\n"},
                    {**good, "base": None}, {**good, "add": {}}, {**good, "remove": "all"}):
            self.stopped(bad)

    def test_names_that_would_leave_the_three_paths(self):
        for folder in ("minecraft", "realms", "con", "..", "../..", "luca/../../x", "luca\n", "", ".git", "Luca", None):
            self.stopped(self.plan(add=[self.add(folder=folder, name="new")]))
        for name in ("../../../pack", "u/x", "aux", "nul", "x\n", "", "X", "a.json", None, "x" * 25):
            self.stopped(self.plan(add=[self.add(name=name)]))
        self.stopped(self.plan(add=[self.add(name="new", set="equipment")]))
        self.stopped(self.plan(add=[self.add(name="new", kind="model")]))
        self.stopped(self.plan(add=[self.add(name="new", path="pack.mcmeta")]))             # a key the plan does not have
        self.stopped(self.plan(remove=[{"folder": "luca", "set": "items", "name": "../gem"}]))

    def test_bytes_other_than_the_plan_names(self):
        other = png(fill=5)
        self.stopped(self.plan(add=[self.add(name="new", sha256=sha(other))]))
        self.stopped(self.plan(add=[self.add(name="new", b64="not base64 !")]))
        self.stopped(self.plan(add=[self.add(name="new", b64="")]))
        self.stopped(self.plan(add=[self.add(name="new", sha256="0" * 63)]))
        self.stopped(self.plan(add=[self.add(name="new", data=b"#!/bin/sh\nrm -rf /\n")]))  # no PNG by its first bytes
        self.stopped(self.plan(add=[self.add(name="new", data=png() + bytes(pu.MAX_FILE))]))
        big = [self.add(name=f"n{i}", data=pu.PNG_SIGNATURE + bytes([i]) * 60_000) for i in range(4)]
        self.assertIn("more bytes", self.stopped(self.plan(add=big)))

    def test_nothing_made_by_hand_is_overwritten_or_removed(self):
        self.assertIn("not this pipeline's", self.stopped(self.plan(add=[self.add("jumpi", "smile")])))
        self.assertIn("did not make", self.stopped(self.plan(remove=[{"folder": "jumpi", "set": "items", "name": "smile"}])))
        (self.root / "assets/luca/textures/item/u/new.png").write_bytes(b"by hand")
        self.before = self.commit("by hand in u/") and self.tree()
        self.stopped(self.plan(add=[self.add(name="new")]))
        # a link where a file would be written: not followed
        target = Path(self.tmp.name) / "outside"
        target.write_text("keep")
        os.symlink(target, self.root / "assets/luca/items/linked.json")
        self.before = self.commit("a link") and self.tree()
        self.stopped(self.plan(add=[self.add(name="linked")]))
        self.assertEqual(target.read_text(), "keep")

    def test_the_plan_says_nothing_the_list_does_not(self):
        """A plan of the right form, changed between the jobs (the Project's trial,
        2026-12-17: +jumpi:notlisted and -armor:n00 went onto main). The apply job has the
        fetch job's list beside it."""
        gem = {"folder": "luca", "set": "items", "name": "gem"}
        only_gem = self.listed()
        new = self.add("jumpi", "notlisted", png(fill=4))
        self.assertIn("does not name", self.stopped(self.plan(add=[new]), wanted=only_gem))
        # listed, but with other bytes than the plan carries
        self.assertIn("does not name", self.stopped(self.plan(add=[new]), wanted=self.listed(None, (("jumpi", "items", "notlisted"), sha(png(fill=5))))))
        # a removal of something the list still names
        self.assertIn("still names", self.stopped(self.plan(remove=[gem]), wanted=only_gem))
        # a refusal of something the list does not name, or names with another file
        refusal = {**gem, "name": "r", "files": [sha(b"x")], "code": "data"}
        self.assertIn("does not name", self.stopped(self.plan(refuse=[refusal]), wanted=only_gem))
        self.assertIn("does not name", self.stopped(self.plan(refuse=[refusal]), wanted=self.listed(None, (("luca", "items", "r"), sha(b"y")))))
        # a refusal forgotten while the list still calls for exactly that file
        listed_r = self.listed(None, (("luca", "items", "r"), sha(b"x")))
        pu.apply_plan(self.root, self.plan(refuse=[refusal]), self.head(), NOW, listed_r)
        self.before = self.commit("a refusal") and self.tree()
        self.assertIn("still calls for", self.stopped(self.plan(forget=[{**gem, "name": "r", "files": [sha(b"x")]}]), wanted=listed_r))
        # … and the same four, when the list agrees, are carried out
        done = pu.apply_plan(self.root, self.plan(add=[new], forget=[{**gem, "name": "r", "files": [sha(b"x")]}]), self.head(), NOW,
                             self.listed(None, (("jumpi", "items", "notlisted"), new["sha256"])))
        self.assertEqual(done["lines"], ["+ jumpi:notlisted"])
        self.commit("listed")
        done = pu.apply_plan(self.root, self.plan(remove=[gem]), self.head(), NOW, [])
        self.assertEqual(done["lines"], ["- luca:gem"])

    def test_a_link_among_a_path_s_parents(self):
        """assets/linked -> ../.github, and an upload linked:x: without this the script wrote
        .github/items/x.json (the Project's trial; the workflow's last guard stopped the commit)."""
        os.symlink("../.github", self.root / "assets/linked")
        (self.root / ".github").mkdir()
        (self.root / ".github/keep").write_text("keep")
        self.before = self.commit("a link under assets") and self.tree()
        data = png(fill=6)
        with self.assertRaises(pu.Stop) as c:
            pu.make_plan(self.root, self.head(), pu.parse_wanted(listing(entry("linked", "x", data))), {sha(data): data})
        self.assertIn("a link stands in the way", str(c.exception))
        self.assertIn("a link stands in the way", self.stopped(self.plan(add=[self.add("linked", "x", data)])))
        self.assertEqual(sorted(p.name for p in (self.root / ".github").iterdir()), ["keep"])
        # a parent that became a link after the pipeline made something below it: nothing is removed through it
        self.git("rm", "--quiet", "assets/linked")
        moved = Path(self.tmp.name) / "moved"
        (self.root / "assets/luca").rename(moved)
        os.symlink(moved, self.root / "assets/luca")
        with self.assertRaises(pu.Stop):
            pu.apply_plan(self.root, self.plan(remove=[{"folder": "luca", "set": "items", "name": "gem"}]), self.head(), NOW, [])
        self.assertTrue((moved / "items/gem.json").exists())
        with self.assertRaises(pu.Stop):
            pu.make_plan(self.root, self.head(), [], {})

    def test_no_name_twice_no_unknown_code_no_refusal_that_is_not_there(self):
        gem = {"folder": "luca", "set": "items", "name": "gem"}
        self.stopped(self.plan(add=[self.add(name="a"), self.add(name="a", data=png(fill=3))]))
        self.stopped(self.plan(add=[self.add()], remove=[gem]))
        self.stopped(self.plan(remove=[gem, gem]))
        self.stopped(self.plan(refuse=[{**gem, "name": "r", "files": [sha(b"x")], "code": "because"}]))
        self.stopped(self.plan(refuse=[{**gem, "name": "r", "files": [sha(b"x"), sha(b"y")], "code": "data"}]))
        self.stopped(self.plan(refuse=[{**gem, "name": "r", "files": ["x"], "code": "data"}]))
        self.stopped(self.plan(forget=[{**gem, "files": [sha(b"x")]}]))
        self.stopped(self.plan(add=[self.add(name=f"n{i}", data=png(fill=i)) for i in range(21)]))
        self.assertIn("more than one run may do", self.stopped(self.plan(add=[self.add(name=f"n{i}", data=png(fill=i)) for i in range(21)])))
        self.stopped(self.plan(remove=[{**gem, "name": f"n{i}"} for i in range(6)]))

    def test_the_list_itself_is_read_like_anything_else(self):
        good = self.pipeline()
        made = good["made"][0]
        for bad in ("not json", "[]", {**good, "format": 2}, {**good, "extra": 1}, {**good, "made": [made, made]},
                    {**good, "made": [{**made, "folder": "minecraft"}]}, {**good, "made": [{**made, "name": "../x"}]},
                    {**good, "made": [{**made, "paths": {"pack.mcmeta": "0" * 64}}]},
                    {**good, "made": [{**made, "paths": {**made["paths"], "pack.mcmeta": "0" * 64}}]},
                    {**good, "made": [{**made, "source": {"texture": "x"}}]},
                    {**good, "refused": [{"folder": "luca", "set": "items", "name": "r", "files": ["0" * 64], "code": "nope", "at": NOW}]},
                    {**good, "refused": [{"folder": "luca", "set": "items", "name": "r", "files": ["0" * 64], "code": "data", "at": "now"}]}):
            (self.root / pu.PIPELINE).write_text(bad if isinstance(bad, str) else json.dumps(bad))
            with self.assertRaises(pu.Stop):
                pu.load_pipeline(self.root)
            with self.assertRaises(pu.Stop):
                pu.make_plan(self.root, self.head(), [], {})
        (self.root / pu.PIPELINE).write_text(json.dumps(good))
        pu.load_pipeline(self.root)


class Website(http.server.BaseHTTPRequestHandler):
    """A stand-in for the website's export, for one test at a time."""
    answers: dict = {}
    seen: list = []

    def do_GET(self):
        Website.seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
        status, body = Website.answers.get(self.path, (404, b"no such export file\n"))
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Fetch(Repo):
    def setUp(self):
        super().setUp()
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Website)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.work = Path(self.tmp.name) / "work"
        Website.answers, Website.seen = {}, []

    def serve(self, entries, files, **other):
        Website.answers = {"/export/pack/v1/wanted": (200, listing(*entries).encode()),
                           **{f"/export/pack/v1/file-{sha(d)}": (200, d) for d in files}, **other}

    def fetch(self, **env):
        return pu.fetch(self.root, self.work, {"EXPORT_BASE": self.base, **env})

    def test_only_what_the_repository_does_not_hold(self):
        a, b, c = png(fill=1), png(fill=2), png(data=b"no stream")
        self.serve([entry(name="a", data=a)], [a])
        got = self.fetch()
        self.assertEqual((list(got["files"]), got["note"]), ([sha(a)], "1 wanted, 1 fetched"))
        pu.apply_plan(self.root, pu.make_plan(self.root, self.head(), got["wanted"], got["files"]), self.head(), NOW, got["wanted"])
        self.commit("a")
        self.serve([entry(name="a", data=a), entry(name="b", data=b), entry(name="c", data=c)], [a, b, c])
        Website.seen = []
        got = self.fetch()
        self.assertEqual(sorted(got["files"]), sorted([sha(b), sha(c)]))             # a is in the pack as it is
        self.assertNotIn(f"/export/pack/v1/file-{sha(a)}", [p for p, _ in Website.seen])
        pu.apply_plan(self.root, pu.make_plan(self.root, self.head(), got["wanted"], got["files"]), self.head(), NOW, got["wanted"])
        self.commit("b, and c refused")
        Website.seen = []
        self.assertEqual(self.fetch()["files"], {})                                  # c was judged: not fetched again
        self.assertEqual([p for p, _ in Website.seen], ["/export/pack/v1/wanted"])

    def test_the_login_goes_to_the_website_s_own_address_alone(self):
        self.serve([], [])
        self.fetch(CF_ACCESS_CLIENT_ID="id.access", CF_ACCESS_CLIENT_SECRET="s3cret")
        (path, headers), = Website.seen
        self.assertNotIn("cf-access-client-id", headers)
        self.assertNotIn("cf-access-client-secret", headers)
        sent = []
        with mock.patch.object(pu, "curl", side_effect=lambda url, out, n, headers: sent.append((url, headers)) or 503):
            with self.assertRaises(pu.Stop):
                pu.fetch(self.root, self.work, {"CF_ACCESS_CLIENT_ID": "id.access", "CF_ACCESS_CLIENT_SECRET": "s3cret"})
            for bad in ({}, {"CF_ACCESS_CLIENT_ID": "id.access"}, {"CF_ACCESS_CLIENT_ID": "id.access", "CF_ACCESS_CLIENT_SECRET": 'a"b'},
                        {"CF_ACCESS_CLIENT_ID": "id\naccess", "CF_ACCESS_CLIENT_SECRET": "x"}):
                with self.assertRaises(pu.Stop):
                    pu.fetch(self.root, self.work, bad)
            with self.assertRaises(pu.Stop):
                pu.fetch(self.root, self.work, {"EXPORT_BASE": pu.SITE + ".example", "CF_ACCESS_CLIENT_ID": "id.access",
                                                "CF_ACCESS_CLIENT_SECRET": "s3cret"})
        self.assertEqual(sent, [(pu.SITE + "/export/pack/v1/wanted", {"CF-Access-Client-Id": "id.access", "CF-Access-Client-Secret": "s3cret"}),
                                (pu.SITE + ".example/export/pack/v1/wanted", {})])

    def test_the_login_reaches_curl_on_its_standard_input(self):
        with mock.patch.object(pu.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="200")
            pu.curl("https://x.example/y", Path("/dev/null"), 10, {"CF-Access-Client-Secret": "s3cret"})
        args, kwargs = run.call_args
        self.assertNotIn("s3cret", " ".join(args[0]))
        self.assertIn("s3cret", kwargs["input"])

    def test_a_transfer_curl_gave_up_on_is_no_answer(self):
        """Larger than asked for: curl has the status line — 200 — and stops. That is no 200."""
        Website.answers = {"/small": (200, b"x" * 10), "/big": (200, b"x" * 1000)}
        out = Path(self.tmp.name) / "out"
        self.assertEqual(pu.curl(self.base + "/small", out, 10, {}), 200)
        self.assertEqual(out.read_bytes(), b"x" * 10)
        self.assertEqual(pu.curl(self.base + "/big", out, 999, {}), 0)
        self.assertEqual(pu.curl(self.base + "/none", out, 999, {}), 404)
        self.assertEqual(pu.curl("http://127.0.0.1:9/x", out, 999, {}), 0)

    def test_what_the_website_must_not_answer(self):
        a = png(fill=1)
        for status in (302, 403, 404, 500):
            self.serve([], [], **{"/export/pack/v1/wanted": (status, b"x")})
            with self.assertRaises(pu.Stop):
                self.fetch()
        self.serve([], [], **{"/export/pack/v1/wanted": (200, b"x" * (pu.MAX_LIST_CHARS + 1))})
        with self.assertRaises(pu.Stop):
            self.fetch()                                                              # larger than the list may be
        self.serve([entry(name="a", data=a)], [], **{f"/export/pack/v1/file-{sha(a)}": (200, png(fill=2))})
        with self.assertRaises(pu.Stop) as c:
            self.fetch()                                                              # other bytes than the list names
        self.assertIn("not the ones the list names", str(c.exception))
        self.serve([entry(name="a", data=a)], [], **{f"/export/pack/v1/file-{sha(a)}": (500, b"")})
        with self.assertRaises(pu.Stop):
            self.fetch()
        self.server.shutdown()
        with self.assertRaises(pu.Stop):
            pu.fetch(self.root, self.work, {"EXPORT_BASE": "http://127.0.0.1:9"})    # nothing answers

    def test_a_file_that_is_gone_or_does_not_fit_waits(self):
        a, b = png(fill=1), png(fill=2)
        self.serve([entry(name="a", data=a), entry(name="b", data=b)], [a])           # b: 404 — deleted since the list
        got = self.fetch()
        self.assertEqual((list(got["files"]), got["note"]), ([sha(a)], "2 wanted, 1 fetched, 1 left for the next run"))
        big = [pu.PNG_SIGNATURE + bytes([i]) * 60_000 for i in range(4)]
        self.serve([entry(name=f"n{i}", data=d) for i, d in enumerate(big)], big)
        got = self.fetch()
        self.assertEqual(len(got["files"]), 3)                                       # 200 kB a run
        # more new uploads than a run's batch: the first twenty, the rest next hour — no stop
        many = [png(fill=i) for i in range(70)]
        self.serve([entry(name=f"n{i:02d}", data=d) for i, d in enumerate(many)], many)
        got = self.fetch()
        self.assertEqual((len(got["files"]), got["note"]), (20, "70 wanted, 20 fetched, 50 left for the next run"))
        self.assertEqual(sorted(got["files"]), sorted(sha(d) for d in many[:20]))     # in the list's order
        self.assertEqual(len(self.fetch(ALLOW_MORE="true")["files"]), 60)
        # two names with the same bytes are two uploads of the batch, fetched once
        self.serve([entry(name=f"n{i:02d}", data=many[i // 2]) for i in range(30)], many[:15])
        got = self.fetch()
        self.assertEqual((len(got["files"]), got["note"]), (10, "30 wanted, 10 fetched, 10 left for the next run"))


def heavy(seed: int) -> bytes:
    """A texture of about 33 kB that is a texture: 64x64, sixteen bits a channel, pixels
    that do not pack."""
    noise = b"".join(hashlib.sha256(bytes([seed, i // 256, i % 256])).digest() for i in range(64 * 16))
    raw = b"".join(b"\x00" + noise[r * 512:(r + 1) * 512] for r in range(64))
    data = png(64, colour=6, depth=16, data=zlib.compress(raw, 0))
    pu.check_png(data)
    assert 32_800 < len(data) < 33_200, len(data)
    return data


class SameBytesUnderSeveralNames(Fetch):
    """What a run carries is bounded per upload where the plan is made — not per file where
    it is fetched (the Project's second read, 2026-12-17: three lists that stopped every
    hourly run for good). Each goes through now, over as many runs as it takes."""

    def runs(self, entries, files, env=None) -> list[int]:
        """Hour after hour — fetch, check, apply, commit — until a run finds nothing to
        do. How many uploads each run wrote. No run may stop."""
        self.serve(entries, files)
        wrote = []
        for _ in range(12):
            got = pu.fetch(self.root, self.work, {"EXPORT_BASE": self.base, **(env or {})})
            plan = pu.make_plan(self.root, self.head(), got["wanted"], got["files"], env)
            text = json.dumps(plan, separators=(",", ":"))
            pu.chunks(text, pu.PLAN_CHUNKS, "the plan")                               # it can be handed on
            done = pu.apply_plan(self.root, json.loads(text), self.head(), NOW, got["wanted"], env)
            if not done["anything"]:
                break
            self.commit("pack uploads")
            wrote.append(len(plan["add"]))
        made = {pu.key_of(m): m["source"]["texture"] for m in self.pipeline()["made"]}
        self.assertEqual(made, {(e["folder"], "items", e["name"]): e["files"][0]["sha256"] for e in entries})
        self.assertEqual(self.pipeline()["refused"], [])
        return wrote

    def test_a_the_twenty_first_has_the_bytes_of_the_third(self):
        files = [png(fill=i) for i in range(25)]
        files[20] = files[2]
        self.assertEqual(self.runs([entry(name=f"n{i:02d}", data=d) for i, d in enumerate(files)], files), [20, 5])

    def test_b_one_picture_of_33_kb_under_seven_names(self):
        big = heavy(1)
        self.assertEqual(self.runs([entry(name=f"n{i}", data=big) for i in range(7)], [big]), [6, 1])
        self.assertEqual(self.runs([], [], {"ALLOW_MORE": "true"}), [0])            # (and gone again, for the next test's start)

    def test_b_with_more_the_bytes_bound_a_run_all_the_same(self):
        big = heavy(2)
        self.assertEqual(self.runs([entry(name=f"n{i}", data=big) for i in range(7)], [big], {"ALLOW_MORE": "true"}), [6, 1])

    def test_c_the_same_picture_under_twenty_names(self):
        big = heavy(3)
        self.assertEqual(self.runs([entry(name=f"n{i:02d}", data=big) for i in range(20)], [big]), [6, 6, 6, 2])

    def test_six_names_for_one_picture_beside_another_folder_s_three_small_ones(self):
        big, small = heavy(4), [png(fill=i) for i in range(3)]
        entries = [entry("pond", f"big{i}", big) for i in range(6)] + [entry("frog", f"s{i}", d) for i, d in enumerate(small)]
        self.assertEqual(self.runs(entries, [big, *small]), [9])                     # all nine in the one run

    def test_a_small_upload_behind_a_large_one_still_gets_in(self):
        big, small = heavy(5), png(fill=1)
        entries = [entry("a_first", f"big{i}", big) for i in range(7)] + [entry("z_last", "small", small)]
        self.serve(entries, [big, small])
        got, left = self.fetch(), []
        plan = pu.make_plan(self.root, self.head(), got["wanted"], got["files"], None, left)
        self.assertEqual([pu.label(pu.key_of(a)) for a in plan["add"]],
                         [f"a_first:big{i}" for i in range(6)] + ["z_last:small"])
        self.assertEqual(left, ["a_first:big6"])
        self.assertEqual(self.runs(entries, [big, small]), [7, 1])


class ThreeJobs(Fetch):
    """The whole of one run as the workflow does it: three processes, and between them
    nothing but the job outputs as environment variables."""

    def job(self, name: str, env: dict) -> tuple[int, dict, str]:
        out = Path(self.tmp.name) / f"{name}.out"
        out.write_text("")
        done = subprocess.run([sys.executable, str(Path(pu.__file__)), name], cwd=self.root, capture_output=True, text=True,
                              env={"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(out), "RUNNER_TEMP": self.tmp.name, **env})
        outputs = dict(line.split("=", 1) for line in out.read_text().splitlines())
        return done.returncode, outputs, done.stdout + done.stderr

    def test_from_the_website_to_the_commit(self):
        good, bad = png(32, fill=1), png(48)
        self.serve([entry(name="good", data=good), entry(name="bad", data=bad)], [good, bad])
        code, fetched, said = self.job("fetch", {"EXPORT_BASE": self.base})
        self.assertEqual((code, fetched["note"]), (0, "2 wanted, 2 fetched"), said)
        self.assertEqual(set(fetched), {"wanted", "note", "files1", "files2", "files3"})
        code, checked, said = self.job("check", {"WANTED": fetched["wanted"], **{f"FILES{i}": fetched[f"files{i}"] for i in (1, 2, 3)}})
        self.assertEqual((code, checked["todo"]), (0, "yes"), said)
        self.assertEqual(checked["note"], "1 to add or replace, 0 to remove, 1 refused, 0 refusals forgotten")
        self.assertIn("refused: luca:bad — size", said)
        plan = {f"PLAN{i}": checked[f"plan{i}"] for i in (1, 2, 3, 4)}
        code, out, said = self.job("apply", plan)                                   # without the fetch job's list: nothing
        self.assertEqual((code, "the wanted set" in out["stop"]), (1, True), said)
        code, out, said = self.job("apply", {**plan, "WANTED": '{"format":1,"uploads":[]}'})
        self.assertEqual((code, "does not name" in out["stop"]), (1, True), said)
        self.assertEqual(self.git("status", "--porcelain"), "")
        code, applied, said = self.job("apply", {**plan, "WANTED": fetched["wanted"]})
        self.assertEqual((code, applied["pack"], applied["anything"]), (0, "yes", "yes"), said)
        self.assertEqual(applied["title"], "Pack uploads: +luca:good, refused luca:bad (size)")
        self.assertTrue(applied["title"].isascii())
        changed = sorted(line[3:] for line in self.git("status", "--porcelain", "--untracked-files=all").splitlines())
        self.assertEqual(changed, ["assets/luca/items/good.json", "assets/luca/models/item/u/good.json",
                                   "assets/luca/textures/item/u/good.png", "pipeline/uploads.json"])
        self.commit(applied["title"])
        # the next hour: the same list, nothing to do
        code, fetched, said = self.job("fetch", {"EXPORT_BASE": self.base})
        self.assertEqual(fetched["note"], "2 wanted, 0 fetched")
        code, checked, said = self.job("check", {"WANTED": fetched["wanted"], **{f"FILES{i}": fetched[f"files{i}"] for i in (1, 2, 3)}})
        self.assertEqual((code, checked["todo"]), (0, "no"), said)

    def test_a_job_that_stops_says_why_and_fails(self):
        self.serve([], [], **{"/export/pack/v1/wanted": (403, b"no")})
        code, out, said = self.job("fetch", {"EXPORT_BASE": self.base})
        self.assertEqual(code, 1)
        self.assertIn("HTTP 403", out["stop"])
        for files in ("not json", "[" * 50_000):
            code, out, said = self.job("check", {"WANTED": '{"format":1,"uploads":[]}', "FILES1": files[:pu.CHUNK]})
            self.assertEqual(code, 1)
            self.assertIn("cannot be read", out["stop"])
            self.assertNotIn("Traceback", said)
        for plan in ("", "not json", json.dumps({"format": 1, "base": "0" * 40, "add": [], "remove": [], "refuse": [], "forget": []})):
            code, out, said = self.job("apply", {"PLAN1": plan, "WANTED": '{"format":1,"uploads":[]}'})
            self.assertEqual(code, 1, plan)
            self.assertIn("stop", out)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(subprocess.run([sys.executable, str(Path(pu.__file__)), "release"], capture_output=True).returncode, 2)

    def test_json_nested_too_deep_is_a_stop_not_a_traceback(self):
        """50,000 "[": Python's parser gives up with RecursionError, which is no ValueError
        (seen by the Project on Python 3.13: a traceback, exit 1, no stop line). Whatever
        this Python does with such a text, the four places that read JSON take both."""
        real = json.loads

        def too_deep(text, *args, **kwargs):
            if text.startswith("[[["):
                raise RecursionError("maximum recursion depth exceeded")
            return real(text, *args, **kwargs)
        empty = '{"format":1,"uploads":[]}'
        with mock.patch.object(pu.json, "loads", side_effect=too_deep):
            with self.assertRaises(pu.Stop) as c:
                pu.parse_wanted("[[[")
            self.assertIn("not JSON", str(c.exception))
            (self.root / "pipeline").mkdir()
            (self.root / pu.PIPELINE).write_text("[[[")
            with self.assertRaises(pu.Stop) as c:
                pu.load_pipeline(self.root)
            self.assertIn("cannot be read", str(c.exception))
            (self.root / pu.PIPELINE).unlink()
            out = Path(self.tmp.name) / "main.out"
            for job, env, word in (("check", {"WANTED": empty, "FILES1": "[[["}, "cannot be read"),
                                   ("apply", {"WANTED": empty, "PLAN1": "[[["}, "not JSON")):
                out.write_text("")
                with mock.patch.dict(os.environ, {**env, "GITHUB_OUTPUT": str(out)}, clear=True), \
                        mock.patch.object(pu.Path, "cwd", return_value=self.root), mock.patch.object(pu.sys, "stderr"):
                    self.assertEqual(pu.main(["pack_uploads.py", job]), 1, job)
                self.assertIn(word, out.read_text(), job)

    def test_what_is_handed_on_in_pieces(self):
        text = "x" * 250_001
        pieces = pu.chunks(text, 3, "it")
        self.assertEqual((len(pieces), [len(p) for p in pieces], "".join(pieces)), (3, [100_000, 100_000, 50_001], text))
        self.assertEqual(pu.joined({"PLAN1": "a", "PLAN2": "b", "PLAN4": "d", "PLAN5": "e"}, "PLAN", 4), "abd")
        with self.assertRaises(pu.Stop):
            pu.chunks("x" * 300_001, 3, "it")
        for bad in ("two\nlines", "carriage\rreturn", "nön-ascii"):
            with self.assertRaises(pu.Stop):
                pu.write_outputs({"x": bad})
        # the most one run carries fits the pieces it has
        most = json.dumps({"0" * 64: "A" * (pu.MAX_RUN_BYTES * 4 // 3 + 4)})
        self.assertLessEqual(len(most) + 20 * 80, pu.CHUNK * pu.FILES_CHUNKS)
        self.assertLessEqual(len(most) + 20 * 200 + pu.MAX_UPLOADS * 160, pu.CHUNK * pu.PLAN_CHUNKS)
        self.assertLess(pu.CHUNK, 128 * 1024 - 64)                                   # one environment variable


if __name__ == "__main__":
    unittest.main()

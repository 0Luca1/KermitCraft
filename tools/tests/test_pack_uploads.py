"""Tests of tools/pack_uploads.py — every refusal it makes, and what a run writes.
(What a 3D model may be is tools/pack_model.py's, with tests of its own beside these.)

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
import pack_model as pm                                                     # noqa: E402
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


def model(folder="luca", name="mace", textures=1, boxes=1, **more) -> bytes:
    """A 3D model as the website stores one: in its normal form, naming its own textures."""
    own = pm.own_textures(folder, name, textures)
    box = {"from": [0, 0, 0], "to": [16, 16, 16], "faces": {"up": {"texture": "#0"}}}
    return pm.text(pm.shape({"textures": {str(i): t for i, t in enumerate(own)}, "elements": [box] * boxes, **more}, own))


def mentry(folder="luca", name="mace", data=None, textures=None, **change) -> dict:
    """A 3D model in the website's list: its model, then its textures."""
    textures = [png(32, fill=7)] if textures is None else textures
    data = model(folder, name, len(textures)) if data is None else data
    roles = ["model", "texture"] + [f"texture-{i}" for i in range(2, len(textures) + 1)]
    e = {"folder": folder, "set": "items", "name": name, "kind": "model",
         "files": [{"role": r, "sha256": sha(d), "size": len(d)} for r, d in zip(roles, [data, *textures])]}
    e.update(change)
    return e


def wide(blocks=(2, 3), per=16, colour=2, fill=0) -> bytes:
    """A painting's picture as the website stores one: blocks wide and high, `per` pixels a block."""
    w, h = blocks[0] * per, blocks[1] * per
    row = (w * pu.CHANNELS[colour] * 8 + 7) // 8
    stream = zlib.compress(b"".join(b"\x00" + bytes([fill]) * row for _ in range(h)))
    return pu.PNG_SIGNATURE + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, colour, 0, 0, 0)) + chunk(b"IDAT", stream) + chunk(b"IEND")


def pentry(folder="luca", name="cat", data=None, blocks=(2, 3), **change) -> dict:
    """A painting in the website's list: its picture, and how many blocks wide and high it hangs."""
    data = wide(blocks) if data is None else data
    e = {"folder": folder, "set": "paintings", "name": name, "kind": "painting", "width": blocks[0], "height": blocks[1],
         "files": [{"role": "texture", "sha256": sha(data), "size": len(data)}]}
    e.update(change)
    return e


def sheet(size=(64, 32), fill=0) -> bytes:
    """A worn sheet as the website stores one."""
    w, h = size
    stream = zlib.compress(b"".join(b"\x00" + bytes([fill]) * w * 4 for _ in range(h)))
    return pu.PNG_SIGNATURE + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)) + chunk(b"IDAT", stream) + chunk(b"IEND")


def aentry(folder="pond", name="ruby", pieces=pu.PIECES, body=None, legs=None, icons=None, **change) -> tuple[dict, list[bytes]]:
    """An armour set in the website's list, and its files."""
    files = [("body", body or sheet(fill=1))] if set(pieces) - {"leggings"} else []
    files += [("legs", legs or sheet(fill=2))] if "leggings" in pieces else []
    files += [(f"icon-{p}", icons[p]) for p in pieces if p in (icons or {})]
    return ({"folder": folder, "set": "equipment", "name": name, "kind": "armour", "pieces": list(pieces),
             "files": [{"role": r, "sha256": sha(d), "size": len(d)} for r, d in files], **change}, [d for _, d in files])


def eentry(folder="pond", name="wing", wings=None, icon=None, **change) -> tuple[dict, list[bytes]]:
    files = [("wings", wings or sheet(fill=3))] + ([("icon", icon)] if icon else [])
    return ({"folder": folder, "set": "equipment", "name": name, "kind": "elytra",
             "files": [{"role": r, "sha256": sha(d), "size": len(d)} for r, d in files], **change}, [d for _, d in files])


def listing(*entries, **change) -> str:
    """The list as the website sends it: format 4 only while something worn is in it, 3 only while a painting is in it, 2 only
    while a 3D model is."""
    kinds = [e.get("kind") for e in entries if isinstance(e, dict)]
    return json.dumps({"format": 4 if "armour" in kinds or "elytra" in kinds else 3 if "painting" in kinds else 2 if "model" in kinds else 1, "uploads": list(entries), **change})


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
        for bad in ("", "not json", "[]", '{"format":1}', listing(e, more=1), listing(e, format=5), listing(e, format=0),
                    listing(e, format=True), listing(e, format="2"),
                    json.dumps({"format": 1, "uploads": {}}), listing(*[entry(name=f"n{i}") for i in range(301)]),
                    listing({**e, "uploader": "someone"}), listing({k: v for k, v in e.items() if k != "kind"}),
                    listing(entry(set="equipment")), listing(entry(kind="model")), listing(entry(kind="sheet")),
                    listing(entry(kind=["flat"])),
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
        self.assertEqual(len(pu.parse_wanted(listing(e, format=2))), 1)            # format 2 says "there may be a model", no more

    def test_a_list_with_3d_models(self):
        a, b = png(fill=1), png(32, fill=2)
        two = mentry("frog", "crown", textures=[a, b])
        got = pu.parse_wanted(listing(entry("pond", "lily"), two, mentry()))
        self.assertEqual([(pu.label(pu.key_of(w)), w["kind"], [f["role"] for f in w["files"]]) for w in got],
                         [("frog:crown", "model", ["model", "texture", "texture-2"]), ("luca:mace", "model", ["model", "texture"]),
                          ("pond:lily", "flat", ["texture"])])
        self.assertEqual(pu.parse_wanted(pu.wanted_text(got)), got)
        self.assertIn('"format":2', pu.wanted_text(got))
        self.assertIn('"format":1', pu.wanted_text([w for w in got if w["kind"] == "flat"]))
        self.assertEqual(pu.source_of(got[0]), {"model": two["files"][0]["sha256"], "texture": sha(a), "texture-2": sha(b)})
        m, t, t2 = two["files"]
        # what a release of the website from before 3D models sends for one: its kind, one texture, format 1
        self.assertIn("format 1", self.stop(listing(two, format=1)))
        self.assertIn("not the files", self.stop(json.dumps({"format": 1, "uploads": [{**two, "files": [t]}]}).replace('"format": 1', '"format": 2')))
        for files in ([t], [m], [t, m], [m, t2], [m, t, t], [m, t, {**t2, "role": "texture-3"}], [m, m, t], [m, t, {**t2, "role": "normal"}],
                      [m, t, {**t2, "role": 2}], [m, t, t2, {**t2, "role": "texture-3"}, {**t2, "role": "texture-4"}, {**t2, "role": "texture-5"}],
                      [m, {**t, "role": "texture-1"}], [], [m, t, {**t2, "role": "texture-2\n"}]):
            self.stop(listing({**two, "files": files}))
        self.stop(listing({**entry(), "files": [m]}))                              # a flat texture is one texture
        self.stop(listing({**entry(), "files": [m, t]}))
        # each file by its role's limit, and the upload as a whole
        pu.parse_wanted(listing({**two, "files": [{**m, "size": pu.MAX_MODEL}, {**t, "size": pu.MAX_FILE}]}))
        self.stop(listing({**two, "files": [{**m, "size": pu.MAX_MODEL + 1}, t]}))
        self.stop(listing({**two, "files": [m, {**t, "size": pu.MAX_FILE + 1}]}))
        self.assertIn("larger together", self.stop(listing({**two, "files": [{**m, "size": pu.MAX_MODEL}, {**t, "size": pu.MAX_FILE},
                                                                             {**t2, "size": 1}]})))
        self.assertEqual((pu.MAX_MODEL, pu.MAX_UPLOAD, pu.MAX_TEXTURES), (128 * 1024, 192 * 1024, 4))
        # the longest list there can be is one this pipeline reads and hands on
        longest = [{"folder": "f" * 16, "set": "items", "name": f"{i:03d}".ljust(24, "n"), "kind": "model",
                    "files": [{"role": r, "sha256": f"{i:064x}", "size": pu.MAX_MODEL if r == "model" else 16384}
                              for r in pu.roles_of("model", 4)]} for i in range(pu.MAX_UPLOADS)]
        longest = [{**e, "name": "n" + e["name"][:23]} for e in longest]
        text = pu.wanted_text(pu.parse_wanted(json.dumps({"format": 2, "uploads": longest}, separators=(",", ":"))))
        self.assertLess(len(text), pu.MAX_LIST_CHARS)
        self.assertEqual("".join(pu.chunks(text, pu.WANTED_CHUNKS, "the wanted set")), text)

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
            pu.apply_plan(self.root, {"format": pu.PLAN_FORMAT, "base": self.head(), "add": [], "remove": gone, "refuse": [], "forget": []},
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
            plan = {"format": pu.PLAN_FORMAT, "base": self.head(), "add": [], "remove": [{"folder": "luca", "set": "items", "name": "gem"}],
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
        """An addition of a flat texture; sha256, b64 and role, if given, bend its one file."""
        data = self.data if data is None else data
        f = {"role": "texture", "sha256": sha(data), "b64": base64.b64encode(data).decode()}
        for k in ("role", "sha256", "b64"):
            if k in change:
                f[k] = change.pop(k)
        return {"folder": folder, "set": "items", "name": name, "kind": "flat", "files": [f], **change}

    def madd(self, folder="luca", name="mace", data=None, textures=None, **change) -> dict:
        """An addition of a 3D model: its model, then its textures."""
        textures = [png(32, fill=7)] if textures is None else textures
        data = model(folder, name, len(textures)) if data is None else data
        return {"folder": folder, "set": "items", "name": name, "kind": "model",
                "files": [{"role": r, "sha256": sha(d), "b64": base64.b64encode(d).decode()}
                          for r, d in zip(pu.roles_of("model", len(textures)), [data, *textures])], **change}

    def plan(self, **parts) -> dict:
        return {"format": pu.PLAN_FORMAT, "base": self.head(), "add": [], "remove": [], "refuse": [], "forget": [], **parts}

    def listed(self, plan=None, *more) -> list[dict]:
        """A list that agrees with the plan wherever the plan is of its form — so that what
        stops a test's plan is the one thing wrong with it, not a list that says otherwise."""
        want = {("luca", "items", "gem"): [sha(self.data)]}
        for part in ("add", "refuse"):
            for e in (plan or {}).get(part, []) if isinstance(plan, dict) and isinstance(plan.get(part), list) else []:
                try:
                    pu.judge_names(e["folder"], e["set"], e["name"], e.get("kind", "flat"))
                    found = [f["sha256"] for f in e["files"]] if part == "add" else list(e["files"])
                    if found and all(isinstance(d, str) and pu.SHA256_RE.fullmatch(d) for d in found):
                        want[pu.key_of(e)] = found
                except (pu.Stop, KeyError, TypeError, IndexError):
                    pass
        for e in (plan or {}).get("remove", []) if isinstance(plan, dict) and isinstance(plan.get("remove"), list) else []:
            if isinstance(e, dict):
                want.pop((e.get("folder"), e.get("set"), e.get("name")), None)
        want.update({k: [d] if isinstance(d, str) else d for k, d in more})
        out = []
        for k, found in sorted(want.items()):                    # one file: a flat texture; more: a model and its textures
            kind = "flat" if len(found) == 1 else "model"
            roles = pu.roles_of(kind, min(max(len(found) - (kind == "model"), 1), pu.MAX_TEXTURES))
            out.append({"folder": k[0], "set": k[1], "name": k[2], "kind": kind,
                        "files": [{"role": r, "sha256": d, "size": 1} for r, d in zip(roles, found)]})
        return out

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
                    {**good, "format": 1}, {**good, "format": 3}, {**good, "format": 5}, {**good, "format": True}, {**good, "format": 4.0},
                    {**good, "base": "0" * 40}, {**good, "base": self.head() + "\n"},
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
                             self.listed(None, (("jumpi", "items", "notlisted"), new["files"][0]["sha256"])))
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
        self.stopped(self.plan(refuse=[{**gem, "name": "r", "files": [sha(bytes([i])) for i in range(6)], "code": "data"}]))
        self.stopped(self.plan(refuse=[{**gem, "name": "r", "files": [], "code": "data"}]))
        self.stopped(self.plan(refuse=[{**gem, "name": "r", "files": ["x"], "code": "data"}]))
        self.stopped(self.plan(refuse=[{**gem, "name": "r", "files": [sha(b"x"), 7], "code": "data"}]))
        self.stopped(self.plan(forget=[{**gem, "files": [sha(b"x")]}]))
        self.stopped(self.plan(add=[self.add(name=f"n{i}", data=png(fill=i)) for i in range(21)]))
        self.assertIn("more than one run may do", self.stopped(self.plan(add=[self.add(name=f"n{i}", data=png(fill=i)) for i in range(21)])))
        self.stopped(self.plan(remove=[{**gem, "name": f"n{i}"} for i in range(6)]))

    def test_the_list_itself_is_read_like_anything_else(self):
        good = self.pipeline()
        made = good["made"][0]
        for bad in ("not json", "[]", {**good, "format": 5}, {**good, "format": True}, {**good, "extra": 1}, {**good, "made": [made, made]},
                    {**good, "made": [{**made, "kind": "model"}]}, {**good, "format": 2, "made": [{**made, "kind": "model"}]},
                    {**good, "made": [{**made, "source": {"texture": "0" * 64, "texture-2": "0" * 64}}]},
                    {**good, "made": [{**made, "source": {"model": "0" * 64}}]}, {**good, "made": [{**made, "source": ["0" * 64]}]},
                    {**good, "refused": [{"folder": "luca", "set": "items", "name": "r", "files": ["0" * 64, "1" * 64], "code": "data", "at": NOW}]},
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
        (self.root / pu.PIPELINE).write_text(json.dumps({**good, "format": 2}))     # "there may be a model", no more
        pu.load_pipeline(self.root)


class Paintings(Repo):
    """The third kind of upload: a painting's picture, under its size in blocks."""

    def stop(self, text: str) -> str:
        with self.assertRaises(pu.Stop) as c:
            pu.parse_wanted(text)
        return str(c.exception)

    def test_a_painting_in_the_list(self):
        p = pentry()
        got = pu.parse_wanted(listing(entry(), p, mentry()))
        self.assertEqual([(w["set"], w["kind"]) for w in got], [("items", "flat"), ("items", "model"), ("paintings", "painting")])
        self.assertEqual((got[2]["width"], got[2]["height"]), (2, 3))
        self.assertEqual(json.loads(pu.wanted_text(got))["format"], 3)
        self.assertEqual(pu.parse_wanted(pu.wanted_text(got)), got)
        self.assertEqual(json.loads(pu.wanted_text(got[:2]))["format"], 2)              # without it: what it was before
        self.assertEqual(pu.label(pu.key_of(got[2])), "luca:cat (painting)")
        # an item and a painting can share a name: the two sets have their names apart
        both = pu.parse_wanted(listing(entry(name="cat"), p))
        self.assertEqual(len({pu.key_of(w) for w in both}), 2)
        self.assertEqual(pu.paths_of("luca", "cat", "painting", 1, (2, 3)), {"texture": "assets/luca/textures/painting/u/2x3/cat.png"})

    def test_a_list_that_is_not_of_its_form_stops_the_run(self):
        p = pentry()
        f = p["files"][0]
        self.assertIn("a painting in a list of format 2", self.stop(listing(p, format=2)))
        self.assertIn("a painting in a list of format 1", self.stop(listing(p, format=1)))
        # what a release of the website from before paintings sends: the kind, without the two numbers
        old = {k: v for k, v in p.items() if k not in ("width", "height")}
        self.assertIn("a painting in a list of format 1", self.stop(listing(old, format=1)))
        self.stop(listing(old))
        for bad in ({**p, "width": 0}, {**p, "width": 5}, {**p, "height": 17}, {**p, "width": "2"}, {**p, "width": True},
                    {**p, "width": 2.0}, {**p, "height": None}, {k: v for k, v in p.items() if k != "height"},
                    {**p, "set": "items"}, {**p, "depth": 1}, {**p, "files": [f, f]}, {**p, "files": [{**f, "role": "model"}]},
                    {**p, "files": [{**f, "size": pu.MAX_PAINTING + 1}]}, {**p, "folder": "minecraft"}, {**p, "name": "nul"},
                    {**entry(), "set": "paintings"}, {**entry(), "width": 1, "height": 1}, {**mentry(), "set": "paintings"}):
            self.stop(listing(bad, format=3))
        pu.parse_wanted(listing({**p, "files": [{**f, "size": pu.MAX_PAINTING}]}))
        self.stop(listing(p, p))
        self.assertLessEqual(pu.MAX_PAINTING, pu.MAX_RUN_BYTES)                         # one always fits a run
        self.assertLessEqual(pu.MAX_PAINTING, pu.MAX_UPLOAD)                            # and is no larger than any other upload

    def test_the_worst_list_is_still_the_models(self):
        most = [pentry(folder="a" * 16, name=f"{i:03d}".replace("0", "z").rjust(24, "y"), blocks=(4, 4)) for i in range(pu.MAX_UPLOADS)]
        for e in most:
            e["files"][0]["size"] = pu.MAX_PAINTING
        text = pu.wanted_text(pu.parse_wanted(listing(*most)))
        self.assertLess(len(text), 100_000)                                             # 300 paintings: half of what 300 models are
        self.assertLess(len(text), pu.MAX_LIST_CHARS)

    def test_a_picture_fits_its_blocks_or_is_refused(self):
        for blocks in ((1, 1), (2, 3), (4, 4), (4, 1), (1, 4)):
            for per in (16, 32, 64):
                facts = pu.check_png(wide(blocks, per), blocks)
                self.assertEqual((facts["side"], facts["high"]), (blocks[0] * per, blocks[1] * per))
        for data, blocks in ((wide((2, 3)), (3, 2)), (wide((2, 2)), (2, 1)), (wide((1, 1), 48), (1, 1)), (wide((1, 1), 8), (1, 1)),
                             (wide((4, 4), 128), (4, 4)), (png(16), (2, 1)), (wide((3, 3), 16), (1, 1))):
            with self.assertRaises(pu.Refused) as c:
                pu.check_png(data, blocks)
            self.assertEqual(c.exception.code, "size")
        pu.check_png(wide((2, 2)), (1, 1))                                              # 32 by 32: one block at 32 pixels a block
        with self.assertRaises(pu.Refused) as c:
            pu.check_png(wide((2, 3)))                                                  # as an item's texture: not a square
        self.assertEqual(c.exception.code, "size")
        with self.assertRaises(pu.Refused) as c:
            pu.check_png(wide((1, 1)) + bytes(pu.MAX_PAINTING), (1, 1))
        self.assertEqual(c.exception.code, "too-large")
        self.assertGreater(len(wide((4, 4), 64, colour=6)), 0)
        # a small file that claims 256 by 256 unpacks to no more than the header says
        bomb = zlib.compress(bytes(60_000_000), 9)
        head = chunk(b"IHDR", struct.pack(">IIBBBBB", 256, 256, 8, 6, 0, 0, 0))
        with self.assertRaises(pu.Refused) as c:
            pu.check_png(pu.PNG_SIGNATURE + head + chunk(b"IDAT", bomb) + chunk(b"IEND"), (4, 4))
        self.assertEqual(c.exception.code, "data")

    def test_a_painting_comes_changes_size_and_goes(self):
        first = wide((2, 3))
        plan, done = self.run_once([pentry(data=first)], [first])
        self.assertEqual(done["lines"], ["+ luca:cat (painting)"])
        self.assertEqual({k for k in self.tree() if k not in self.by_hand},
                         {"assets/luca/textures/painting/u/2x3/cat.png", pu.PIPELINE})                # its picture, and nothing else
        self.assertEqual(self.tree()["assets/luca/textures/painting/u/2x3/cat.png"], first)
        made = self.pipeline()
        self.assertEqual(made["format"], 3)
        self.assertEqual({k: made["made"][0][k] for k in ("set", "kind", "width", "height")},
                         {"set": "paintings", "kind": "painting", "width": 2, "height": 3})
        self.assertEqual(self.run_once([pentry(data=first)], [first])[1]["lines"], [])                 # the same again: nothing
        # another size: its picture lies elsewhere, and the one of before goes
        second = wide((1, 1), 64)
        plan, done = self.run_once([pentry(data=second, blocks=(1, 1))], [second])
        self.assertEqual(done["lines"], ["~ luca:cat (painting)"])
        self.assertEqual({k for k in self.tree() if k not in self.by_hand}, {"assets/luca/textures/painting/u/1x1/cat.png", pu.PIPELINE})
        # an item of the same name beside it
        gem = png(32)
        self.run_once([pentry(data=second, blocks=(1, 1)), entry(name="cat", data=gem)], [gem])
        self.assertIn("assets/luca/items/cat.json", self.tree())
        self.assertIn("assets/luca/textures/painting/u/1x1/cat.png", self.tree())
        # deleted on the site: the picture goes, the item stays; the list is what it was before paintings
        plan, done = self.run_once([entry(name="cat", data=gem)], [])
        self.assertEqual(done["lines"], ["- luca:cat (painting)"])
        self.assertNotIn("assets/luca/textures/painting/u/1x1/cat.png", self.tree())
        self.assertIn("assets/luca/items/cat.json", self.tree())
        self.assertEqual(self.pipeline()["format"], 1)

    def test_a_picture_that_is_none_is_refused_and_the_refusal_is_a_painting_s(self):
        bad = wide((2, 2))                                                                    # not 2 by 3 blocks
        plan, done = self.run_once([pentry(data=bad)], [bad])
        self.assertEqual(done["lines"], ["x luca:cat (painting) (size)"])
        listed = self.pipeline()
        self.assertEqual((listed["format"], listed["refused"][0]["set"], listed["refused"][0]["code"]), (3, "paintings", "size"))
        self.assertEqual({k for k in self.tree() if k not in self.by_hand}, {pu.PIPELINE})
        self.assertEqual(self.run_once([pentry(data=bad)], [bad])[1]["lines"], [])                    # judged once

    def test_a_name_the_pack_has_keeps_it(self):
        for taken in ("assets/painting/textures/painting/logo.png",                                  # the pack's own, by hand
                      "assets/painting/textures/painting/u/4x4/logo.png",                             # by hand, under another size
                      "assets/painting/textures/painting/u/16x16/logo.png"):
            (self.root / taken).parent.mkdir(parents=True, exist_ok=True)
            (self.root / taken).write_bytes(wide((1, 1)))
            self.commit("by hand")
            data = wide((2, 2))
            plan, done = self.run_once([pentry("painting", "logo", data, (2, 2))], [data])
            self.assertEqual(done["lines"], ["x painting:logo (painting) (name-taken)"], taken)
            self.assertNotIn("assets/painting/textures/painting/u/2x2/logo.png", self.tree())
            self.git("rm", "--quiet", taken)
            (self.root / pu.PIPELINE).unlink()
            self.commit("gone again")
        data = wide((2, 2))
        self.assertEqual(self.run_once([pentry("painting", "logo", data, (2, 2))], [data])[1]["lines"], ["+ painting:logo (painting)"])

    def test_the_plan_on_nobodys_word(self):
        data = wide((2, 3))
        wanted = pu.parse_wanted(listing(pentry(data=data)))
        plan = pu.make_plan(self.root, self.head(), wanted, {sha(data): data})
        self.assertEqual((plan["format"], plan["add"][0]["width"], plan["add"][0]["height"]), (4, 2, 3))

        def stopped(change) -> str:
            bent = json.loads(json.dumps(plan))
            change(bent)
            with self.assertRaises(pu.Stop) as c:
                pu.apply_plan(self.root, bent, self.head(), NOW, wanted)
            self.assertEqual({k for k in self.tree() if k not in self.by_hand}, set())          # and nothing was written
            return str(c.exception)
        stopped(lambda b: b["add"][0].update(width=3))                          # other numbers than the list names
        stopped(lambda b: b["add"][0].update(height=1))
        stopped(lambda b: b["add"][0].pop("width"))
        stopped(lambda b: b["add"][0].update(width=5))
        stopped(lambda b: b["add"][0].update(set="items"))
        stopped(lambda b: b["add"][0].update(kind="flat"))
        stopped(lambda b: b.update(format=3))
        stopped(lambda b: b["add"][0]["files"][0].update(b64=base64.b64encode(b"#!/bin/sh").decode()))
        other = {"folder": "luca", "set": "paintings", "name": "dog"}
        stopped(lambda b: b["remove"].append(other))                            # one this pipeline did not make
        (self.root / "assets/luca/textures/painting").mkdir(parents=True)
        (self.root / "assets/luca/textures/painting/cat.png").write_bytes(data)
        self.assertIn("not this pipeline's", stopped(lambda b: None))            # the pack's own picture of that name
        (self.root / "assets/luca/textures/painting/cat.png").unlink()
        pu.apply_plan(self.root, json.loads(json.dumps(plan)), self.head(), NOW, wanted)
        self.assertTrue((self.root / "assets/luca/textures/painting/u/2x3/cat.png").exists())

    def test_this_repository_s_list_with_a_painting(self):
        data = wide((2, 3))
        self.run_once([pentry(data=data)], [data])
        good = self.pipeline()
        made = good["made"][0]
        for bad in ({**good, "format": 2}, {**good, "format": 1}, {**good, "made": [{**made, "width": 3}]},
                    {**good, "made": [{k: v for k, v in made.items() if k != "width"}]}, {**good, "made": [{**made, "width": 0}]},
                    {**good, "made": [{**made, "set": "items"}]}, {**good, "made": [{**made, "kind": "flat"}]},
                    {**good, "made": [{**made, "paths": {"assets/luca/textures/painting/cat.png": "0" * 64}}]},
                    {**good, "format": 2, "made": [], "refused": [{"folder": "luca", "set": "paintings", "name": "r", "files": ["0" * 64], "code": "size", "at": NOW}]}):
            (self.root / pu.PIPELINE).write_text(json.dumps(bad))
            with self.assertRaises(pu.Stop):
                pu.load_pipeline(self.root)
        (self.root / pu.PIPELINE).write_text(json.dumps(good))
        self.assertEqual(len(pu.load_pipeline(self.root)["made"]), 1)
        # a picture this pipeline made, changed by hand: the run stops
        (self.root / "assets/luca/textures/painting/u/2x3/cat.png").write_bytes(wide((2, 3), fill=5))
        with self.assertRaises(pu.Stop):
            pu.make_plan(self.root, self.head(), pu.parse_wanted(listing(pentry(data=data))), {})


class Worn(Repo):
    """The fourth and fifth kind: an armour set, of one to four pieces, and an elytra."""
    SHEETS = "assets/pond/textures/entity/equipment/"

    def stop(self, text: str) -> str:
        with self.assertRaises(pu.Stop) as c:
            pu.parse_wanted(text)
        return str(c.exception)

    def ours(self) -> set[str]:
        return {k for k in self.tree() if k not in self.by_hand} - {pu.PIPELINE}

    def test_in_the_list(self):
        (a, _), (e, _) = aentry(icons={"boots": png()}), eentry(icon=png())
        got = pu.parse_wanted(listing(entry(), a, e))
        self.assertEqual([w["kind"] for w in sorted(got, key=lambda w: w["kind"])], ["armour", "elytra", "flat"])
        self.assertEqual(json.loads(pu.wanted_text(got))["format"], 4)
        self.assertEqual(pu.parse_wanted(pu.wanted_text(got)), got)
        for fmt in (1, 2, 3):
            self.stop(listing(a, format=fmt))
            self.stop(listing(e, format=fmt))
        for bad in ({**a, "pieces": []}, {**a, "pieces": ["boots", "helmet"]}, {**a, "pieces": ["helmet", "helmet"]},
                    {**a, "pieces": "helmet"}, {**a, "pieces": None}, {**a, "pieces": [["helmet"]]}, {**a, "pieces": ["cape"]},
                    {**a, "pieces": ["helmet"]}, {**a, "pieces": ["leggings"]},                  # files no piece wants
                    {k: v for k, v in a.items() if k != "pieces"}, {**a, "files": a["files"][1:]}, {**a, "files": a["files"][::-1]},
                    {**a, "files": a["files"] + a["files"][-1:]}, {**a, "set": "items"}, {**a, "kind": "elytra"}, {**a, "name": "x" * 14},
                    {**a, "width": 1}, {**e, "pieces": ["helmet"]}, {**e, "files": e["files"][1:]}, {**e, "set": "paintings"},
                    {**entry(), "set": "equipment"}, {**entry(), "pieces": ["helmet"]}):
            self.stop(listing(bad, format=4))
        pu.parse_wanted(listing({**a, "name": "x" * 13}))

    def test_a_whole_set_with_its_icons(self):
        body, legs, icon = sheet((128, 64), 5), sheet(fill=6), png(32, fill=7)
        e, files = aentry(body=body, legs=legs, icons={"helmet": icon})
        done = self.run_once([e], files)[1]
        self.assertEqual(done["lines"], ["+ pond:ruby (worn)"])
        self.assertEqual(self.ours(), {
            self.SHEETS + "humanoid/u/ruby.png", self.SHEETS + "humanoid_leggings/u/ruby.png",
            *(f"assets/pond/equipment/ruby_{p}.json" for p in pu.PIECES),
            "assets/pond/items/ruby_helmet.json", "assets/pond/models/item/u/ruby_helmet.json", "assets/pond/textures/item/u/ruby_helmet.png"})
        tree = self.tree()
        self.assertEqual((tree[self.SHEETS + "humanoid/u/ruby.png"], tree[self.SHEETS + "humanoid_leggings/u/ruby.png"]), (body, legs))
        for piece in pu.PIECES:
            layer = "humanoid_leggings" if piece == "leggings" else "humanoid"
            self.assertEqual(json.loads(tree[f"assets/pond/equipment/ruby_{piece}.json"]), {"layers": {layer: [{"texture": "pond:u/ruby"}]}})
        self.assertEqual(json.loads(tree["assets/pond/items/ruby_helmet.json"]), json.loads(pu.item_json("pond", "ruby_helmet")))
        self.assertEqual(tree["assets/pond/textures/item/u/ruby_helmet.png"], icon)
        self.assertEqual((self.pipeline()["format"], self.pipeline()["made"][0]["pieces"]), (4, list(pu.PIECES)))
        self.assertEqual(self.run_once([e], files)[1]["lines"], [])
        self.assertEqual(self.run_once([], [])[1]["lines"], ["- pond:ruby (worn)"])
        self.assertEqual((self.ours(), self.pipeline()["format"]), (set(), 1))

    def test_other_pieces_of_the_same_sheet_are_another_upload(self):
        e, files = aentry(pieces=("chestplate",))
        self.run_once([e], files)
        self.assertEqual(self.ours(), {self.SHEETS + "humanoid/u/ruby.png", "assets/pond/equipment/ruby_chestplate.json"})
        e, files = aentry(pieces=("helmet", "boots"))
        self.assertEqual(self.run_once([e], files)[1]["lines"], ["~ pond:ruby (worn)"])
        self.assertEqual(self.ours(), {self.SHEETS + "humanoid/u/ruby.png", "assets/pond/equipment/ruby_helmet.json",
                                       "assets/pond/equipment/ruby_boots.json"})
        # and the same picture over other blocks another painting: 32 by 32 pixels are one block or two by two
        data = wide((2, 2))
        self.run_once([e, pentry(data=data, blocks=(2, 2))], [*files, data])
        self.assertEqual(self.run_once([e, pentry(data=data, blocks=(1, 1))], [*files, data])[1]["lines"], ["~ luca:cat (painting)"])

    def test_an_elytra_has_one_name(self):
        icon = png(fill=8)
        e, files = eentry(icon=icon)
        self.run_once([e], files)
        self.assertEqual(self.ours(), {self.SHEETS + "wings/u/wing.png", "assets/pond/equipment/wing.json", "assets/pond/items/wing.json",
                                       "assets/pond/models/item/u/wing.json", "assets/pond/textures/item/u/wing.png"})
        self.assertEqual(json.loads(self.tree()["assets/pond/equipment/wing.json"]), {"layers": {"wings": [{"texture": "pond:u/wing"}]}})
        e, files = eentry()
        self.run_once([e], files)                                                          # the icon taken off again
        self.assertEqual(self.ours(), {self.SHEETS + "wings/u/wing.png", "assets/pond/equipment/wing.json"})

    def test_a_sheet_of_each_size(self):
        for size in ((64, 32), (128, 64), (256, 128)):
            wings = sheet(size, 9)
            e, files = eentry(wings=wings)
            self.run_once([e], files)
            self.assertEqual(self.tree()[self.SHEETS + "wings/u/wing.png"], wings)

    def test_a_sheet_that_is_none_is_refused(self):
        for bad in (sheet((32, 32)), sheet((64, 64)), sheet((128, 256)), sheet((256, 256)), sheet((512, 256)), png(64)):
            e, files = aentry(body=bad)
            self.assertEqual(self.run_once([e], files)[1]["lines"], ["x pond:ruby (worn) (size)"])
            self.assertEqual((self.ours(), self.pipeline()["format"]), (set(), 4))
        e, files = aentry(icons={"boots": sheet()})                                        # a sheet for an icon
        self.assertEqual(self.run_once([e], files)[1]["lines"], ["x pond:ruby (worn) (size)"])
        self.assertEqual(self.run_once([e], files)[1]["lines"], [])                        # judged once
        with self.assertRaises(pu.Refused):
            pu.check_png(sheet())                                                          # nor is a sheet an item's texture

    def test_a_name_has_one_holder(self):
        icons = {"helmet": png(fill=4)}
        e, files = aentry(icons=icons)
        gem, other = png(fill=5), png(fill=6)
        flat = entry("pond", "ruby_helmet", gem)
        # both new in one run: one gets it, and nothing is written twice
        lines = self.run_once([flat, e], [gem, *files])[1]["lines"]
        self.assertEqual(sorted(line[0] for line in lines), ["+", "x"])
        self.assertIn("name-taken", " ".join(lines))
        self.run_once([], [])
        # held by a flat texture that stays
        self.run_once([flat], [gem])
        self.assertEqual(self.run_once([flat, e], [gem, *files])[1]["lines"], ["x pond:ruby (worn) (name-taken)"])
        # its holder deleted: free in the same run
        self.assertEqual(self.run_once([flat], [])[1]["lines"], [])
        self.assertEqual(sorted(self.run_once([e], files)[1]["lines"]), ["+ pond:ruby (worn)", "- pond:ruby_helmet"])
        self.assertEqual(self.tree()["assets/pond/textures/item/u/ruby_helmet.png"], icons["helmet"])
        # the holder is to give it up with a change of its own: the one that wants it waits a run, unrefused
        less, fewer = aentry()
        self.assertEqual(self.run_once([less, flat], [*fewer, gem])[1]["lines"], ["~ pond:ruby (worn)"])
        self.assertEqual(self.run_once([less, flat], [*fewer, gem])[1]["lines"], ["+ pond:ruby_helmet"])
        # a holder whose new version was refused gives nothing up
        bad = b"\x89PNG no more"
        worse = entry("pond", "ruby_helmet", bad)
        self.assertEqual(self.run_once([less, worse], [*fewer, bad])[1]["lines"], ["x pond:ruby_helmet (not-png)"])
        self.assertEqual(self.run_once([e, worse], [*files, bad])[1]["lines"], ["x pond:ruby (worn) (name-taken)"])
        self.assertEqual(self.tree()["assets/pond/textures/item/u/ruby_helmet.png"], gem)

    def test_the_pack_s_own_equipment_keeps_its_name(self):
        for taken in ("assets/pond/equipment/ruby_boots.json", "assets/pond/items/ruby_boots.json"):
            (self.root / taken).parent.mkdir(parents=True, exist_ok=True)
            (self.root / taken).write_text("{}")
            self.commit("by hand")
            e, files = aentry(icons={"boots": png()})
            self.assertEqual(self.run_once([e], files)[1]["lines"], ["x pond:ruby (worn) (name-taken)"], taken)
            self.assertEqual(self.tree()[taken], b"{}")
            self.git("rm", "--quiet", taken, pu.PIPELINE)
            self.commit("gone")

    def test_the_plan_on_nobodys_word(self):
        e, files = aentry(pieces=("helmet", "boots"), icons={"boots": png(fill=9)})
        wanted = pu.parse_wanted(listing(e))
        plan = pu.make_plan(self.root, self.head(), wanted, {sha(d): d for d in files})

        def stopped(change) -> str:
            bent = json.loads(json.dumps(plan))
            change(bent)
            with self.assertRaises(pu.Stop) as c:
                pu.apply_plan(self.root, bent, self.head(), NOW, wanted)
            self.assertEqual(self.git("status", "--porcelain", "--untracked-files=all"), "")
            return str(c.exception)
        stopped(lambda b: b["add"][0].update(pieces=["helmet", "chestplate", "boots"]))           # one the list does not name
        stopped(lambda b: b["add"][0].update(pieces=["boots"]))
        stopped(lambda b: b["add"][0].update(pieces=["../../x"]))
        stopped(lambda b: b["add"][0].pop("pieces"))
        stopped(lambda b: b["add"][0].update(kind="elytra"))
        stopped(lambda b: b["add"][0]["files"].pop())
        stopped(lambda b: b["add"][0]["files"].reverse())
        stopped(lambda b: b["add"][0]["files"][0].update(role="wings"))
        stopped(lambda b: b["add"].append(b["add"][0]))
        path = self.root / "assets/pond/equipment/ruby_boots.json"
        path.parent.mkdir(parents=True)
        path.write_text("{}")
        with self.assertRaises(pu.Stop):
            pu.apply_plan(self.root, json.loads(json.dumps(plan)), self.head(), NOW, wanted)
        self.assertEqual(path.read_text(), "{}")
        path.unlink()
        # two uploads of the plan that would write one path: the list names both, the job still does not
        gem = png(fill=5)
        flat = entry("pond", "ruby_boots", gem)
        both = pu.parse_wanted(listing(e, flat))
        alone = pu.make_plan(self.root, self.head(), pu.parse_wanted(listing(flat)), {sha(gem): gem})
        with self.assertRaises(pu.Stop) as c:
            pu.apply_plan(self.root, {**plan, "add": json.loads(json.dumps(plan["add"] + alone["add"]))}, self.head(), NOW, both)
        self.assertIn("twice", str(c.exception))
        self.assertEqual(self.git("status", "--porcelain", "--untracked-files=all"), "")

    def test_this_repository_s_list(self):
        e, files = aentry(pieces=("helmet", "boots"), icons={"boots": png(fill=9)})
        self.run_once([e], files)
        good = self.pipeline()
        made = good["made"][0]
        for bad in ({**good, "format": 3}, {**good, "made": [{**made, "pieces": ["helmet"]}]}, {**good, "made": [{**made, "pieces": []}]},
                    {**good, "made": [{k: v for k, v in made.items() if k != "pieces"}]}, {**good, "made": [{**made, "kind": "elytra"}]},
                    {**good, "made": [{**made, "source": {}}]}, {**good, "made": [{**made, "source": {**made["source"], "legs": "0" * 64}}]},
                    {**good, "format": 3, "made": [], "refused": [{"folder": "luca", "set": "equipment", "name": "r", "files": ["0" * 64], "code": "size", "at": NOW}]}):
            (self.root / pu.PIPELINE).write_text(json.dumps(bad))
            with self.assertRaises(pu.Stop):
                pu.load_pipeline(self.root)
        (self.root / pu.PIPELINE).write_text(json.dumps(good))
        self.assertEqual(len(pu.load_pipeline(self.root)["made"]), 1)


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
        self.website()

    def website(self):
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
        self.assertEqual(set(fetched), {"wanted1", "wanted2", "note", "files1", "files2", "files3"})
        wanted = {f"WANTED{i}": fetched[f"wanted{i}"] for i in (1, 2)}
        code, checked, said = self.job("check", {**wanted, **{f"FILES{i}": fetched[f"files{i}"] for i in (1, 2, 3)}})
        self.assertEqual((code, checked["todo"]), (0, "yes"), said)
        self.assertEqual(checked["note"], "1 to add or replace, 0 to remove, 1 refused, 0 refusals forgotten")
        self.assertIn("refused: luca:bad — size", said)
        plan = {f"PLAN{i}": checked[f"plan{i}"] for i in (1, 2, 3, 4)}
        code, out, said = self.job("apply", plan)                                   # without the fetch job's list: nothing
        self.assertEqual((code, "the wanted set" in out["stop"]), (1, True), said)
        code, out, said = self.job("apply", {**plan, "WANTED1": '{"format":1,"uploads":[]}'})
        self.assertEqual((code, "does not name" in out["stop"]), (1, True), said)
        self.assertEqual(self.git("status", "--porcelain"), "")
        code, applied, said = self.job("apply", {**plan, **wanted})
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
        code, checked, said = self.job("check", {"WANTED1": fetched["wanted1"], "WANTED2": fetched["wanted2"],
                                                 **{f"FILES{i}": fetched[f"files{i}"] for i in (1, 2, 3)}})
        self.assertEqual((code, checked["todo"]), (0, "no"), said)

    def test_a_job_that_stops_says_why_and_fails(self):
        self.serve([], [], **{"/export/pack/v1/wanted": (403, b"no")})
        code, out, said = self.job("fetch", {"EXPORT_BASE": self.base})
        self.assertEqual(code, 1)
        self.assertIn("HTTP 403", out["stop"])
        for files in ("not json", "[" * 50_000):
            code, out, said = self.job("check", {"WANTED1": '{"format":1,"uploads":[]}', "FILES1": files[:pu.CHUNK]})
            self.assertEqual(code, 1)
            self.assertIn("cannot be read", out["stop"])
            self.assertNotIn("Traceback", said)
        for plan in ("", "not json", json.dumps({"format": pu.PLAN_FORMAT, "base": "0" * 40, "add": [], "remove": [], "refuse": [], "forget": []})):
            code, out, said = self.job("apply", {"PLAN1": plan, "WANTED1": '{"format":1,"uploads":[]}'})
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
            for job, env, word in (("check", {"WANTED1": empty, "FILES1": "[[["}, "cannot be read"),
                                   ("apply", {"WANTED1": empty, "PLAN1": "[[["}, "not JSON")):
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
        self.assertLess(pu.CHUNK, 128 * 1024 - 64)                                   # one environment variable
        # … and what one job hands the next is under the megabyte a job's outputs have (counted as UTF-16)
        for pieces in (pu.WANTED_CHUNKS + pu.FILES_CHUNKS, pu.PLAN_CHUNKS):
            self.assertLess((pu.CHUNK * pieces + 2_000) * 2, 1024 * 1024)
        self.assertEqual((pu.WANTED_CHUNKS, pu.FILES_CHUNKS, pu.PLAN_CHUNKS), (2, 3, 4))          # as before paintings: see MAX_RUN_BYTES


class Models(Repo):
    """A 3D model with its textures: taken only as the website's normal form, written as
    the bytes that came, and gone again without a trace."""

    def test_a_model_comes_is_replaced_changes_its_kind_and_goes(self):
        one, two, three = png(32, fill=1), png(64, fill=2), png(16, fill=3)
        first = model("luca", "mace", 2)
        plan, done = self.run_once([mentry(data=first, textures=[one, two])], [first, one, two])
        self.assertEqual((len(plan["add"]), done["pack"], done["lines"]), (1, True, ["+ luca:mace"]))
        tree = self.tree()
        self.assertEqual(tree["assets/luca/models/item/u/mace.json"], first)        # the bytes that came, not a copy made here
        self.assertEqual((tree["assets/luca/textures/item/u/mace.png"], tree["assets/luca/textures/item/u/mace-2.png"]), (one, two))
        self.assertEqual(json.loads(tree["assets/luca/items/mace.json"]), {"model": {"type": "minecraft:model", "model": "luca:item/u/mace"}})
        self.assertEqual(json.loads(first)["textures"], {"0": "luca:item/u/mace", "1": "luca:item/u/mace-2"})
        (made,) = self.pipeline()["made"]
        self.assertEqual((self.pipeline()["format"], made["kind"]), (2, "model"))
        self.assertEqual(made["source"], {"model": sha(first), "texture": sha(one), "texture-2": sha(two)})
        self.assertEqual(made["paths"], {p: sha(tree[p]) for p in pu.paths_of("luca", "mace", "model", 2).values()})
        self.assertEqual(len(made["paths"]), 4)
        for path, data in self.by_hand.items():
            self.assertEqual(tree[path], data, path)
        # this pipeline's list says format 2 while a model is in it; the same list calling itself 1 is not read
        text = (self.root / pu.PIPELINE).read_text()
        (self.root / pu.PIPELINE).write_text(text.replace('"format": 2', '"format": 1'))
        with self.assertRaises(pu.Stop) as c:
            pu.load_pipeline(self.root)
        self.assertIn("a 3D model in a list of format 1", str(c.exception))
        (self.root / pu.PIPELINE).write_text(text)
        # the same list again: nothing to do
        plan, done = self.run_once([mentry(data=first, textures=[one, two])], [])
        self.assertEqual((plan["add"], plan["remove"], done["anything"]), ([], [], False))
        # a new version with one texture: the second texture's file goes with it
        second = model("luca", "mace", 1, boxes=2)
        plan, done = self.run_once([mentry(data=second, textures=[three])], [second, three])
        self.assertEqual(done["lines"], ["~ luca:mace"])
        tree = self.tree()
        self.assertNotIn("assets/luca/textures/item/u/mace-2.png", tree)
        self.assertEqual((tree["assets/luca/models/item/u/mace.json"], tree["assets/luca/textures/item/u/mace.png"]), (second, three))
        # only a texture changed: a new version too — and the run needs every file of it (the fetch job brings them all)
        plan, done = self.run_once([mentry(data=second, textures=[one])], [one])
        self.assertEqual((plan["add"], done["anything"]), ([], False))
        plan, done = self.run_once([mentry(data=second, textures=[one])], [second, one])
        self.assertEqual((done["lines"], self.tree()["assets/luca/textures/item/u/mace.png"]), (["~ luca:mace"], one))
        # the same name as a flat texture: the model made here takes the uploaded one's place, and the list is of format 1 again
        plan, done = self.run_once([entry("luca", "mace", two)], [two])
        self.assertEqual(done["lines"], ["~ luca:mace"])
        self.assertEqual(json.loads(self.tree()["assets/luca/models/item/u/mace.json"]),
                         {"parent": "minecraft:item/generated", "textures": {"layer0": "luca:item/u/mace"}})
        self.assertEqual((self.pipeline()["format"], self.pipeline()["made"][0]["kind"]), (1, "flat"))
        # … and a 3D model again, with four textures
        four = [png(fill=10 + i) for i in range(4)]
        third = model("luca", "mace", 4)
        plan, done = self.run_once([mentry(data=third, textures=four)], [third, *four])
        self.assertEqual(sorted(p for p in self.tree() if "/u/" in p),
                         ["assets/luca/models/item/u/mace.json", "assets/luca/textures/item/u/mace-2.png",
                          "assets/luca/textures/item/u/mace-3.png", "assets/luca/textures/item/u/mace-4.png",
                          "assets/luca/textures/item/u/mace.png"])
        # deleted on the website: everything of it goes
        plan, done = self.run_once([], [])
        self.assertEqual((done["lines"], done["pack"]), (["- luca:mace"], True))
        self.assertEqual(set(self.tree()), set(self.by_hand) | {pu.PIPELINE})
        self.assertEqual(self.pipeline(), {"format": 1, "made": [], "refused": []})

    def refused(self, data: bytes, textures=None, name="mace", count=None) -> str:
        """The code with which one model upload is refused — and the run goes on beside it."""
        textures = [png(32, fill=7)] if textures is None else textures
        good = png(fill=99)
        e = mentry("luca", name, data, textures)
        plan, done = self.run_once([e, entry("pond", "ok", good)], [data, *textures, good])
        self.assertEqual(done["lines"][0], "+ pond:ok")
        (refusal,) = [r for r in self.pipeline()["refused"] if r["name"] == name]
        self.assertEqual(refusal["files"], [f["sha256"] for f in e["files"]])     # the whole upload, every file of it
        self.assertFalse([p for p in self.tree() if f"/{name}" in p and p.startswith("assets/luca")])
        self.run_once([], [], {"ALLOW_MORE": "true"})
        return refusal["code"]

    def test_a_model_that_is_not_the_normal_form_itself_is_refused_and_the_run_goes_on(self):
        good = model()
        as_object = json.loads(good)
        spelled = lambda change: pm.text(change(json.loads(good)))                  # noqa: E731 — written by the rules, but not shaped by them
        self.assertEqual(self.refused(json.dumps(as_object, indent=2).encode() + b"\n"), "model-form")
        self.assertEqual(self.refused(good.rstrip(b"\n")), "model-form")
        self.assertEqual(self.refused(spelled(lambda m: {"credit": "me", **m})), "model-form")
        self.assertEqual(self.refused(spelled(lambda m: {"parent": "minecraft:item/handheld", **m})), "model-form")
        self.assertEqual(self.refused(spelled(lambda m: {**m, "elements": [{**m["elements"][0], "name": "box"}]})), "model-form")
        self.assertEqual(self.refused(spelled(lambda m: {**m, "textures": {"0": "minecraft:item/diamond"}})), "model-textures")
        self.assertEqual(self.refused(spelled(lambda m: {**m, "textures": {"0": "luca:item/u/other"}})), "model-textures")
        self.assertEqual(self.refused(spelled(lambda m: {**m, "textures": {"0": "pond:item/u/mace"}})), "model-textures")
        self.assertEqual(self.refused(spelled(lambda m: {**m, "elements": [{**m["elements"][0], "from": [0, 0, 32.5]}]})), "model-limits")
        self.assertEqual(self.refused(spelled(lambda m: {**m, "elements": m["elements"] * 257})), "model-limits")
        self.assertEqual(self.refused(b"this is no JSON\n"), "model-json")
        self.assertEqual(self.refused(b'{"textures":{"0":"luca:item/u/mace"},"textures":{},"elements":[]}\n'), "model-json")
        self.assertEqual(self.refused(b"[" * 100_000), "model-json")                 # nested too deep: a refusal, and the run goes on
        self.assertEqual(self.refused(png()), "model-json")                         # a picture where the model belongs
        # its textures are part of it: a model names exactly as many as came, and each is a texture
        self.assertEqual(self.refused(model(textures=2)), "model-textures")         # names a second texture, one came
        self.assertEqual(self.refused(good, [png(fill=1), png(fill=2)]), "model-textures")      # two came, it names one
        self.assertEqual(self.refused(good, [png(48)]), "size")
        self.assertEqual(self.refused(model(textures=2), [png(fill=1), png(data=b"no stream")]), "data")
        self.assertEqual(self.refused(model(textures=2), [png(fill=1), good]), "not-png")      # a model where a texture belongs
        # another upload's model, under this name: it names that upload's textures, not its own
        self.assertEqual(self.refused(model("luca", "sword")), "model-textures")
        self.assertEqual(self.refused(model("pond", "mace")), "model-textures")
        # and the good one is taken
        plan, done = self.run_once([mentry(data=good)], [good, png(32, fill=7)])
        self.assertEqual(done["lines"], ["+ luca:mace"])

    def test_a_refused_model_is_judged_once_and_a_new_version_anew(self):
        bad, t = model(textures=2), png(fill=1)
        e = mentry(data=bad, textures=[t])
        plan, done = self.run_once([e], [bad, t])
        self.assertEqual(done["lines"], ["x luca:mace (model-textures)"])
        self.assertEqual(self.pipeline()["format"], 2)                             # the refusal of a model: two files
        plan, done = self.run_once([e], [bad, t])
        self.assertEqual((plan["refuse"], plan["forget"], done["anything"]), ([], [], False))
        # the website wants the same model with another texture now, and that run did not fetch it: the refusal
        # was of other files than these, and is forgotten at once
        t9 = png(fill=9)
        plan, done = self.run_once([mentry(data=bad, textures=[t9])], [])
        self.assertEqual((len(plan["forget"]), self.pipeline()["refused"]), (1, []))
        self.run_once([e], [bad, t])
        self.assertEqual(len(self.pipeline()["refused"]), 1)
        # the same model with another texture is another upload: judged anew
        t2 = png(fill=2)
        plan, done = self.run_once([mentry(data=bad, textures=[t2])], [bad, t2])
        self.assertEqual(len(self.pipeline()["refused"]), 1)
        self.assertEqual(self.pipeline()["refused"][0]["files"], [sha(bad), sha(t2)])
        # a good version: taken, and the refusal goes
        good = model()
        plan, done = self.run_once([mentry(data=good, textures=[t2])], [good, t2])
        self.assertEqual((done["lines"], self.pipeline()["refused"]), (["+ luca:mace"], []))

    def test_a_model_s_names_in_the_pack_are_taken_by_nobody(self):
        data, t, t2 = model(textures=2), png(fill=1), png(fill=2)
        (self.root / "assets/luca/textures/item/u").mkdir(parents=True)
        (self.root / "assets/luca/textures/item/u/mace-2.png").write_bytes(b"by hand")
        self.commit("a file by hand where a model's second texture would lie")
        plan, done = self.run_once([mentry(data=data, textures=[t, t2])], [data, t, t2])
        self.assertEqual(done["lines"], ["x luca:mace (name-taken)"])
        self.assertEqual((self.root / "assets/luca/textures/item/u/mace-2.png").read_bytes(), b"by hand")
        # … also for a new version that grows into it: a flat texture first, then a model with two
        (self.root / "assets/luca/textures/item/u/mace-2.png").unlink()
        self.commit("gone")
        self.run_once([], [])
        self.run_once([entry("luca", "mace", t)], [t])
        (self.root / "assets/luca/textures/item/u/mace-2.png").write_bytes(b"by hand, later")
        self.commit("by hand again")
        plan, done = self.run_once([mentry(data=data, textures=[t, t2])], [data, t, t2])
        self.assertEqual(done["lines"], ["x luca:mace (name-taken)"])
        self.assertEqual(self.tree()["assets/luca/textures/item/u/mace.png"], t)    # the flat upload stays what it was
        # an upload's name never is another upload's texture: "-" is in no name
        self.assertEqual(sorted(pu.paths_of("luca", "mace", "model", 4).values())[-4:],
                         ["assets/luca/textures/item/u/mace-2.png", "assets/luca/textures/item/u/mace-3.png",
                          "assets/luca/textures/item/u/mace-4.png", "assets/luca/textures/item/u/mace.png"])
        self.assertFalse(pu.NAME_RE.fullmatch("mace-2"))
        for kind in ("sheet", "", 1, ["flat"], "Model", "model\n"):
            with self.assertRaises(pu.Stop):
                pu.judge_names("luca", "items", "mace", kind)
        for kind, textures in (("flat", 2), ("flat", 0), ("model", 0), ("model", 5), ("sheet", 1), ("model", True), ("model", "2")):
            with self.assertRaises(pu.Stop):
                pu.roles_of(kind, textures)

    def test_the_plan_is_bounded_by_what_one_job_hands_the_next(self):
        """An upload that would make the plan longer than its pieces waits; nothing stops.
        (Six refusals of five files each and the largest model: a plan of text.)"""
        t = png(fill=1)
        small, big = model("luca", "small"), model("luca", "big", boxes=256)
        wanted = pu.parse_wanted(listing(mentry("luca", "big", big, [t]), mentry("luca", "small", small, [t])))
        files = {sha(d): d for d in (small, big, t)}
        left: list[str] = []
        self.assertGreater(len(base64.b64encode(big)), 20_000)
        with mock.patch.object(pu, "PLAN_CHUNKS", 1), mock.patch.object(pu, "CHUNK", 20_000):
            plan = pu.make_plan(self.root, self.head(), wanted, files, None, left)
            self.assertEqual(([pu.label(pu.key_of(a)) for a in plan["add"]], left), (["luca:small"], ["luca:big"]))
            pu.chunks(json.dumps(plan, separators=(",", ":"), ensure_ascii=True), 1, "the plan")       # it fits
        plan = pu.make_plan(self.root, self.head(), wanted, files)
        self.assertEqual(len(plan["add"]), 2)


class ModelPlansOnNobodysWord(PlanOnNobodysWord):
    """The job that can write reads no model: a model is bytes with a SHA-256 to it. What
    holds them is the list the fetch job judged."""

    def test_a_model_as_the_plan_carries_it(self):
        add = self.madd()
        done = pu.apply_plan(self.root, self.plan(add=[add]), self.head(), NOW, self.listed(self.plan(add=[add])))
        self.assertEqual(done["lines"], ["+ luca:mace"])
        self.before = self.commit("a model") and self.tree()
        m, t = self.madd()["files"]
        other = png(fill=3)
        fake = {"role": "texture", "sha256": sha(other), "b64": base64.b64encode(other).decode()}
        for files in ([t], [m], [t, m], [m, t, t], [m, t, {**fake, "role": "texture-3"}], [m, m, t], [m, {**t, "role": "normal"}],
                      [m, t, {**fake, "role": "texture-2", "path": "pack.mcmeta"}], [], "all", [m, None]):
            self.stopped(self.plan(add=[{**self.madd(name="new"), "files": files}]))
        self.stopped(self.plan(add=[{**self.madd(name="new"), "kind": "flat"}]))
        self.stopped(self.plan(add=[{**self.add(name="new"), "kind": "model"}]))
        # a texture that does not begin as one; a model larger than a model may be
        junk = b"#!/bin/sh\nrm -rf /\n"
        self.stopped(self.plan(add=[self.madd(name="new", textures=[junk])]))
        self.stopped(self.plan(add=[self.madd(name="new", data=b"x" * (pu.MAX_MODEL + 1))]))
        self.stopped(self.plan(add=[self.madd(name="new", textures=[png() + bytes(pu.MAX_FILE)])]))
        # each file within its limit and the upload beyond its own
        heavy = [pu.PNG_SIGNATURE + bytes([i]) * 40_000 for i in range(4)]
        self.assertIn("larger than one upload", self.stopped(self.plan(add=[self.madd(name="new", data=b"x" * 100_000, textures=heavy)])))

    def test_a_new_version_does_not_grow_over_a_file_made_by_hand(self):
        """luca:gem is this pipeline's, a flat texture. A plan makes it a model with two
        textures — and where the second would lie, a file made by hand lies."""
        (self.root / "assets/luca/textures/item/u/gem-2.png").write_bytes(b"by hand")
        self.before = self.commit("by hand, beside an upload") and self.tree()
        grown = self.madd(name="gem", textures=[png(fill=1), png(fill=2)])
        self.assertIn("not this pipeline's", self.stopped(self.plan(add=[grown])))
        self.assertEqual((self.root / "assets/luca/textures/item/u/gem-2.png").read_bytes(), b"by hand")

    def test_the_list_holds_a_model_s_bytes_role_by_role(self):
        add = self.madd(name="new")
        m, t = (f["sha256"] for f in add["files"])
        key = ("luca", "items", "new")
        self.assertIn("does not name", self.stopped(self.plan(add=[add]), wanted=self.listed()))
        self.assertIn("does not name", self.stopped(self.plan(add=[add]), wanted=self.listed(None, (key, [m, sha(b"other")]))))
        self.assertIn("does not name", self.stopped(self.plan(add=[add]), wanted=self.listed(None, (key, [sha(b"other"), t]))))
        self.assertIn("does not name", self.stopped(self.plan(add=[add]), wanted=self.listed(None, (key, [t]))))    # listed as a flat texture
        self.assertIn("does not name", self.stopped(self.plan(add=[add]), wanted=self.listed(None, (key, [m, t, t]))))
        # the refusal of a model names all its files, in their order
        refusal = {"folder": "luca", "set": "items", "name": "new", "files": [m, t], "code": "model-form"}
        self.assertIn("does not name", self.stopped(self.plan(refuse=[{**refusal, "files": [t, m]}]), wanted=self.listed(None, (key, [m, t]))))
        self.assertIn("does not name", self.stopped(self.plan(refuse=[{**refusal, "files": [m]}]), wanted=self.listed(None, (key, [m, t]))))
        done = pu.apply_plan(self.root, self.plan(refuse=[refusal]), self.head(), NOW, self.listed(None, (key, [m, t])))
        self.assertEqual(done["lines"], ["x luca:new (model-form)"])

    def test_this_job_parses_no_model(self):
        """The check job is where a model is read. Here its bytes are written as they are —
        if the list names them — and tools/pack_model.py is not asked."""
        raw = b"\x00 whatever the list names \xff"
        add = self.madd(name="new", data=raw)
        with mock.patch.object(pu.pack_model, "check", side_effect=AssertionError("the apply job read a model")), \
                mock.patch.object(pu.pack_model, "parse", side_effect=AssertionError("the apply job read a model")), \
                mock.patch.object(pu, "check_png", side_effect=AssertionError("the apply job read a picture")):
            done = pu.apply_plan(self.root, self.plan(add=[add]), self.head(), NOW, self.listed(self.plan(add=[add])))
        self.assertEqual(done["lines"], ["+ luca:new"])
        self.assertEqual((self.root / "assets/luca/models/item/u/new.json").read_bytes(), raw)

    def test_an_upload_at_its_caps_is_handed_on_whole(self):
        """196,608 bytes — a model of 128 KiB and textures of 64 KiB together — fit one
        run's bytes, the fetch job's three pieces and the plan's four, alone."""
        big_model = b"m" * pu.MAX_MODEL
        textures = [pu.PNG_SIGNATURE + bytes([i]) * (16 * 1024 - 8) for i in range(4)]
        self.assertEqual(len(big_model) + sum(len(t) for t in textures), pu.MAX_UPLOAD)
        self.assertLessEqual(pu.MAX_UPLOAD, pu.MAX_RUN_BYTES)
        add = self.madd(name="new", data=big_model, textures=textures)
        carried = json.dumps({f["sha256"]: f["b64"] for f in add["files"]}, separators=(",", ":"))
        self.assertEqual(len(pu.chunks(carried, pu.FILES_CHUNKS, "what was fetched")), 3)
        plan = self.plan(add=[add], remove=[], forget=[])
        text = json.dumps(plan, separators=(",", ":"), ensure_ascii=True)
        self.assertLess(len(text), 270_000)
        self.assertEqual("".join(pu.chunks(text, pu.PLAN_CHUNKS, "the plan")), text)
        done = pu.apply_plan(self.root, json.loads(text), self.head(), NOW, self.listed(plan))
        self.assertEqual(done["lines"], ["+ luca:new"])
        # with a second upload in the same run that takes it beyond what a run carries: a stop
        self.before = self.commit("at the caps") and self.tree()
        rest = png() + bytes(pu.MAX_RUN_BYTES - pu.MAX_UPLOAD)
        self.assertGreater(pu.MAX_UPLOAD + len(rest), pu.MAX_RUN_BYTES)
        self.assertIn("more bytes", self.stopped(self.plan(add=[add, self.add(name="tiny", data=rest)])))


class FetchModels(Fetch):
    def test_an_upload_is_carried_whole_or_not_at_all(self):
        m, t, t2 = model(textures=2), png(fill=1), png(fill=2)
        e = mentry(data=m, textures=[t, t2])
        self.serve([e], [m, t])                                                     # its second texture: 404
        got = self.fetch()
        self.assertEqual((got["files"], got["note"]), ({}, "1 wanted, 0 fetched, 1 left for the next run"))
        self.serve([e], [m, t, t2])
        got = self.fetch()
        self.assertEqual((sorted(got["files"]), got["note"]), (sorted([sha(m), sha(t), sha(t2)]), "1 wanted, 3 fetched"))
        # a file two uploads share is fetched once
        self.serve([e, entry("pond", "flat", t)], [m, t, t2])
        Website.seen = []
        got = self.fetch()
        self.assertEqual(len(got["files"]), 3)
        self.assertEqual(len([p for p, _ in Website.seen if p.endswith(sha(t))]), 1)
        # what the repository holds is not fetched again; a changed texture alone is
        pu.apply_plan(self.root, pu.make_plan(self.root, self.head(), got["wanted"], got["files"]), self.head(), NOW, got["wanted"])
        self.commit("both")
        self.assertEqual(self.fetch()["files"], {})
        t3 = png(fill=3)
        self.serve([mentry(data=m, textures=[t, t3]), entry("pond", "flat", t)], [m, t, t3])
        self.assertEqual(sorted(self.fetch()["files"]), sorted([sha(m), sha(t), sha(t3)]))

    def test_each_file_by_its_role_s_limit_and_a_run_by_its_bytes(self):
        big_model = b"m" * 100_000                                                  # more than a texture may be, and a model may
        t = png(fill=1)
        self.serve([mentry("luca", "a", big_model, [t])], [big_model, t])
        self.assertEqual(len(self.fetch()["files"]), 2)
        # two such uploads: the second waits for the next run — bytes, not a stop
        other = b"n" * 100_000
        self.serve([mentry("luca", "a", big_model, [t]), mentry("luca", "b", other, [t])], [big_model, other, t])
        got = self.fetch()
        self.assertEqual((sorted(got["files"]), got["note"]), (sorted([sha(big_model), sha(t)]), "2 wanted, 2 fetched, 1 left for the next run"))
        # what this job hands on is counted as it will be written — with less room than there is, the second upload waits
        small = [png(fill=i) for i in range(4)]
        self.serve([mentry("luca", f"s{i}", textures=[d]) for i, d in enumerate(small)],
                   [*small, *(model("luca", f"s{i}") for i in range(4))])
        self.assertEqual(len(self.fetch()["files"]), 8)
        with mock.patch.object(pu, "FILES_CHUNKS", 1), mock.patch.object(pu, "CHUNK", 900):
            got = self.fetch()
            self.assertEqual((len(got["files"]), got["note"]), (4, "4 wanted, 4 fetched, 2 left for the next run"))
            carried = json.dumps({k: base64.b64encode(v).decode() for k, v in got["files"].items()}, separators=(",", ":"))
            pu.chunks(carried, 1, "what was fetched")                               # it fits what it was counted for
        # the website answers with more than the list said: no answer, a stop
        self.serve([mentry("luca", "a", big_model, [t])], [t], **{f"/export/pack/v1/file-{sha(big_model)}": (200, b"m" * (pu.MAX_MODEL + 1))})
        with self.assertRaises(pu.Stop):
            self.fetch()


class ThreeJobsModels(ThreeJobs):
    def test_a_model_from_the_website_to_the_commit(self):
        full = pm.text(pm.shape({"textures": {"0": "luca:item/u/mace", "particle": "#0"},
                                 "elements": [{"from": [0, 0, 0], "to": [15.75, 16, 15.75],
                                               "rotation": {"origin": [8, 8, 8], "axis": "y", "angle": 22.5},
                                               "faces": {side: {"texture": "#0", "uv": [0.25, 0.25, 15.75, 15.75]} for side in pm.DIRECTIONS}}]
                                 * pm.MAX_ELEMENTS}, ["luca:item/u/mace", "luca:item/u/mace-2"][:1]))
        self.assertGreater(len(full), 100_000)
        sheet, bad = heavy(7), model("luca", "odd", 2)
        flat = png(fill=1)
        self.serve([mentry(data=full, textures=[sheet]), mentry("luca", "odd", bad, [flat]), entry("pond", "lily", flat)],
                   [full, sheet, bad, flat])
        code, fetched, said = self.job("fetch", {"EXPORT_BASE": self.base})
        self.assertEqual((code, fetched["note"]), (0, "3 wanted, 4 fetched"), said)
        self.assertIn('"format":2', fetched["wanted1"])
        wanted = {f"WANTED{i}": fetched[f"wanted{i}"] for i in (1, 2)}
        code, checked, said = self.job("check", {**wanted, **{f"FILES{i}": fetched[f"files{i}"] for i in (1, 2, 3)}})
        self.assertEqual((code, checked["todo"]), (0, "yes"), said)
        self.assertEqual(checked["note"], "2 to add or replace, 0 to remove, 1 refused, 0 refusals forgotten")
        self.assertIn("refused: luca:odd — model-textures", said)
        code, applied, said = self.job("apply", {**wanted, **{f"PLAN{i}": checked[f"plan{i}"] for i in (1, 2, 3, 4)}})
        self.assertEqual((code, applied["pack"]), (0, "yes"), said)
        self.assertEqual(applied["title"], "Pack uploads: +luca:mace, +pond:lily, refused luca:odd (model-textures)")
        changed = sorted(line[3:] for line in self.git("status", "--porcelain", "--untracked-files=all").splitlines())
        self.assertEqual(changed, ["assets/luca/items/mace.json", "assets/luca/models/item/u/mace.json", "assets/luca/textures/item/u/mace.png",
                                   "assets/pond/items/lily.json", "assets/pond/models/item/u/lily.json", "assets/pond/textures/item/u/lily.png",
                                   "pipeline/uploads.json"])
        self.assertEqual((self.root / "assets/luca/models/item/u/mace.json").read_bytes(), full)
        self.commit(applied["title"])
        code, fetched, said = self.job("fetch", {"EXPORT_BASE": self.base})
        self.assertEqual(fetched["note"], "3 wanted, 0 fetched")

    def test_what_a_website_from_before_3d_models_would_send_stops_the_run(self):
        t = png(fill=1)
        before = {"format": 1, "uploads": [{"folder": "luca", "set": "items", "name": "mace", "kind": "model",
                                            "files": [{"role": "texture", "sha256": sha(t), "size": len(t)}]}]}
        self.serve([], [], **{"/export/pack/v1/wanted": (200, json.dumps(before).encode())})
        code, out, said = self.job("fetch", {"EXPORT_BASE": self.base})
        self.assertEqual(code, 1)
        self.assertIn("a 3D model in a list of format 1", out["stop"])


class TheWorkflowsApplyJob(Repo):
    """The apply job as GitHub runs it: the commands of .github/workflows/pack-uploads.yml
    themselves, taken from that file, in a checkout that has this repository's tools — up to
    the push, to a stand-in for GitHub beside it, and to tools/release.sh with a stand-in for
    gh. The step that commits looks at the checkout first and refuses what this pipeline does
    not make; only here is it held against what the script does make."""

    TOP = Path(pu.__file__).resolve().parent.parent
    WORKFLOW = TOP / ".github/workflows/pack-uploads.yml"
    website, serve, job = Fetch.website, Fetch.serve, ThreeJobs.job

    def setUp(self):
        super().setUp()
        self.website()
        for name in ("tools/pack_uploads.py", "tools/pack_model.py", "tools/release.sh", ".gitignore"):
            (self.root / name).parent.mkdir(exist_ok=True)
            (self.root / name).write_bytes((self.TOP / name).read_bytes())
        (self.root / "pack.png").write_bytes(png())
        self.commit("tools")
        self.origin = Path(self.tmp.name) / "origin.git"
        subprocess.run(["git", "clone", "--quiet", "--bare", str(self.root), str(self.origin)], check=True, capture_output=True)
        self.git("remote", "add", "origin", str(self.origin))
        self.bin = Path(self.tmp.name) / "bin"
        self.bin.mkdir()
        (self.bin / "gh").write_text('#!/bin/sh\necho "$*" >> "$GH_CALLS"\n')
        (self.bin / "gh").chmod(0o755)
        self.calls = Path(self.tmp.name) / "gh.calls"

    def commands(self, step: str) -> str:
        """What the apply job's step of that name runs."""
        job = self.WORKFLOW.read_text().split("\n  apply:\n")[1].split("\n  ping:\n")[0]
        said = job.split(f"      - name: {step}\n")[1].split("\n      - name: ")[0]
        first, _, rest = said.split("        run: ")[1].partition("\n")
        if first != "|":
            return first
        return "\n".join(line[10:] for line in rest.split("\n"))

    def step(self, name: str, env: dict) -> tuple[int, str]:
        out = Path(self.tmp.name) / "step.out"
        out.write_text("")
        done = subprocess.run(["bash", "-e", "-c", self.commands(name)], cwd=self.root, capture_output=True, text=True,
                              env={"PATH": f"{self.bin}:{os.environ['PATH']}", "HOME": self.tmp.name, "GITHUB_OUTPUT": str(out),
                                   "GITHUB_REPOSITORY": "o/r", "GITHUB_REF": "refs/heads/main", "GH_TOKEN": "t",
                                   "GH_CALLS": str(self.calls), **env})
        self.outputs = dict(line.split("=", 1) for line in out.read_text().splitlines())
        return done.returncode, done.stdout + done.stderr

    def run_of(self, *uploads) -> list[str]:
        """One whole run for these uploads, each (entry, its files): what its commit changed on the stand-in's main."""
        before = self.head()
        self.serve([e for e, _ in uploads], [d for _, files in uploads for d in files])
        code, fetched, said = self.job("fetch", {"EXPORT_BASE": self.base})
        self.assertEqual(code, 0, said)
        wanted = {f"WANTED{i}": fetched[f"wanted{i}"] for i in (1, 2)}
        code, checked, said = self.job("check", {**wanted, **{f"FILES{i}": fetched[f"files{i}"] for i in (1, 2, 3)}})
        self.assertEqual((code, checked["todo"]), (0, "yes"), said)
        code, said = self.step("Write what the plan says", {**wanted, **{f"PLAN{i}": checked[f"plan{i}"] for i in (1, 2, 3, 4)}})
        self.assertEqual((code, self.outputs["anything"]), (0, "yes"), said)
        title, pack = self.outputs["title"], self.outputs["pack"]
        self.calls.write_text("")
        code, said = self.step("Commit, push, release", {"TITLE": title, "PACK": pack})
        self.assertEqual(code, 0, said)
        pushed = subprocess.run(["git", "-C", str(self.origin), "rev-parse", "main"], capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(pushed, self.head())
        self.assertNotEqual(pushed, before)
        self.assertEqual("release create" in self.calls.read_text(), pack == "yes")
        self.assertEqual(self.git("status", "--porcelain"), "")
        return sorted(self.git("diff", "--name-only", "--no-renames", before, pushed).splitlines())

    def test_every_kind_of_upload_is_committed_replaced_and_taken_out(self):
        flat, sheets = png(fill=1), [png(32, fill=i) for i in range(pu.MAX_TEXTURES)]
        full = model("luca", "mace", len(sheets))
        cat, wider = wide((2, 3)), wide((4, 1))
        lily = (entry("pond", "lily", flat), [flat])
        mace = (mentry("luca", "mace", full, sheets), [full, *sheets])
        maces = ["assets/luca/items/mace.json", "assets/luca/models/item/u/mace.json",
                 "assets/luca/textures/item/u/mace-2.png", "assets/luca/textures/item/u/mace-3.png",
                 "assets/luca/textures/item/u/mace-4.png", "assets/luca/textures/item/u/mace.png"]
        lilies = ["assets/pond/items/lily.json", "assets/pond/models/item/u/lily.json", "assets/pond/textures/item/u/lily.png"]
        old, new = "assets/luca/textures/painting/u/2x3/cat.png", "assets/luca/textures/painting/u/4x1/cat.png"
        self.assertEqual(self.run_of(lily), [*lilies, pu.PIPELINE])
        self.assertEqual(self.run_of(lily, mace), [*maces, pu.PIPELINE])
        self.assertEqual(self.run_of(lily, mace, (pentry(data=cat), [cat])), [old, pu.PIPELINE])
        self.assertEqual(self.run_of(lily, mace, (pentry(data=wider, blocks=(4, 1)), [wider])), [old, new, pu.PIPELINE])
        self.assertEqual(self.run_of(lily), [*maces, new, pu.PIPELINE])
        worn, wing = aentry(icons={p: png(fill=i) for i, p in enumerate(pu.PIECES)}), eentry(icon=png(fill=9))
        changed = self.run_of(lily, worn, wing)
        self.assertEqual(len(changed), 2 + 4 + 4 * 3 + 5 + 1)
        self.assertEqual(self.run_of(lily), changed)
        bad = png(48)                                                               # a refusal alone: the list, and no release
        self.assertEqual(self.run_of(lily, (entry("pond", "odd", bad), [bad])), [pu.PIPELINE])

    def test_anything_else_in_the_checkout_is_not_committed(self):
        before = self.head()
        for name in ("tools/__pycache__/pack_model.cpython-312.pyc", "tools/release.sh", ".github/workflows/x.yml", "pack.mcmeta",
                     "assets/luca/items/u/gem.json", "assets/luca/items/gem.txt", "assets/luca/textures/item/gem.png",
                     "assets/luca/textures/item/u/gem-1.png", "assets/luca/textures/item/u/gem-5.png",
                     "assets/luca/models/item/u/gem-2.json", "assets/luca/items/gem-2.json",
                     "assets/luca/textures/painting/cat.png", "assets/luca/textures/painting/u/cat.png",
                     "assets/luca/textures/painting/u/5x1/cat.png", "assets/luca/textures/painting/u/1x0/cat.png",
                     "assets/luca/textures/painting/u/2x3/cat-2.png", "assets/luca/textures/painting/u/2x3/cat.png.mcmeta",
                     "assets/luca/equipment/u/gem.json", "assets/luca/equipment/gem-2.json", "assets/luca/equipment/gem.png",
                     "assets/luca/textures/entity/equipment/humanoid/gem.png", "assets/luca/textures/entity/equipment/humanoid_baby/u/gem.png",
                     "assets/luca/textures/entity/equipment/wings/u/gem-2.png",
                     "assets/Luca/items/gem.json", "pipeline/other.json"):
            with self.subTest(name):
                path = self.root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"x")
                code, said = self.step("Commit, push, release", {"TITLE": "x", "PACK": "no"})
                self.assertEqual((code, "something else changed" in said, name in said), (1, True, True), said)
                self.assertEqual(self.head(), before)
                self.git("reset", "--quiet", "--hard")
                self.git("clean", "--quiet", "-fdx")

    def test_a_name_nobody_may_have_is_not_committed(self):
        before = self.head()
        for name in ("assets/minecraft/items/gem.json", "assets/realms/items/gem.json", "assets/con/items/gem.json",
                     "assets/luca/items/nul.json", "assets/luca/textures/item/u/com1.png", "assets/lpt9/equipment/gem.json"):
            with self.subTest(name):
                (self.root / name).parent.mkdir(parents=True, exist_ok=True)
                (self.root / name).write_bytes(b"x")
                code, said = self.step("Commit, push, release", {"TITLE": "x", "PACK": "no"})
                self.assertEqual((code, "a name nobody may have" in said, name in said, self.head()), (1, True, True, before), said)
                self.git("clean", "--quiet", "-fdx")

    def test_a_look_that_fails_commits_nothing(self):
        """A broken pattern, a git or a cut that fails: no answer is no "nothing found"."""
        before = self.head()
        (self.root / "assets/luca/items").mkdir(parents=True)
        (self.root / "assets/luca/items/gem.json").write_text("{}")
        (self.root / "pipeline").mkdir()
        (self.root / pu.PIPELINE).write_text("{}")
        whole = self.commands("Commit, push, release")
        for old, new in (('ours="^(', 'ours="^(('), ("never='^", "never='^("), ("git status --porcelain", "git status --no-such-option"),
                         ("cut -c4-", "cut -c0-"), ("grep -vE", "/no/such/grep -vE"), ("grep -E --", "/no/such/grep -E --")):
            with self.subTest(new):
                self.assertEqual(whole.count(old), 1)
                with mock.patch.object(self, "commands", lambda step: whole.replace(old, new)):
                    code, said = self.step("Commit, push, release", {"TITLE": "x", "PACK": "no"})
                self.assertNotEqual(code, 0, said)
                self.assertNotIn("did not match any files", said)
                self.assertEqual((self.head(), self.git("diff", "--cached", "--name-only")), (before, ""))      # not even staged
        code, said = self.step("Commit, push, release", {"TITLE": "x", "PACK": "no"})          # and unbent it is committed
        self.assertEqual(code, 0, said)
        self.assertNotEqual(self.head(), before)



if __name__ == "__main__":
    unittest.main()

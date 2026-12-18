"""Tests of pack_model.py — the one list of what a 3D model of an upload may be.

This file, pack_model.py and model_cases.json are in the pack's repository (tools/ and
tools/tests/) and in the website's (kcsite/ and tests/), the same bytes in both: every
case of the table is run in both places, by the copy of the list that is there.

    python3 -m unittest discover -s tools/tests -v          (the pack's repository, its top folder)
    python -m unittest discover -s tests                    (the website's)

The pack's own three models are in the table by digest only. Where their files are at
hand — the pack's repository itself, or a folder named in PACK_TREE — they are shaped and
compared; elsewhere that one test is skipped and says so.

Standard library only.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
try:
    from kcsite import pack_model as pm                                     # the website's copy
except ImportError:
    sys.path.insert(0, str(HERE.parent))
    import pack_model as pm                                                 # the pack's: tools/pack_model.py

CASES = json.loads((HERE / "model_cases.json").read_text(encoding="ascii"))


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def code_of(call, *args, **kwargs) -> str:
    try:
        call(*args, **kwargs)
    except pm.ModelError as e:
        return e.code
    return "taken"


def box(**more) -> dict:
    return {"from": [0, 0, 0], "to": [16, 16, 16], "faces": {"up": {"texture": "#0"}}, **more}


OWN = pm.own_textures("pond", "lily", 1)


def plain(**more) -> dict:
    return {"textures": {"0": OWN[0]}, "elements": [box()], **more}


class Table(unittest.TestCase):
    def test_the_table_is_the_one_both_places_hold(self):
        self.assertEqual(CASES["format"], 1)
        self.assertEqual({k: len(v) for k, v in CASES.items() if k not in ("about", "format")},
                         {"shape": 5, "refused": 67, "stored": 29, "order": 13, "three": 3})

    def test_a_friends_model_becomes_its_normal_form(self):
        for case in CASES["shape"]:
            with self.subTest(case["case"]):
                data = pm.text(pm.shape(json.loads(json.dumps(case["model"])), case["own"], drop=True))
                self.assertEqual((len(data), sha(data)), (case["bytes"], case["sha256"]))
                # what is written is one line of ASCII, and is taken when read again as stored
                self.assertTrue(data.isascii() and data.endswith(b"\n") and data.count(b"\n") == 1)
                normal = pm.check(data, case["own"])
                self.assertEqual(pm.text(normal), data)
                # shaped a second time it stays what it is
                self.assertEqual(pm.text(pm.shape(json.loads(data), case["own"], drop=True)), data)
        first, shuffled = CASES["shape"][0], CASES["shape"][1]
        self.assertEqual(first["sha256"], shuffled["sha256"])                # the order of a file's keys is not the model

    def test_what_a_modelling_program_adds_is_gone_and_nothing_else(self):
        (case,) = [c for c in CASES["shape"] if c["case"].startswith("as a modelling program")]
        normal = pm.shape(json.loads(json.dumps(case["model"])), case["own"], drop=True)
        self.assertEqual(list(normal), ["textures", "elements", "display", "gui_light"])
        self.assertEqual([list(e) for e in normal["elements"]], [["from", "to", "rotation", "faces"]] * 2)
        self.assertEqual(list(normal["elements"][0]["faces"]), ["down", "up", "north", "south", "west", "east"])
        self.assertEqual(list(normal["display"]), list(pm.CONTEXTS))         # 'none' is not read by the loader
        self.assertEqual(normal["elements"][1]["to"], [10.5, 16.25, 10.5])   # a number stays the number it was
        # the same file as a stored model: each of its own keys is a refusal there
        self.assertEqual(code_of(pm.shape, case["model"], case["own"], drop=False), "form")

    def test_what_the_website_refuses_though_it_drops_unknown_keys(self):
        for case in CASES["refused"]:
            with self.subTest(case["case"]):
                self.assertEqual(code_of(pm.shape, case["model"], case["own"], drop=True), case["code"])
                self.assertNotEqual(code_of(pm.shape, case["model"], case["own"], drop=False), "taken")
        self.assertEqual({c["code"] for c in CASES["refused"]}, {"form", "limits", "parent", "textures"})

    def test_a_stored_model_is_taken_only_as_the_normal_form_itself(self):
        for case in CASES["stored"]:
            with self.subTest(case["case"]):
                self.assertEqual(code_of(pm.check, case["text"].encode("utf-8"), case["own"]), case["code"])
        taken = [c["case"] for c in CASES["stored"] if c["code"] == "taken"]
        self.assertEqual(len(taken), 2)
        self.assertEqual({c["code"] for c in CASES["stored"]}, {"taken", "form", "json", "limits", "parent", "textures"})

    def test_which_of_a_models_textures_is_the_first(self):
        for case in CASES["order"]:
            with self.subTest(case["case"]):
                if "values" in case:
                    self.assertEqual(pm.texture_values({"textures": case["textures"]}), case["values"])
                else:
                    self.assertEqual(code_of(pm.texture_values, {"textures": case["textures"]}), case["code"])
        self.assertEqual(sorted(["particle", "10", "2", "x", "1", "01"], key=pm.key_order), ["01", "1", "2", "10", "particle", "x"])
        self.assertEqual(pm.own_textures("frog", "crown", 4),
                         ["frog:item/u/crown", "frog:item/u/crown-2", "frog:item/u/crown-3", "frog:item/u/crown-4"])
        for count in (0, 5, True, "2", None):
            self.assertEqual(code_of(pm.own_textures, "frog", "crown", count), "textures")


class Limits(unittest.TestCase):
    def test_256_elements_and_not_one_more(self):
        """Two limits, each its own: 256 elements, and 128 KiB for the stored model. 256
        elements as a modelling program writes them — six faces, each with its texture and
        uv, and a rotation — fit; with every key a face can have on every face they are
        more than a stored model may be, and that is the refusal then."""
        def full(face: dict) -> dict:
            return plain(elements=[box(to=[15.75, 16, 15.75], rotation={"origin": [8, 8, 8], "axis": "y", "angle": 22.5},
                                       faces={side: {"texture": "#0", "uv": [0.25, 0.25, 15.75, 15.75], **face}
                                              for side in pm.DIRECTIONS})] * pm.MAX_ELEMENTS)
        data = pm.text(pm.shape(full({}), OWN, drop=True))
        self.assertLess(len(data), pm.MAX_BYTES)
        self.assertGreater(len(data), 100_000)
        pm.check(data, OWN)
        verbose = pm.text(pm.shape(full({"rotation": 90, "cullface": "north", "tintindex": 0}), OWN, drop=True))
        self.assertGreater(len(verbose), pm.MAX_BYTES)
        self.assertEqual(code_of(pm.check, verbose, OWN), "limits")
        self.assertEqual(code_of(pm.shape, plain(elements=[box()] * (pm.MAX_ELEMENTS + 1)), OWN, drop=True), "limits")

    def test_a_stored_model_has_a_size(self):
        normal = pm.text(pm.shape(plain(), OWN))
        self.assertEqual(code_of(pm.check, normal + b" " * pm.MAX_BYTES, OWN), "limits")
        self.assertEqual((pm.MAX_BYTES, pm.MAX_ELEMENTS, pm.MAX_TEXTURES, pm.MAX_KEYS), (128 * 1024, 256, 4, 16))

    def test_brackets_nested_a_hundred_thousand_deep_are_a_refusal_not_a_traceback(self):
        for deep in (b"[" * 100_000, b'{"a":' * 60_000, b"[" * 100_000 + b"]" * 100_000):
            self.assertLess(len(deep), 2 * 256 * 1024)
            self.assertEqual(code_of(pm.parse, deep), "json")
            self.assertEqual(code_of(pm.check, deep[:pm.MAX_BYTES], OWN), "json")

    def test_a_number_is_a_number(self):
        for bad in (True, False, None, "1", [1], {}):
            self.assertEqual(code_of(pm.shape, plain(elements=[box(to=[bad, 16, 16])]), OWN), "form", bad)
        for bad in (float("inf"), float("-inf"), float("nan"), 10 ** 400, -10 ** 400, 32.0000001, -16.0000001):
            self.assertEqual(code_of(pm.shape, plain(elements=[box(to=[bad, 16, 16])]), OWN), "limits", bad)
        # a whole number where the loader reads one
        for key, where in (("light_emission", "element"), ("rotation", "face"), ("tintindex", "face")):
            for bad in (1.0, True, "0", None):
                element = box(**{key: bad}) if where == "element" else box(faces={"up": {"texture": "#0", key: bad}})
                self.assertEqual(code_of(pm.shape, plain(elements=[element]), OWN), "form", (key, bad))
        self.assertEqual(code_of(pm.parse, b'{"a": NaN}'), "json")
        self.assertEqual(code_of(pm.parse, b'{"a": -Infinity}'), "json")
        self.assertEqual(pm.parse(b'{"a": 1e999}'), {"a": float("inf")})    # read without a word — and caught where it is used
        self.assertEqual(code_of(pm.parse, b'{"a": ' + b"9" * 5000 + b"}"), "json")

    def test_what_is_read_before_it_is_shaped(self):
        self.assertEqual(code_of(pm.parse, b'{"a":1,"a":2}'), "json")
        self.assertEqual(code_of(pm.parse, b'{"a":{"b":1,"b":1}}'), "json")
        self.assertEqual(code_of(pm.parse, b"\xef\xbb\xbf{}"), "json")       # a byte order mark
        self.assertEqual(code_of(pm.parse, b"\xff\xfe{\x00}\x00"), "json")   # UTF-16
        self.assertEqual(pm.parse("{\"a\":\"ä\"}".encode()), {"a": "ä"})    # a friend's file may be UTF-8 …
        normal = pm.text(pm.shape(plain(), OWN))
        self.assertEqual(code_of(pm.check, normal.replace(b"up", "üp".encode()), OWN), "form")     # … a stored model is ASCII
        self.assertEqual(code_of(pm.check, normal.replace(b"up", b"\xfcp"), OWN), "json")               # … and at least UTF-8
        for no_object in (b"[]", b"7", b'"x"', b"null", b"true"):
            self.assertEqual(code_of(pm.parse, no_object), "json")

    def test_a_models_error_says_nothing_it_did_not_judge(self):
        """What a refusal says is this file's own words, with at most a key of the texture
        map in it — judged by KEY_RE before — and never a value of the friend's."""
        nasty = "<script>alert(1)</script>"
        for model in (plain(textures={"0": nasty}), plain(elements=[box(faces={nasty: {"texture": "#0"}})]),
                      plain(elements=[box(faces={"up": {"texture": nasty}})]), plain(gui_light=nasty), {nasty: 1, **plain()},
                      plain(textures={nasty: OWN[0]}), plain(elements=[box(shade_direction_override=nasty)])):
            with self.assertRaises(pm.ModelError) as c:
                pm.shape(model, OWN, drop=False)
            self.assertNotIn("script", c.exception.detail + str(c.exception))
        with self.assertRaises(pm.ModelError) as c:
            pm.texture_values({"textures": {"0": "fine", "1": "not fine at all"}})
        self.assertNotIn("not fine", c.exception.detail)


class TheThree(unittest.TestCase):
    def test_the_packs_own_three_models(self):
        """Shaped as the website would shape them, each gives the normal form the table has
        by digest — in both places, wherever the three files are at hand."""
        trees = [Path(p) for p in (os.environ.get("PACK_TREE"), HERE.parent.parent) if p]
        tree = next((t for t in trees if all((t / c["path"]).is_file() for c in CASES["three"])), None)
        if tree is None:
            self.skipTest("the pack's three models are not at hand here (PACK_TREE names no folder that has them)")
        for case in CASES["three"]:
            with self.subTest(case["path"]):
                raw = (tree / case["path"]).read_bytes()
                if sha(raw) != case["raw_sha256"]:
                    self.skipTest(f"{case['path']} is another file than the table was made from")
                model = pm.parse(raw)
                values = pm.texture_values(model)
                own = pm.own_textures(case["folder"], case["name"], len(values))
                model["textures"] = {k: (v if v.startswith("#") else own[values.index(v)]) for k, v in model["textures"].items()}
                data = pm.text(pm.shape(model, own, drop=True))
                self.assertEqual((len(data), sha(data)), (case["normal_bytes"], case["normal_sha256"]))
                pm.check(data, own)


if __name__ == "__main__":
    unittest.main()

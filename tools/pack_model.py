#!/usr/bin/env python3
"""tools/pack_model.py — what a 3D model of an upload may be. One list, in two places.

This file is in the pack's repository as tools/pack_model.py and in the website's as
kcsite/pack_model.py: the same bytes. The website shapes a friend's model file with it
and stores the result; the pack's workflow reads the stored model with it again and takes
only what this file itself would have written. Neither takes the other's word — each runs
its own copy —, and the two copies are held together by their SHA-256 and by one table of
cases (tests/model_cases.json), which both test suites run.

What is kept of a model is what Minecraft 26.3's loader reads — the keys and the limits
were taken from the client jar's own classes (net.minecraft.client.resources.model.cuboid;
the docs' evidence/2026-12-18-model-loader) — and of that, what an upload may use:

    textures            a map, key -> "#key" (a reference) or one of the upload's OWN
                        textures. Every key ends at one of them, without a loop.
    elements            1 to 256 boxes: from, to, rotation, faces, light_emission,
                        shade_direction_override
    display             the nine contexts the loader names; each rotation, translation, scale
    gui_light           "front" or "side"
    ambientocclusion    true or false

A "parent" is read by the loader and refused here: it names a model outside the upload.
Every other key — credit, texture_size, groups, an element's name, "shade" (26.3 does not
read it) — is dropped where the website shapes a model, and is not in a stored one.

THE NORMAL FORM is the one way a stored model is written: the kept keys in the order of
this file's lists, compact, ASCII, on one line that ends with a line feed. `check` takes a
stored model only if writing it again gives the bytes it read.

Standard library only. Nothing here opens a file, a socket or a process.
"""
from __future__ import annotations

import json
import re

# ---- the limits, each by its name ---------------------------------------------------------------

MAX_BYTES = 128 * 1024          # a stored model
MAX_ELEMENTS = 256
MAX_TEXTURES = 4                # textures of its own
MAX_KEYS = 16                   # entries of its texture map
MAX_VALUE = 128                 # characters of a texture's value as a friend's file has it

KEY_RE = re.compile(r"[a-z0-9_]{1,16}")                 # a key of the texture map; judged with fullmatch

BOX = (-16, 32)                 # from, to: the loader's own bounds ("exceeds the allowed boundaries")
UV = (0, 16)                    # beyond it a face would reach outside its own sheet
ORIGIN = (-128, 128)            # the point an element is turned about
ANGLE = (-360, 360)             # an element's rotation, a display rotation; the loader has no list of angles
RESCALE = (-45, 45)             # … and "rescale": true only about one axis, within this: so the game's own models use it
TRANSLATION = (-80, 80)         # the loader clamps a display translation to this
SCALE = (-4, 4)                 # … and a display scale to this
LIGHT = (0, 15)                 # light_emission, a whole number
TINT = (-1, 255)                # tintindex, a whole number

# ---- the lists, each in the order the normal form writes it -------------------------------------

TOP = ("textures", "elements", "display", "gui_light", "ambientocclusion")
ELEMENT = ("from", "to", "rotation", "faces", "light_emission", "shade_direction_override")
ROTATION = ("origin", "axis", "angle", "x", "y", "z", "rescale")
DIRECTIONS = ("down", "up", "north", "south", "west", "east")
FACE = ("texture", "uv", "rotation", "cullface", "tintindex")
AXES = ("x", "y", "z")
QUADRANTS = (0, 90, 180, 270)                           # a face's rotation
CONTEXTS = ("thirdperson_righthand", "thirdperson_lefthand", "firstperson_righthand", "firstperson_lefthand",
            "head", "gui", "ground", "fixed", "on_shelf")
TRANSFORM = ("rotation", "translation", "scale")
GUI_LIGHT = ("front", "side")

# Why a model is not taken. "parent" is one of the website's sentences; a stored model
# that has one is simply not in its form.
CODES = ("json", "form", "limits", "textures", "parent")


class ModelError(Exception):
    """This is no model an upload may be. `code` is one of CODES; `detail` is for a person
    and is made of this file's own words and of values that were judged first."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(detail or code)
        assert code in CODES, code
        self.code, self.detail = code, detail


# ---- reading ------------------------------------------------------------------------------------

def _pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ModelError("json", "a key twice in one object")
        out[key] = value
    return out


def _constant(name):
    raise ModelError("json", "NaN or Infinity, which JSON does not have")


def parse(data: bytes) -> dict:
    """The bytes as one JSON object — or ModelError. A key twice in an object, NaN and
    Infinity are refused; so is nesting so deep that reading it gives up (a hundred
    thousand brackets fit into a file of this size)."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as e:
        raise ModelError("json", "not UTF-8") from e
    try:
        model = json.loads(text, object_pairs_hook=_pairs, parse_constant=_constant)
    except ModelError:
        raise
    except (ValueError, RecursionError) as e:           # RecursionError is no ValueError
        raise ModelError("json", "not JSON") from e
    if not isinstance(model, dict):
        raise ModelError("json", "JSON, but no object")
    return model


# ---- values -------------------------------------------------------------------------------------

def _number(value, bounds, what: str):
    """A JSON number within bounds. Not true or false — to Python a bool is an int —, and
    not 1e999, which reads as infinity without a word."""
    if type(value) not in (int, float):
        raise ModelError("form", f"{what} is no number")
    if value != value or value in (float("inf"), float("-inf")) or not bounds[0] <= value <= bounds[1]:
        raise ModelError("limits", f"{what} is outside {bounds[0]} … {bounds[1]}")
    return value


def _whole(value, bounds, what: str) -> int:
    if type(value) is not int:
        raise ModelError("form", f"{what} is no whole number")
    if not bounds[0] <= value <= bounds[1]:
        raise ModelError("limits", f"{what} is outside {bounds[0]} … {bounds[1]}")
    return value


def _vector(value, count: int, bounds, what: str) -> list:
    if type(value) is not list or len(value) != count:
        raise ModelError("form", f"{what} is not {count} numbers")
    return [_number(v, bounds, what) for v in value]


def _one_of(value, allowed, what: str):
    if type(value) not in (str, int) or isinstance(value, bool) or value not in allowed:
        raise ModelError("form", f"{what} is not one of {', '.join(str(a) for a in allowed)}")
    return value


def _flag(value, what: str) -> bool:
    if type(value) is not bool:
        raise ModelError("form", f"{what} is not true or false")
    return value


def _object(value, known, drop: bool, what: str) -> dict:
    """A JSON object, and what to do with a key that is not on `known`: dropped where the
    website shapes a friend's file, refused in a stored model."""
    if type(value) is not dict:
        raise ModelError("form", f"{what} is no object")
    if not drop:
        for key in value:
            if key not in known:
                raise ModelError("form", f"{what} has a key that a stored model does not have")
    return value


# ---- the textures -------------------------------------------------------------------------------

def key_order(key: str):
    """The order of a texture map's keys: numbers first, by their number, then the others
    by name."""
    return (0, int(key), key) if key.isdigit() else (1, 0, key)


def _texture_map(model) -> dict:
    textures = model.get("textures") if type(model) is dict else None
    if type(textures) is not dict or not 1 <= len(textures) <= MAX_KEYS:
        raise ModelError("textures", f"the model has no texture map of 1 to {MAX_KEYS} entries")
    for key in textures:
        if not KEY_RE.fullmatch(key):
            raise ModelError("textures", "a key of the texture map is not of a to z, 0 to 9 and _, 16 at most")
    return textures


def texture_values(model) -> list[str]:
    """For the website, before it writes the references itself: THE MODEL'S TEXTURES ARE THE
    VALUES OF ITS TEXTURE MAP THAT ARE NO REFERENCES, EACH ONCE, IN THE ORDER OF THEIR KEYS
    (key_order) — the first becomes the upload's own name, the next -2, and so on. Each
    value is judged here — a string of plain visible ASCII, MAX_VALUE characters at most —
    before anybody matches it against a file's name or shows it in a sentence."""
    textures = _texture_map(model)
    out = []
    for key in sorted(textures, key=key_order):
        value = textures[key]
        if type(value) is not str or not 1 <= len(value) <= MAX_VALUE or not all(33 <= ord(c) <= 126 for c in value):
            raise ModelError("textures", f"the texture \"{key}\" is no plain name")
        if not value.startswith("#") and value not in out:
            out.append(value)
    if not 1 <= len(out) <= MAX_TEXTURES:
        raise ModelError("textures", f"the model names {len(out)} textures; an upload has 1 to {MAX_TEXTURES}")
    return out


def own_textures(folder: str, name: str, count: int) -> list[str]:
    """What an upload's textures are called in the pack: <folder>:item/u/<name>, then
    <name>-2 … — a name has no "-", so these are nobody else's. Folder and name are the
    caller's to judge."""
    if type(count) is not int or not 1 <= count <= MAX_TEXTURES:
        raise ModelError("textures", f"an upload has 1 to {MAX_TEXTURES} textures")
    return [f"{folder}:item/u/{name}" + (f"-{i}" if i > 1 else "") for i in range(1, count + 1)]


def _textures(model, own: list[str]) -> dict:
    """The texture map of a model whose values are written already: each a reference or one
    of `own`. Every key ends at one of the upload's own textures — a reference to a key
    that is not there, or a loop, is refused (the game only logs it) —, and every one of
    them is named."""
    textures = _texture_map(model)
    for key, value in textures.items():
        if type(value) is not str or not (value in own or (value.startswith("#") and value[1:] in textures)):
            raise ModelError("textures", f"the texture \"{key}\" is neither a reference to a key of the map "
                                         "nor one of the upload's own textures")
    for key in textures:
        at, steps = key, 0
        while textures[at].startswith("#"):
            at, steps = textures[at][1:], steps + 1
            if steps > len(textures):
                raise ModelError("textures", f"the texture \"{key}\" refers to itself in a circle")
    if {v for v in textures.values() if not v.startswith("#")} != set(own):
        raise ModelError("textures", "the model does not name exactly the upload's own textures")
    return {key: textures[key] for key in sorted(textures, key=key_order)}


# ---- the shape ----------------------------------------------------------------------------------

def _rotation(value, drop: bool) -> dict:
    value = _object(value, ROTATION, drop, "an element's rotation")
    if "origin" not in value:
        raise ModelError("form", "an element's rotation has no origin")
    out = {"origin": _vector(value["origin"], 3, ORIGIN, "a rotation's origin")}
    by_axis = "axis" in value and "angle" in value
    by_xyz = all(k in value for k in AXES)
    if by_axis == by_xyz or (by_axis and any(k in value for k in AXES)) or (by_xyz and ("axis" in value or "angle" in value)):
        raise ModelError("form", "an element's rotation has neither an axis with an angle nor x, y and z — or both")
    if by_axis:
        out["axis"] = _one_of(value["axis"], AXES, "a rotation's axis")
        out["angle"] = _number(value["angle"], ANGLE, "a rotation's angle")
    else:
        for k in AXES:
            out[k] = _number(value[k], ANGLE, "a rotation's angle")
    if "rescale" in value:
        out["rescale"] = _flag(value["rescale"], "a rotation's rescale")
        # rescale stretches the turned box back to the block's faces. The game's own models
        # have it with one axis, at 22.5 or 45 degrees; what the loader makes of it beyond
        # that, or with x, y and z, nobody has read — so it is taken only there.
        if out["rescale"] and not (by_axis and RESCALE[0] <= out["angle"] <= RESCALE[1]):
            raise ModelError("limits", f"a rotation is rescaled and is not about one axis by {RESCALE[1]} degrees at most")
    return out


def _face(value, textures: dict, drop: bool) -> dict:
    value = _object(value, FACE, drop, "a face")
    texture = value.get("texture")
    if type(texture) is not str or not texture.startswith("#") or texture[1:] not in textures:
        raise ModelError("textures", "a face has no texture of the model's texture map (\"#key\")")
    out = {"texture": texture}
    if "uv" in value:
        out["uv"] = _vector(value["uv"], 4, UV, "a face's uv")
    if "rotation" in value:
        out["rotation"] = _one_of(_whole(value["rotation"], (0, 270), "a face's rotation"), QUADRANTS, "a face's rotation")
    if "cullface" in value:
        out["cullface"] = _one_of(value["cullface"], DIRECTIONS, "a face's cullface")
    if "tintindex" in value:
        out["tintindex"] = _whole(value["tintindex"], TINT, "a face's tintindex")
    return out


def _element(value, textures: dict, drop: bool) -> dict:
    value = _object(value, ELEMENT, drop, "an element")
    for k in ("from", "to", "faces"):
        if k not in value:
            raise ModelError("form", f"an element has no \"{k}\"")
    out = {"from": _vector(value["from"], 3, BOX, "an element's from"),
           "to": _vector(value["to"], 3, BOX, "an element's to")}
    if "rotation" in value:
        out["rotation"] = _rotation(value["rotation"], drop)
    faces = value["faces"]
    # A face under a name that is no direction is not dropped: the loader refuses the whole
    # model for it ("Unknown facing").
    if type(faces) is not dict or not 1 <= len(faces) <= len(DIRECTIONS) or any(side not in DIRECTIONS for side in faces):
        raise ModelError("form", "an element does not have one to six faces, each under down, up, north, south, west or east")
    out["faces"] = {side: _face(faces[side], textures, drop) for side in DIRECTIONS if side in faces}
    if "light_emission" in value:
        out["light_emission"] = _whole(value["light_emission"], LIGHT, "an element's light_emission")
    if "shade_direction_override" in value:
        out["shade_direction_override"] = _one_of(value["shade_direction_override"], DIRECTIONS,
                                                  "an element's shade_direction_override")
    return out


def _display(value, drop: bool) -> dict:
    value = _object(value, CONTEXTS, drop, "the display settings")
    out = {}
    for context in CONTEXTS:
        if context not in value:
            continue
        transform = _object(value[context], TRANSFORM, drop, "a display setting")
        kept = {}
        for part, bounds in zip(TRANSFORM, (ANGLE, TRANSLATION, SCALE)):
            if part in transform:
                kept[part] = _vector(transform[part], 3, bounds, f"a display setting's {part}")
        out[context] = kept
    return out


def shape(model, own: list[str], drop: bool = False) -> dict:
    """The model in its normal form, as a dict whose keys stand in the order they are
    written — or ModelError. `own`: the upload's own textures, as own_textures gives them;
    the model's texture map names these and references to itself, nothing else. `drop`:
    True where the website shapes a friend's file (a key the loader does not read is
    dropped), False for a stored model (such a key is refused)."""
    model = _object(model, TOP + ("parent",), drop, "the model")
    if "parent" in model:
        raise ModelError("parent", "the model names a parent, a model outside the upload")
    out = {"textures": _textures(model, own)}
    elements = model.get("elements")
    if type(elements) is not list:
        raise ModelError("form", "the model has no list of elements")
    if not 1 <= len(elements) <= MAX_ELEMENTS:
        raise ModelError("limits", f"the model has {len(elements)} elements; an upload has 1 to {MAX_ELEMENTS}")
    out["elements"] = [_element(e, out["textures"], drop) for e in elements]
    if "display" in model:
        out["display"] = _display(model["display"], drop)
    if "gui_light" in model:
        out["gui_light"] = _one_of(model["gui_light"], GUI_LIGHT, "gui_light")
    if "ambientocclusion" in model:
        out["ambientocclusion"] = _flag(model["ambientocclusion"], "ambientocclusion")
    return out


def text(normal: dict) -> bytes:
    """The one way a stored model is written."""
    return (json.dumps(normal, separators=(",", ":"), ensure_ascii=True, allow_nan=False) + "\n").encode("ascii")


def check(data: bytes, own: list[str]) -> dict:
    """A stored model, read again on nobody's word: it is taken only if it is exactly what
    `text(shape(…))` writes — so nothing but the kept keys, in their order, within the
    limits, naming the upload's own textures; and so in ASCII and on one line, because that
    is how it is written. Returns its normal form."""
    if len(data) > MAX_BYTES:
        raise ModelError("limits", "larger than a stored model may be")
    normal = shape(parse(data), own, drop=False)
    if text(normal) != data:
        raise ModelError("form", "not written the one way a stored model is")
    return normal

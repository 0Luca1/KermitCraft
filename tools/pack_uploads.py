#!/usr/bin/env python3
"""tools/pack_uploads.py — friends' textures, 3D models, paintings and armour from the website into the pack.

Run by the workflow .github/workflows/pack-uploads.yml, by its schedule and by hand, in three
jobs that trust each other as little as they can:

    fetch   holds the website's login (a Cloudflare service token) and nothing that can
            write. It asks the site's export for the wanted set — every upload that is
            not deleted — and for the files this repository does not hold yet.
    check   holds nothing: no login, no token that can write. It reads what was fetched
            as DATA — the list key by key, each PNG chunk by chunk and its picture data
            unpacked in full, each model by tools/pack_model.py — and makes the plan: what
            to add, replace, remove, refuse.
    apply   holds the token that can write and reads no picture and no model: a file is
            bytes with a SHA-256 to it. It takes the plan,
            judges every name in it again by its own rules and against the list the
            fetch job judged — an addition must be an upload the list names, with those
            bytes; a removal one it does not name —, writes the files, and the workflow
            commits, pushes and releases.

Nothing from the website is ever run, and nothing it sends decides a path by itself: a
path is built here, from a folder and a name that passed this file's own patterns and
lists. The website has the same rules; this file takes none of them on its word.

Where an upload lands (folder = a namespace of the pack, typed in game as folder:name).
A flat texture:

    assets/<folder>/textures/item/u/<name>.png    the uploaded bytes, as the site stored them
    assets/<folder>/models/item/u/<name>.json     made here: item/generated, one layer
    assets/<folder>/items/<name>.json             made here: the item definition

A 3D model — one to four textures of its own:

    assets/<folder>/models/item/u/<name>.json     the model, as the site stored it
    assets/<folder>/textures/item/u/<name>.png    its first texture
    assets/<folder>/textures/item/u/<name>-2.png  … to -4: its further textures
    assets/<folder>/items/<name>.json             made here: the item definition

An armour set — one to four pieces, each worn and named by itself, <name>_helmet and so on —
or an elytra, which is <name> alone:

    assets/<folder>/textures/entity/equipment/<layer>/u/<name>.png    its sheets, as uploaded
    assets/<folder>/equipment/<name>_<piece>.json                     made here, one a piece
    … and for a piece with an icon the three files of a flat texture of the name <name>_<piece>.

A name has no "-", so <name>-2 is nobody's upload. The u/ folders hold nothing made by
hand. Only items/ and equipment/ are shared with hand-made files: there a name must be free,
or be one this pipeline made. A piece's icon and a flat texture can want the same name: the
first has it.

A model is taken only in its normal form — exactly what tools/pack_model.py writes: the
keys Minecraft's loader reads and no other, within that file's limits, naming this
upload's own textures and nothing else of the pack or of the game.

pipeline/uploads.json is this pipeline's own list — what it made (each path with its
sha256, and the sha256 of the upload it came from) and what it refused (with a reason
code). It adds, replaces and removes ONLY what that list names. The list never says
who uploaded anything: the website does not send that.

Standard library only. No image library: a PNG is read by the code below.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import struct
import subprocess
import sys
import time
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))       # tools/: this file's own folder, of this checkout
import pack_model                                               # noqa: E402 — what a 3D model may be

# ---- the rules, this file's own ---------------------------------------------------------------

FORMATS = (1, 2, 3, 4)          # of the wanted set and of pipeline/uploads.json: 2 where a 3D model is in it,
                                # 3 where a painting is, 4 where an armour set or an elytra is
PLAN_FORMAT = 4                 # of the plan one job hands the next; a plan does not outlive its run
FOLDER_RE = re.compile(r"[a-z][a-z0-9_]{1,15}")        # judged with fullmatch, always
NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,23}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
COMMIT_RE = re.compile(r"[0-9a-f]{40}")
# vanilla's two namespaces: a file there replaces something of the game's own, for everyone
VANILLA = frozenset({"minecraft", "realms"})
# Names Windows cannot hold — with any extension, and as a folder. Git for Windows refuses
# to check out a path that has one as a part, and every hand commit to this repository is
# made on a PC: one such path on main, and that clone no longer pulls.
WINDOWS = frozenset({"con", "prn", "aux", "nul", *(f"com{i}" for i in range(10)), *(f"lpt{i}" for i in range(10))})
# a flat texture; a 3D model with its textures; a painting's picture; an armour set; an elytra
KINDS = ("flat", "model", "painting", "armour", "elytra")
# the set each kind belongs to
SETS = {"flat": "items", "model": "items", "painting": "paintings", "armour": "equipment", "elytra": "equipment"}
WORN = ("armour", "elytra")
PIECES = ("helmet", "chestplate", "leggings", "boots")          # of an armour set, in their order
# a worn sheet's role -> the game's name for the layer: one sheet for three pieces, one for the leggings
LAYERS = {"body": "humanoid", "legs": "humanoid_leggings", "wings": "wings"}
SHEETS = frozenset({(64, 32), (128, 64), (256, 128)})       # pixels of a worn sheet
MAX_SET_NAME = 13               # <name>_chestplate is a name like any other: 24 characters
MAX_FILES = 6                   # of one upload: an armour set's two sheets and four icons
BLOCKS = (1, 4)                 # a painting hangs 1 to 4 blocks wide and high (Luca, 2026-12-19); the game takes 16
GAME_BLOCKS = 16                # … which is how far this file looks for a painting's name under another size
MAX_TEXTURES = pack_model.MAX_TEXTURES

MAX_UPLOADS = 300               # in the wanted set
MAX_FILE = 64 * 1024            # one texture, as the site stores it
MAX_MODEL = pack_model.MAX_BYTES    # one model, as the site stores it: 128 KiB
MAX_PAINTING = 192 * 1024       # one painting's picture, as the site stores it: up to 256 by 256 pixels — and
                                # no larger than any other upload, so that a run carries it as it carries those
MAX_UPLOAD = 192 * 1024         # the files of one upload together: a model and its textures
MAX_LIST_CHARS = 200_000        # the wanted set as text: 300 models of four textures each are 194,430. (300 armour
                                # sets of six files would be more: the website takes no upload beyond this.)
MAX_CHANGES = 20                # uploads one run adds or replaces; the rest comes with the next run
MAX_REMOVALS = 5                # more than this AND more than half of what was made: a stop
MAX_RUN_BYTES = 200_000         # bytes carried by one run; the rest comes with the next run. MAX_UPLOAD fits,
                                # alone, and so does a painting. Not more: what the fetch job hands on — the
                                # list and the files — must stay under the megabyte a job's outputs have.
# One job hands the next its result as job outputs, which arrive there as environment
# variables. A variable has room for about 128 kB and a job's outputs for 1 MB (counted
# as UTF-16), so large values travel in pieces of this many characters.
CHUNK = 100_000
WANTED_CHUNKS = 2
FILES_CHUNKS = 3
PLAN_CHUNKS = 4

PIPELINE = "pipeline/uploads.json"
SITE = "https://kermitcraft.org"
# A run by hand with the workflow's input "more" carries this many uploads, and passes
# the one brake there is (too_many_removals).
MORE_CHANGES = 60

# Why an upload is refused: a fixed list. The website has a sentence for each.
CODES = frozenset({
    "not-png",        # no PNG signature
    "damaged",        # cut off, a wrong checksum, chunks out of order, data behind the end
    "header",         # an impossible header
    "interlaced",
    "size",           # not square, or not 16, 32 or 64 pixels a side; a worn sheet not 64x32, 128x64 or 256x128
    "palette",
    "transparency",
    "extra-chunk",    # a chunk a texture does not need (the site stores none)
    "data",           # the picture data is not exactly what the header says
    "too-large",
    "name-taken",     # the pack has that item already, made by hand
    "model-json",     # a model that is no JSON as the rules read it
    "model-form",     # … not in its normal form: a key the loader does not read, another order, a parent
    "model-limits",   # … beyond a limit: elements, a box's bounds, a number
    "model-textures", # … that names anything but its own textures, or not all of them
})
MODEL_CODES = {"json": "model-json", "form": "model-form", "parent": "model-form", "limits": "model-limits",
               "textures": "model-textures"}

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
SIDES = (16, 32, 64)
DEPTHS = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}


class Stop(Exception):
    """The run must not go on: something is wrong that is nobody's single upload — the
    list itself, this repository's own list, too many changes at once. The workflow
    fails, and its ping says why."""


class Refused(Exception):
    """One upload is refused; the run goes on. `code` is one of CODES."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(detail or code)
        assert code in CODES, code
        self.code = code


def more(env: dict) -> bool:
    """Was this run started by hand with "more" ticked? (Anything but the word GitHub
    writes for a ticked box is a no.)"""
    return env.get("ALLOW_MORE") == "true"


def batch(env: dict) -> int:
    """How many uploads one run adds or replaces. New uploads never stop a run: the site
    has its own caps (ten a player a day, 300 in all), and what is beyond a run's batch
    waits for the next run, as bytes beyond MAX_RUN_BYTES do."""
    return MORE_CHANGES if more(env) else MAX_CHANGES


def too_many_removals(removals: int, made: int, env: dict) -> bool:
    """The one brake: a run that would remove more than MAX_REMOVALS uploads AND more than
    half of everything this pipeline made stops and says so. That is the list that comes
    back empty — a site that lost its database, a wrong answer taken for the list —, not
    a friend who cleared out a folder. After a look, a run by hand with "more" passes."""
    return not more(env) and removals > MAX_REMOVALS and removals * 2 > made


def is_format(value) -> bool:
    return type(value) is int and value in FORMATS         # 1 to 4, not True and not 1.0


def within(root: Path, rel: str) -> Path:
    """root/rel — unless a link stands anywhere on the way, the last part included. A
    link among the parents (assets/x -> ../.github) would carry a write or a delete out of
    the three paths; nothing is read, written or removed through one."""
    path = root
    for part in rel.split("/"):
        path = path / part
        if path.is_symlink():
            raise Stop(f"{rel}: a link stands in the way, at {path.relative_to(root)} - this wants a look")
    return path


def key_of(entry: dict) -> tuple[str, str, str]:
    return entry["folder"], entry["set"], entry["name"]


def label(key) -> str:
    """An upload as a run's lines name it: an item is <folder>:<name>, and a painting says that it is one —
    each set has its names apart."""
    return f"{key[0]}:{key[2]}" + {"paintings": " (painting)", "equipment": " (worn)"}.get(key[1], "")


def judge_names(folder, set_name, name, kind=None) -> None:
    """A folder, set, name and kind as this file takes them — or Stop. Each a str, each
    judged whole (fullmatch: "$" would let a line feed behind the value by). With a kind,
    the set must be that kind's; without one — a removal, a refusal — one of the three."""
    if not isinstance(folder, str) or not FOLDER_RE.fullmatch(folder) or folder in VANILLA or folder in WINDOWS:
        raise Stop(f"a folder this pipeline does not take: {str(folder)[:40]!r}")
    if not isinstance(name, str) or not NAME_RE.fullmatch(name) or name in WINDOWS:
        raise Stop(f"a name this pipeline does not take: {str(name)[:40]!r}")
    if not isinstance(set_name, str) or (kind is not None and (not isinstance(kind, str) or kind not in KINDS)) \
            or set_name != (SETS[kind] if kind is not None else set_name) or set_name not in SETS.values():
        raise Stop(f"a set or kind this pipeline does not know: {str(set_name)[:20]!r}, {str(kind)[:20]!r}")
    if kind == "armour" and len(name) > MAX_SET_NAME:
        raise Stop(f"an armour set's name longer than {MAX_SET_NAME} characters: {name!r}")


def blocks_of(entry, what: str):
    """A painting's size in blocks, (wide, high), judged — or None for an upload that is no painting."""
    if entry["kind"] != "painting":
        return None
    return (whole_number(entry["width"], BLOCKS[0], BLOCKS[1], f"the width of {what}"),
            whole_number(entry["height"], BLOCKS[0], BLOCKS[1], f"the height of {what}"))


def pieces_of(entry, what: str):
    """An armour set's pieces, judged: some of PIECES, each once, in their order. None for any other kind."""
    if entry["kind"] != "armour":
        return None
    pieces = entry["pieces"]
    if not isinstance(pieces, list) or not pieces or pieces != [p for p in PIECES if p in pieces]:
        raise Stop(f"{what} does not name its pieces")
    return tuple(pieces)


def keys_of(kind, *others) -> set:
    """The keys an upload's entry has, by its kind: a painting names its two numbers, an armour set its pieces."""
    return {"folder", "set", "name", "kind", *others} | (
        {"width", "height"} if kind == "painting" else {"pieces"} if kind == "armour" else set())


def sized(entry: dict) -> dict:
    """What an entry says beside its names and files."""
    return {"width": entry["width"], "height": entry["height"]} if entry["kind"] == "painting" else \
        {"pieces": list(entry["pieces"])} if entry["kind"] == "armour" else {}


def ids_of(kind: str, name: str, pieces) -> dict[str, str]:
    """What a worn upload is called in the game: piece -> name. An elytra is one thing, piece ""."""
    return {p: f"{name}_{p}" for p in pieces} if kind == "armour" else {"": name}


def worn_roles(kind: str, pieces) -> tuple[list[str], list[str]]:
    """(the sheets such an upload must have, the icons it may have), in their order."""
    if kind == "elytra":
        return ["wings"], ["icon"]
    return (["body"] if set(pieces) - {"leggings"} else []) + (["legs"] if "leggings" in pieces else []), [f"icon-{p}" for p in pieces]


def roles_of(kind: str, textures: int = 1) -> list[str]:
    """The files of one upload by their roles, in their order: a flat texture is one file,
    "texture", and so is a painting; a 3D model is "model", "texture" and, for its further
    textures, "texture-2" to "texture-4"."""
    most = MAX_TEXTURES if kind == "model" else 1
    if kind not in KINDS or type(textures) is not int or not 1 <= textures <= most:
        raise Stop(f"no upload of the kind {str(kind)[:20]!r} has {str(textures)[:20]} textures")
    return (["model"] if kind == "model" else []) + ["texture"] + [f"texture-{i}" for i in range(2, textures + 1)]


def textures_of(kind, roles, pieces=None) -> int:
    """How many textures an upload with these roles has — or Stop, unless they are exactly
    the files of its kind, in their order. A model without its model file, a file twice,
    a texture-3 without a texture-2, a sheet no piece wants: each a Stop."""
    if isinstance(kind, str) and kind in WORN:
        sheets, icons = worn_roles(kind, pieces)
        if not isinstance(roles, list) or roles != sheets + [r for r in icons if r in roles]:
            raise Stop(f"not the files of one upload of the kind {kind!r}")
        return len(roles)
    count = sum(1 for r in roles if isinstance(r, str) and r.startswith("texture")) if isinstance(roles, list) else 0
    if not isinstance(kind, str) or kind not in KINDS or not 1 <= count <= MAX_TEXTURES or roles != roles_of(kind, count):
        raise Stop(f"not the files of one upload of the kind {str(kind)[:20]!r}")
    return count


def limit_of(role: str, kind: str = "flat") -> int:
    return MAX_MODEL if role == "model" else MAX_PAINTING if kind == "painting" else MAX_FILE


def upload_limit(kind: str) -> int:
    return MAX_PAINTING if kind == "painting" else MAX_UPLOAD


def source_of(entry: dict) -> dict[str, str]:
    """Which bytes an upload is: role -> sha256. Two versions of an upload differ in it."""
    return {f["role"]: f["sha256"] for f in entry["files"]}


def digests(entry: dict | None) -> list[str] | None:
    return None if entry is None else [f["sha256"] for f in entry["files"]]


def painting_path(folder: str, name: str, wide: int, high: int) -> str:
    return f"assets/{folder}/textures/painting/u/{wide}x{high}/{name}.png"


def other_places(folder: str, name: str) -> list[str]:
    """Where a painting of this name could lie already: the pack's own, by hand, and under
    every size — on a server one id is one painting, whatever its size."""
    return [f"assets/{folder}/textures/painting/{name}.png"] + [
        painting_path(folder, name, w, h) for w in range(1, GAME_BLOCKS + 1) for h in range(1, GAME_BLOCKS + 1)]


def worn_paths(folder: str, name: str, kind: str, pieces, roles) -> dict[str, str]:
    """The paths of an armour set or an elytra: each sheet and icon by its role, each piece's
    equipment definition as "worn-<piece>", an icon's item definition and model as
    "item-<piece>" and "model-<piece>"."""
    judge_names(folder, SETS.get(kind), name, kind)
    textures_of(kind, roles, pieces)
    paths = {}
    for role in roles:
        if role in LAYERS:
            paths[role] = f"assets/{folder}/textures/entity/equipment/{LAYERS[role]}/u/{name}.png"
    for piece, ident in ids_of(kind, name, pieces).items():
        paths[f"worn-{piece}"] = f"assets/{folder}/equipment/{ident}.json"
        icon = f"icon-{piece}" if piece else "icon"
        if icon in roles:
            paths[icon] = f"assets/{folder}/textures/item/u/{ident}.png"
            paths[f"item-{piece}"] = f"assets/{folder}/items/{ident}.json"
            paths[f"model-{piece}"] = f"assets/{folder}/models/item/u/{ident}.json"
    return paths


def paths_for(entry: dict, roles: list[str]) -> dict[str, str]:
    """The paths of a judged entry — of the list, the plan or this repository's own list — of any kind."""
    what, kind = label(key_of(entry)), entry["kind"]
    pieces = pieces_of(entry, what)
    if kind in WORN:
        return worn_paths(entry["folder"], entry["name"], kind, pieces, roles)
    return paths_of(entry["folder"], entry["name"], kind, textures_of(kind, roles), blocks_of(entry, what))


def same(made: dict, wanted: dict) -> bool:
    """Is what this pipeline made exactly what the list names? The bytes, role by role — and
    what the entry says beside them: the same picture can hang over other blocks, the same
    sheet can be another choice of pieces."""
    return made["kind"] == wanted["kind"] and made["source"] == source_of(wanted) and sized(made) == sized(wanted)


def paths_of(folder: str, name: str, kind: str = "flat", textures: int = 1, blocks=None) -> dict[str, str]:
    """The paths of one item or painting — built here, from names that were judged: its item
    definition, its model, and a texture for each texture role. A painting is one path
    and nothing else: its picture, under its size — which is where the server's job reads
    the size from."""
    judge_names(folder, SETS.get(kind), name, kind)
    if kind == "painting":
        if not (isinstance(blocks, tuple) and len(blocks) == 2
                and all(type(n) is int and BLOCKS[0] <= n <= BLOCKS[1] for n in blocks)) or textures != 1:
            raise Stop(f"{folder}:{name}: a painting without its size")
        return {"texture": painting_path(folder, name, blocks[0], blocks[1])}
    paths = {"item": f"assets/{folder}/items/{name}.json", "model": f"assets/{folder}/models/item/u/{name}.json"}
    for role in roles_of(kind, textures):
        if role != "model":
            paths[role] = f"assets/{folder}/textures/item/u/{name}{role[len('texture'):]}.png"
    return paths


def model_json(folder: str, name: str) -> bytes:
    return (json.dumps({"parent": "minecraft:item/generated", "textures": {"layer0": f"{folder}:item/u/{name}"}},
                       indent=2) + "\n").encode()


def item_json(folder: str, name: str) -> bytes:
    return (json.dumps({"model": {"type": "minecraft:model", "model": f"{folder}:item/u/{name}"}},
                       indent=2) + "\n").encode()


def worn_json(folder: str, name: str, kind: str, piece: str) -> bytes:
    """A piece's equipment definition: the one sheet it is drawn from. The game draws of it
    what belongs to the slot the piece is worn in."""
    layer = LAYERS["wings" if kind == "elytra" else "legs" if piece == "leggings" else "body"]
    return (json.dumps({"layers": {layer: [{"texture": f"{folder}:u/{name}"}]}}, indent=2) + "\n").encode()


def exact_keys(value, keys: set, what: str) -> dict:
    if not isinstance(value, dict) or set(value) != keys:
        raise Stop(f"{what} does not have exactly the keys {sorted(keys)}")
    return value


def whole_number(value, low: int, high: int, what: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise Stop(f"{what} is not a whole number from {low} to {high}")
    return value


# ---- the wanted set ---------------------------------------------------------------------------

def parse_wanted(text: str) -> list[dict]:
    """The website's list, judged key by key. Anything unexpected is the site's fault, not
    an uploader's: Stop."""
    if not isinstance(text, str) or len(text) > MAX_LIST_CHARS:
        raise Stop("the wanted set is larger than this pipeline reads")
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as e:
        raise Stop("the wanted set is not JSON") from e
    exact_keys(data, {"format", "uploads"}, "the wanted set")
    if not is_format(data["format"]):
        raise Stop("the wanted set has a format this pipeline does not know")
    uploads = data["uploads"]
    if not isinstance(uploads, list) or len(uploads) > MAX_UPLOADS:
        raise Stop(f"the wanted set is no list of at most {MAX_UPLOADS} uploads")
    seen, out = set(), []
    for entry in uploads:
        kind = entry.get("kind") if isinstance(entry, dict) else None
        if kind == "painting" and data["format"] < 3:
            # what a release of the website from before paintings sends for one: its kind as the
            # database has it, without its two numbers, in a list of format 1 or 2
            raise Stop(f"a painting in a list of format {data['format']}")
        if isinstance(kind, str) and kind in WORN and data["format"] < 4:
            raise Stop(f"an armour set or an elytra in a list of format {data['format']}")
        exact_keys(entry, keys_of(kind, "files"), "an upload of the wanted set")
        judge_names(entry["folder"], entry["set"], entry["name"], entry["kind"])
        key = key_of(entry)
        if entry["kind"] == "model" and data["format"] < 2:
            # what a release of the website from before 3D models sends for one: its kind as
            # the database has it, one texture, format 1
            raise Stop(f"{label(key)}: a 3D model in a list of format 1")
        blocks_of(entry, label(key))
        pieces = pieces_of(entry, label(key))
        files = entry["files"]
        if not isinstance(files, list) or not 1 <= len(files) <= MAX_FILES:
            raise Stop(f"{label(key)}: not the files of one upload")
        for f in files:
            exact_keys(f, {"role", "sha256", "size"}, f"a file of {label(key)}")
            if not isinstance(f["role"], str) or not isinstance(f["sha256"], str) or not SHA256_RE.fullmatch(f["sha256"]):
                raise Stop(f"{label(key)}: a file without a role, or that is none by its sha256")
        textures_of(entry["kind"], [f["role"] for f in files], pieces)
        total = sum(whole_number(f["size"], 1, limit_of(f["role"], entry["kind"]), f"the size of a file of {label(key)}")
                    for f in files)
        if total > upload_limit(entry["kind"]):
            raise Stop(f"{label(key)}: its files are larger together than one upload may be")
        if key in seen:
            raise Stop(f"{label(key)} comes twice in the wanted set")
        seen.add(key)
        out.append({"folder": entry["folder"], "set": entry["set"], "name": entry["name"], "kind": entry["kind"],
                    **sized(entry),
                    "files": [{"role": f["role"], "sha256": f["sha256"], "size": f["size"]} for f in files]})
    return sorted(out, key=key_of)


def format_of(kinds) -> int:
    """The format a list is written in: 4 only while an armour set or an elytra is in it, 3
    only while a painting is, 2 only while a 3D model is — so a list without any of them is
    what it was before there were any."""
    return 4 if set(WORN) & set(kinds) else 3 if "painting" in kinds else 2 if "model" in kinds else 1


def wanted_text(wanted: list[dict]) -> str:
    """The judged list again as text, for the next job: compact, one line, ASCII."""
    return json.dumps({"format": format_of({w["kind"] for w in wanted}), "uploads": [
        {"folder": w["folder"], "set": w["set"], "name": w["name"], "kind": w["kind"], **sized(w),
         "files": [{"role": f["role"], "sha256": f["sha256"], "size": f["size"]} for f in w["files"]]} for w in wanted]},
        separators=(",", ":"), ensure_ascii=True)


# ---- this repository's own list ---------------------------------------------------------------

def empty_pipeline() -> dict:
    return {"format": 1, "made": [], "refused": []}


def load_pipeline(root: Path) -> dict:
    """pipeline/uploads.json, judged like anything else that is read — it is this
    pipeline's own file, but a hand commit could have touched it."""
    path = within(root, PIPELINE)
    if not path.exists():
        return empty_pipeline()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError, RecursionError) as e:
        raise Stop(f"{PIPELINE} cannot be read") from e
    exact_keys(data, {"format", "made", "refused"}, PIPELINE)
    if not is_format(data["format"]) or not isinstance(data["made"], list) or not isinstance(data["refused"], list):
        raise Stop(f"{PIPELINE} is not of a format this pipeline knows")
    seen = set()
    for m in data["made"]:
        exact_keys(m, keys_of(m.get("kind") if isinstance(m, dict) else None, "source", "paths"), f"an entry of {PIPELINE}")
        judge_names(m["folder"], m["set"], m["name"], m["kind"])
        if m["kind"] == "model" and data["format"] < 2:
            raise Stop(f"{PIPELINE}: {label(key_of(m))} is a 3D model in a list of format 1")
        if m["kind"] == "painting" and data["format"] < 3:
            raise Stop(f"{PIPELINE}: {label(key_of(m))} is a painting in a list of format {data['format']}")
        if m["kind"] in WORN and data["format"] < 4:
            raise Stop(f"{PIPELINE}: {label(key_of(m))} is in a list of format {data['format']}")
        source = m["source"]
        if not isinstance(source, dict):
            raise Stop(f"{PIPELINE}: {label(key_of(m))} has no source")
        if m["kind"] in WORN:
            sheets, icons = worn_roles(m["kind"], pieces_of(m, f"{PIPELINE}: {label(key_of(m))}"))
            roles = sheets + [r for r in icons if r in source]
        else:
            textures = sum(1 for role in source if role.startswith("texture"))
            roles = roles_of(m["kind"], textures) if 1 <= textures <= MAX_TEXTURES else []
        if not roles or set(source) != set(roles):
            raise Stop(f"{PIPELINE}: {label(key_of(m))} does not name exactly the files of its kind")
        expect = paths_for(m, roles)
        paths = m["paths"]
        if not isinstance(paths, dict) or set(paths) != set(expect.values()):
            raise Stop(f"{PIPELINE}: {label(key_of(m))} does not name exactly its paths")
        for digest in (*source.values(), *paths.values()):
            if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
                raise Stop(f"{PIPELINE}: {label(key_of(m))} has something that is no sha256")
        if key_of(m) in seen:
            raise Stop(f"{PIPELINE}: {label(key_of(m))} comes twice")
        seen.add(key_of(m))
    for r in data["refused"]:
        exact_keys(r, {"folder", "set", "name", "files", "code", "at"}, f"a refusal of {PIPELINE}")
        judge_names(r["folder"], r["set"], r["name"])
        if r["set"] == "equipment" and data["format"] < 4:
            raise Stop(f"{PIPELINE}: the refusal of {label(key_of(r))} is in a list of format {data['format']}")
        if r["set"] == "paintings" and data["format"] < 3:
            raise Stop(f"{PIPELINE}: the refusal of {label(key_of(r))} is a painting's in a list of format {data['format']}")
        if (r["code"] not in CODES or not isinstance(r["files"], list)
                or not 1 <= len(r["files"]) <= (MAX_FILES if r["set"] == "equipment" else 1 + MAX_TEXTURES if data["format"] >= 2 else 1)
                or not all(isinstance(d, str) and SHA256_RE.fullmatch(d) for d in r["files"])
                or not isinstance(r["at"], str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", r["at"])):
            raise Stop(f"{PIPELINE}: the refusal of {label(key_of(r))} is not of its form")
    return data


def pipeline_text(data: dict) -> str:
    """This pipeline's list as it is written: format 4 only while it holds an armour set, an
    elytra or the refusal of one, format 3 only while it holds a painting or the
    refusal of one, format 2 only while it holds a 3D model or the refusal of one — a list
    without any of them is what it was before there were any."""
    two = any(m["kind"] == "model" for m in data["made"]) or any(len(r["files"]) > 1 for r in data["refused"])
    three = any(m["kind"] == "painting" for m in data["made"]) or any(r["set"] == "paintings" for r in data["refused"])
    four = any(m["kind"] in WORN for m in data["made"]) or any(r["set"] == "equipment" for r in data["refused"])
    data = {"format": 4 if four else 3 if three else 2 if two else 1,
            "made": sorted(data["made"], key=key_of),
            "refused": sorted(data["refused"], key=lambda r: (key_of(r), r["files"]))}
    return json.dumps(data, indent=1, sort_keys=True, ensure_ascii=True) + "\n"


def sha256_file(root: Path, rel: str) -> str | None:
    try:
        return hashlib.sha256(within(root, rel).read_bytes()).hexdigest()
    except OSError:
        return None


def drift(root: Path, pipeline: dict) -> list[str]:
    """Paths this pipeline made that are no longer what it made — changed or removed by
    hand. The run stops then: it replaces and removes only what it knows."""
    out = []
    for m in pipeline["made"]:
        for path, digest in sorted(m["paths"].items()):
            if sha256_file(root, path) != digest:
                out.append(path)
    return out


# ---- a PNG, read in full ----------------------------------------------------------------------

def sizes_of(blocks=None) -> frozenset:
    """The pixel sizes a picture may have: a square of 16, 32 or 64 for a texture; for a
    painting of W by H blocks, W·p by H·p for p of 16, 32 or 64. The game stretches a
    picture that does not fit its definition, so this is the only place that holds it."""
    if blocks is None:
        return frozenset((p, p) for p in SIDES)
    return frozenset((blocks[0] * p, blocks[1] * p) for p in SIDES)


def check_png(data: bytes, blocks=None, sheet: bool = False) -> dict:
    """Is this a texture? Its container walked — and, unlike on the website, its picture
    data unpacked: exactly as many bytes as the header says, a stream that ends where
    the data ends, every row's filter byte one of PNG's five. Refused with a code
    otherwise. The limit on the unpacked size is set BEFORE anything is unpacked: a small
    file that unpacks to gigabytes is stopped at one byte more than the header allows."""
    if len(data) > (MAX_FILE if blocks is None else MAX_PAINTING):
        raise Refused("too-large")
    if not data.startswith(PNG_SIGNATURE):
        raise Refused("not-png")
    at, facts, palette, seen_trns, idat, parts = len(PNG_SIGNATURE), None, None, False, "none", []
    while True:
        if at + 12 > len(data):
            raise Refused("damaged", "cut off")
        length, kind = struct.unpack(">I4s", data[at:at + 8])
        end = at + 12 + length
        if end > len(data) or not all(65 <= b <= 90 or 97 <= b <= 122 for b in kind):
            raise Refused("damaged", "a chunk that does not fit")
        body = data[at + 8:at + 8 + length]
        if zlib.crc32(kind + body) != struct.unpack(">I", data[end - 4:end])[0]:
            raise Refused("damaged", "a wrong checksum")
        at = end
        if facts is None:
            if kind != b"IHDR" or length != 13:
                raise Refused("damaged", "no header first")
            width, height, depth, colour, compression, filtering, interlace = struct.unpack(">IIBBBBB", body)
            if colour not in DEPTHS or depth not in DEPTHS[colour] or compression or filtering:
                raise Refused("header")
            if interlace:
                raise Refused("interlaced")
            if (width, height) not in (SHEETS if sheet else sizes_of(blocks)):
                raise Refused("size", f"{width}x{height}")
            facts = {"side": width, "high": height, "depth": depth, "colour": colour}
            continue
        if kind != b"IDAT" and idat == "open":
            idat = "closed"
        if kind == b"PLTE":
            if palette is not None or idat != "none" or seen_trns:
                raise Refused("damaged", "the palette out of place")
            if facts["colour"] in (0, 4) or length % 3 or not 1 <= length // 3 <= 256 \
                    or (facts["colour"] == 3 and length // 3 > 2 ** facts["depth"]):
                raise Refused("palette")
            palette = length // 3
        elif kind == b"tRNS":
            if seen_trns or idat != "none":
                raise Refused("damaged", "tRNS out of place")
            colour = facts["colour"]
            if colour in (4, 6) or (colour == 3 and (palette is None or not 1 <= length <= palette)) \
                    or (colour == 0 and length != 2) or (colour == 2 and length != 6):
                raise Refused("transparency")
            seen_trns = True
        elif kind == b"IDAT":
            if idat == "closed":
                raise Refused("damaged", "the picture data in two runs")
            if facts["colour"] == 3 and palette is None:
                raise Refused("palette")
            idat = "open"
            parts.append(body)
        elif kind == b"IEND":
            if length or at != len(data):
                raise Refused("damaged", "something in or behind the last chunk")
            break
        else:
            # The site stores five kinds of chunk and no other: anything else did not come
            # from there as it should have.
            raise Refused("extra-chunk", kind.decode("ascii"))
    if not parts:
        raise Refused("data", "no picture data")
    row = (facts["side"] * CHANNELS[facts["colour"]] * facts["depth"] + 7) // 8 + 1
    expected = facts["high"] * row
    unpacker = zlib.decompressobj()
    try:
        raw = unpacker.decompress(b"".join(parts), expected + 1)        # never more than one byte too many
    except zlib.error as e:
        raise Refused("data", "not a zlib stream") from e
    if len(raw) != expected:
        raise Refused("data", f"{len(raw)} bytes unpacked where the header says {expected}")
    if not unpacker.eof or unpacker.unused_data or unpacker.unconsumed_tail:
        raise Refused("data", "the stream does not end where the data ends")
    if any(raw[i] > 4 for i in range(0, expected, row)):
        raise Refused("data", "a row with a filter PNG does not have")
    return facts


# ---- a model, read again ----------------------------------------------------------------------

def check_model(data: bytes, folder: str, name: str, textures: int) -> None:
    """Is this a 3D model as the site stores one? Taken only as the normal form itself
    (tools/pack_model.py): the keys the loader reads and no other, in their order, within
    the limits — and naming this upload's own textures, each of them, and nothing else.
    Refused with a code otherwise; nothing a model can hold stops the run."""
    try:
        pack_model.check(data, pack_model.own_textures(folder, name, textures))
    except pack_model.ModelError as e:
        raise Refused(MODEL_CODES[e.code], e.detail) from e


def check_upload(wanted_entry: dict, datas: list[bytes]) -> None:
    """Every file of one upload, read in full: a flat texture's PNG; a model, and each of
    its textures; a painting's picture, against its size in blocks; an armour set's sheets
    and icons. Whether anything is drawn on a sheet where a piece is read from is not asked:
    a piece that is not there shows nothing, and the website's page says so."""
    folder, name, kind = wanted_entry["folder"], wanted_entry["name"], wanted_entry["kind"]
    roles = [f["role"] for f in wanted_entry["files"]]
    textures = textures_of(kind, roles, pieces_of(wanted_entry, f"{folder}:{name}"))
    for role, data in zip(roles, datas):
        if role == "model":
            check_model(data, folder, name, textures)
        else:
            check_png(data, blocks_of(wanted_entry, f"{folder}:{name}"), role in LAYERS)


# ---- fetch: the job that holds the website's login -------------------------------------------

def curl(url: str, out: Path, max_bytes: int, headers: dict[str, str]) -> int:
    """GET to a file; the status as a number, 0 for no answer. The headers — the login —
    reach curl on its standard input, never on its command line."""
    config = "".join(f'header = "{k}: {v}"\n' for k, v in headers.items())
    done = subprocess.run(
        ["curl", "--silent", "--max-time", "60", "--max-filesize", str(max_bytes), "--proto", "=https,http",
         "--output", str(out), "--write-out", "%{http_code}", "--config", "-", "--", url],
        input=config, capture_output=True, text=True, check=False)
    # a transfer curl gave up on — too large, cut off, timed out — is no answer, whatever
    # status line came before it
    return int(done.stdout) if done.returncode == 0 and done.stdout.isdigit() else 0


def fetch(root: Path, work: Path, env: dict) -> dict:
    """The wanted set, and the files this repository does not hold yet — at most
    MAX_RUN_BYTES of them; the rest with the next run."""
    base = env.get("EXPORT_BASE", SITE)
    headers = {}
    if base == SITE:                # the login goes to the website's own address and to no other
        for var, header in (("CF_ACCESS_CLIENT_ID", "CF-Access-Client-Id"), ("CF_ACCESS_CLIENT_SECRET", "CF-Access-Client-Secret")):
            value = env.get(var, "")
            if not re.fullmatch(r"[A-Za-z0-9._-]+", value):
                raise Stop(f"{var} is not set, or not of a secret's form")
            headers[header] = value
    work.mkdir(parents=True, exist_ok=True)
    status = curl(f"{base}/export/pack/v1/wanted", work / "wanted.raw", MAX_LIST_CHARS, headers)
    if status != 200:
        raise Stop(f"the website's export did not answer with the list (HTTP {status or 'none'})")
    try:
        wanted = parse_wanted((work / "wanted.raw").read_text(encoding="utf-8"))
    except UnicodeDecodeError as e:
        raise Stop("the wanted set is not text") from e
    pipeline = load_pipeline(root)
    made = {key_of(m): m for m in pipeline["made"]}
    refused = {(key_of(r), tuple(r["files"])) for r in pipeline["refused"]}
    need = [w for w in wanted if not (key_of(w) in made and same(made[key_of(w)], w)) and (key_of(w), tuple(digests(w))) not in refused]
    # `chars`: what this job hands on is one JSON object, sha256 -> base64, in FILES_CHUNKS pieces
    files, carried, chars, taken, later = {}, 0, 2, 0, []
    for w in need:
        if taken >= batch(env):
            later.append(label(key_of(w)))          # beyond this run's batch: the next run
            continue
        missing = {f["sha256"]: f for f in w["files"] if f["sha256"] not in files}
        size = sum(f["size"] for f in missing.values())
        room = sum(70 + 4 * ((f["size"] + 2) // 3) for f in missing.values())
        if carried + size > MAX_RUN_BYTES or chars + room > CHUNK * FILES_CHUNKS:
            later.append(label(key_of(w)))
            continue
        got, gone = {}, False
        for digest, f in missing.items():
            target = work / "file"
            status = curl(f"{base}/export/pack/v1/file-{digest}", target, limit_of(f["role"], w["kind"]), headers)
            if status == 404:
                gone = True                         # deleted or replaced since the list: the next list says
                break
            if status != 200:
                raise Stop(f"the website's export did not answer with a file it listed (HTTP {status or 'none'})")
            data = target.read_bytes()
            if hashlib.sha256(data).hexdigest() != digest or len(data) != f["size"]:
                raise Stop(f"{label(key_of(w))}: the bytes are not the ones the list names")
            got[digest] = data
        if gone:
            later.append(label(key_of(w)))          # an upload is carried whole or not at all
            continue
        files.update(got)
        carried += size
        chars += room
        taken += 1
    note = f"{len(wanted)} wanted, {len(files)} fetched" + (f", {len(later)} left for the next run" if later else "")
    return {"wanted": wanted, "files": files, "note": note}


# ---- check: the job that holds nothing --------------------------------------------------------

def make_plan(root: Path, base_commit: str, wanted: list[dict], files: dict[str, bytes], env: dict | None = None,
              left: list | None = None) -> dict:
    """What a run would do. Reads the fetched files in full; writes nothing.

    What one run carries is bounded HERE, per upload: going through the list in its order,
    an upload whose files are all at hand is taken only while fewer than batch(env) are
    taken, its bytes still fit under MAX_RUN_BYTES — each upload's bytes counted, also
    where two uploads share them (the same picture under seven names is seven times its
    size in the plan) — and the plan with it still fits into what one job hands the next,
    PLAN_CHUNKS pieces. What does not fit waits for the next run: no refusal, no stop, and
    the loop goes on, so a small upload behind a large one still gets in. The names of
    those that wait are appended to `left`."""
    pipeline = load_pipeline(root)
    changed_by_hand = drift(root, pipeline)
    if changed_by_hand:
        raise Stop("made by this pipeline and changed by hand since: " + ", ".join(changed_by_hand[:5]))
    made = {key_of(m): m for m in pipeline["made"]}
    refused = {(key_of(r), tuple(r["files"])) for r in pipeline["refused"]}
    wanted_by_key = {key_of(w): w for w in wanted}
    remove = [{"folder": k[0], "set": k[1], "name": k[2]} for k in sorted(made) if k not in wanted_by_key]
    # a refusal is kept while the site still wants exactly those files; after that it is forgotten
    forget = [{"folder": r["folder"], "set": r["set"], "name": r["name"], "files": r["files"]}
              for r in pipeline["refused"]
              if digests(wanted_by_key.get(key_of(r))) != r["files"]]
    if too_many_removals(len(remove), len(made), env or {}):
        raise Stop(f"{len(remove)} of the {len(made)} uploads this pipeline made are to be removed: this wants a look "
                   "(then: Run workflow by hand, with 'more' ticked)")
    add, refuse, carried = [], [], 0
    plan = {"format": PLAN_FORMAT, "base": base_commit, "add": add, "remove": remove, "refuse": refuse, "forget": forget}

    def written(part) -> int:
        return len(json.dumps(part, separators=(",", ":"), ensure_ascii=True)) + 1

    room = CHUNK * PLAN_CHUNKS - written(plan)
    # Who has a path now, where that is not the upload itself: a removal of this plan frees its
    # paths (removals are written first); an upload that is to change may free one with its own turn.
    owner = {path: k for k, m in made.items() if k in wanted_by_key for path in m["paths"]}
    freed = {path for k, m in made.items() if k not in wanted_by_key for path in m["paths"]}
    claimed: set[str] = set()
    for w in wanted:
        key = key_of(w)
        if key in made and same(made[key], w):
            continue                                            # in the pack as it is
        if (key, tuple(digests(w))) in refused:
            continue                                            # judged before; a new version has other bytes
        datas = [files.get(f["sha256"]) for f in w["files"]]
        if any(data is None for data in datas):
            continue                                            # not fetched this run: the next one
        size = sum(len(data) for data in datas)
        entry = {"folder": key[0], "set": key[1], "name": key[2], "kind": w["kind"], **sized(w),
                 "files": [{"role": f["role"], "sha256": f["sha256"], "b64": base64.b64encode(data).decode("ascii")}
                           for f, data in zip(w["files"], datas)]}
        if len(add) >= batch(env or {}) or carried + size > MAX_RUN_BYTES or written(entry) > room:
            if left is not None:
                left.append(label(key))
            continue                                            # beyond what this run carries: the next one
        try:
            for f, data in zip(w["files"], datas):
                if hashlib.sha256(data).hexdigest() != f["sha256"]:
                    raise Stop(f"{label(key)}: the bytes are not the ones the list names")
            ours = made[key]["paths"] if key in made else {}
            mine = paths_for(w, [f["role"] for f in w["files"]])
            holders = {owner[path] for path in mine.values() if path in owner} - {key}
            if any(not same(made[h], wanted_by_key[h]) and (h, tuple(digests(wanted_by_key[h]))) not in refused for h in holders):
                if left is not None:
                    left.append(label(key))
                continue                                        # its holder is to change: the run after that one
            for path in [*mine.values(), *(other_places(key[0], key[2]) if w["kind"] == "painting" else [])]:
                if path in claimed or (path not in ours and path not in freed and within(root, path).exists()):
                    raise Refused("name-taken", path)
            check_upload(w, datas)
        except Refused as e:
            refusal = {"folder": key[0], "set": key[1], "name": key[2], "files": digests(w), "code": e.code}
            refuse.append(refusal)
            room -= written(refusal)
            continue
        add.append(entry)
        claimed.update(mine.values())
        carried += size
        room -= written(entry)
    return plan


def plan_summary(plan: dict) -> str:
    return (f"{len(plan['add'])} to add or replace, {len(plan['remove'])} to remove, "
            f"{len(plan['refuse'])} refused, {len(plan['forget'])} refusals forgotten")


# ---- apply: the job that can write, and reads no picture --------------------------------------

def judge_plan(plan, root: Path, head: str, wanted: list[dict], env: dict | None = None) -> dict:
    """The plan, taken on nobody's word: every key, every name, every number again — and
    held against `wanted`, the list as the fetch job judged it. The check job is the one
    that unpacks friends' bytes; if it ever went wrong, the plan could be of the right
    form and still say something the website never asked for. So: an addition must be an
    upload the list names, with exactly those bytes; a removal one the list does not
    name; a refusal one it names with that file; a forgotten refusal one it no longer
    calls for."""
    exact_keys(plan, {"format", "base", "add", "remove", "refuse", "forget"}, "the plan")
    if type(plan["format"]) is not int or plan["format"] != PLAN_FORMAT:
        raise Stop("the plan has a format this pipeline does not know")
    listed = {key_of(w): w for w in wanted}
    if not isinstance(plan["base"], str) or not COMMIT_RE.fullmatch(plan["base"]) or plan["base"] != head:
        raise Stop("the plan was made for another commit than the one checked out")
    for part in ("add", "remove", "refuse", "forget"):
        if not isinstance(plan[part], list):
            raise Stop(f"the plan's {part} is no list")
    # The bounds of a run, as the second line: make_plan keeps to them per upload, so a plan
    # that is beyond them was not made by it.
    if len(plan["add"]) > batch(env or {}) or max(len(plan["remove"]), len(plan["refuse"]), len(plan["forget"])) > MAX_UPLOADS:
        raise Stop("the plan holds more than one run may do")
    pipeline = load_pipeline(root)
    made = {key_of(m): m for m in pipeline["made"]}
    if too_many_removals(len(plan["remove"]), len(made), env or {}):
        raise Stop(f"the plan removes {len(plan['remove'])} of the {len(made)} uploads this pipeline made: this wants a look")
    going = {key_of(r) for r in plan["remove"] if isinstance(r, dict) and {"folder", "set", "name"} <= set(r)
             and all(isinstance(r[k], str) for k in ("folder", "set", "name"))}       # judged below, each of them
    freed = {path for k, m in made.items() if k in going and k not in listed for path in m["paths"]}
    touched, claimed, total = set(), set(), 0
    for a in plan["add"]:
        exact_keys(a, keys_of(a.get("kind") if isinstance(a, dict) else None, "files"), "an addition of the plan")
        judge_names(a["folder"], a["set"], a["name"], a["kind"])
        key, files = key_of(a), a["files"]
        blocks_of(a, f"the plan's {label(key)}")
        pieces_of(a, f"the plan's {label(key)}")
        if not isinstance(files, list) or not 1 <= len(files) <= MAX_FILES:
            raise Stop(f"the plan's {label(key)} is not of its form")
        for f in files:
            exact_keys(f, {"role", "sha256", "b64"}, f"a file of the plan's {label(key)}")
            if not isinstance(f["role"], str) or not isinstance(f["sha256"], str) or not SHA256_RE.fullmatch(f["sha256"]) \
                    or not isinstance(f["b64"], str):
                raise Stop(f"the plan's {label(key)} is not of its form")
        mine = paths_for(a, [f["role"] for f in files])
        size = 0
        for f in files:
            try:
                data = base64.b64decode(f["b64"], validate=True)
            except ValueError as e:
                raise Stop(f"the plan's {label(key)} carries no base64") from e
            # a model is bytes with a sha256 to this job, which parses nothing; a texture at
            # least begins as one
            if not 0 < len(data) <= limit_of(f["role"], a["kind"]) or hashlib.sha256(data).hexdigest() != f["sha256"] \
                    or (f["role"] != "model" and not data.startswith(PNG_SIGNATURE)):
                raise Stop(f"the plan's {label(key)} carries other bytes than it names")
            f["data"] = data
            size += len(data)
        if size > upload_limit(a["kind"]):
            raise Stop(f"the plan's {label(key)} is larger than one upload may be")
        total += size
        w = listed.get(key)
        if w is None or source_of(w) != source_of(a) or w["kind"] != a["kind"] or sized(w) != sized(a):
            # role by role; another kind has other roles — and a painting its two numbers
            raise Stop(f"the plan adds {label(key)}, which the list does not name with those bytes")
        ours = made[key]["paths"] if key in made else {}
        for path in [*mine.values(), *(other_places(a["folder"], a["name"]) if a["kind"] == "painting" else [])]:
            if within(root, path).exists() and path not in ours and path not in freed:
                raise Stop(f"{path} is there and not this pipeline's: it is not overwritten")
            if path in claimed:
                raise Stop(f"the plan writes {path} twice")
        claimed.update(mine.values())
        if key in touched:
            raise Stop(f"the plan names {label(key)} twice")
        touched.add(key)
    if total > MAX_RUN_BYTES:
        raise Stop("the plan carries more bytes than one run may")
    for r in plan["remove"]:
        exact_keys(r, {"folder", "set", "name"}, "a removal of the plan")
        judge_names(r["folder"], r["set"], r["name"])
        if key_of(r) not in made:
            raise Stop(f"the plan removes {label(key_of(r))}, which this pipeline did not make")
        if key_of(r) in listed:
            raise Stop(f"the plan removes {label(key_of(r))}, which the list still names")
        for path in made[key_of(r)]["paths"]:
            within(root, path)
        if key_of(r) in touched:
            raise Stop(f"the plan names {label(key_of(r))} twice")
        touched.add(key_of(r))
    for r in plan["refuse"]:
        exact_keys(r, {"folder", "set", "name", "files", "code"}, "a refusal of the plan")
        judge_names(r["folder"], r["set"], r["name"])
        if r["code"] not in CODES or not isinstance(r["files"], list) \
                or not all(isinstance(d, str) and SHA256_RE.fullmatch(d) for d in r["files"]):
            raise Stop(f"the plan's refusal of {label(key_of(r))} is not of its form")
        if digests(listed.get(key_of(r))) != r["files"]:
            raise Stop(f"the plan refuses {label(key_of(r))}, which the list does not name with those files")
        if key_of(r) in touched:
            raise Stop(f"the plan names {label(key_of(r))} twice")
        touched.add(key_of(r))
    known = {(key_of(r), tuple(r["files"])) for r in pipeline["refused"]}
    for f in plan["forget"]:
        exact_keys(f, {"folder", "set", "name", "files"}, "a forgotten refusal of the plan")
        judge_names(f["folder"], f["set"], f["name"])
        if not isinstance(f["files"], list) or not all(isinstance(d, str) for d in f["files"]) \
                or (key_of(f), tuple(f["files"])) not in known:
            raise Stop(f"the plan forgets a refusal of {label(key_of(f))} that is not on the list")
        if digests(listed.get(key_of(f))) == f["files"]:
            raise Stop(f"the plan forgets the refusal of {label(key_of(f))}, which the list still calls for")
    return pipeline


def write_new(root: Path, rel: str, data: bytes) -> None:
    within(root, rel).parent.mkdir(parents=True, exist_ok=True)
    within(root, rel).write_bytes(data)            # judged again: no link was there, none is now


def apply_plan(root: Path, plan: dict, head: str, now: str, wanted: list[dict], env: dict | None = None) -> dict:
    """Write what the plan says, into the checkout. Returns what changed, for the commit."""
    pipeline = judge_plan(plan, root, head, wanted, env)
    if drift(root, pipeline):
        raise Stop("made by this pipeline and changed by hand since: nothing is written")
    made = {key_of(m): m for m in pipeline["made"]}
    lines = []
    for r in plan["remove"]:
        for path in sorted(made[key_of(r)]["paths"]):
            within(root, path).unlink()
        del made[key_of(r)]
        lines.append(f"- {label(key_of(r))}")
    for a in plan["add"]:
        folder, name, kind, key = a["folder"], a["name"], a["kind"], key_of(a)
        by_role = {f["role"]: f["data"] for f in a["files"]}
        paths = paths_for(a, [f["role"] for f in a["files"]])
        # a flat texture's model is made here; a 3D model's is the uploaded one, as bytes; a
        # painting is its picture and nothing else — its definition is the server's job's
        contents = {}
        if kind in WORN:
            for piece, ident in ids_of(kind, name, a.get("pieces")).items():
                contents[paths[f"worn-{piece}"]] = worn_json(folder, name, kind, piece)
                if f"item-{piece}" in paths:
                    contents[paths[f"item-{piece}"]] = item_json(folder, ident)
                    contents[paths[f"model-{piece}"]] = model_json(folder, ident)
        elif kind != "painting":
            contents = {paths["item"]: item_json(folder, name),
                        paths["model"]: by_role["model"] if kind == "model" else model_json(folder, name)}
        for role, data in by_role.items():
            if role != "model":
                contents[paths[role]] = data
        if key in made:
            # a new version of another kind, with fewer textures, or — a painting — of another
            # size, whose picture lies elsewhere: what it no longer has goes
            for path in sorted(set(made[key]["paths"]) - set(contents)):
                within(root, path).unlink()
        for path, data in contents.items():
            write_new(root, path, data)
        lines.append(f"{'~' if key in made else '+'} {label(key)}")
        made[key] = {"folder": folder, "set": SETS[kind], "name": name, "kind": kind, **sized(a),
                     "source": {f["role"]: f["sha256"] for f in a["files"]},
                     "paths": {path: hashlib.sha256(data).hexdigest() for path, data in contents.items()}}
    gone = {(key_of(f), tuple(f["files"])) for f in plan["forget"]}
    refused = [r for r in pipeline["refused"] if (key_of(r), tuple(r["files"])) not in gone]
    for r in plan["refuse"]:
        refused = [x for x in refused if key_of(x) != key_of(r)]          # one refusal a name: the newest
        refused.append({"folder": r["folder"], "set": r["set"], "name": r["name"], "files": r["files"],
                        "code": r["code"], "at": now})
        lines.append(f"x {label(key_of(r))} ({r['code']})")
    new = pipeline_text({"made": list(made.values()), "refused": refused})
    old = within(root, PIPELINE).read_text(encoding="utf-8") if within(root, PIPELINE).exists() else None
    if new != old and (old is not None or made or refused):
        write_new(root, PIPELINE, new.encode())
    pack = bool(plan["add"] or plan["remove"])
    return {"pack": pack, "anything": pack or new != (old or pipeline_text(empty_pipeline())), "lines": lines}


# ---- between the jobs -------------------------------------------------------------------------

def chunks(text: str, count: int, what: str) -> list[str]:
    if len(text) > CHUNK * count:
        raise Stop(f"{what} is larger than one run can hand on")
    return [text[i * CHUNK:(i + 1) * CHUNK] for i in range(count)]


def write_outputs(values: dict[str, str]) -> None:
    """Job outputs, one line each. Every value written here is ASCII without a line
    break — JSON made by this file, or base64."""
    target = os.environ.get("GITHUB_OUTPUT")
    lines = []
    for name, value in values.items():
        if "\n" in value or "\r" in value or not value.isascii():
            raise Stop(f"the output {name} is not one line of ASCII")
        lines.append(f"{name}={value}\n")
    if target:
        with open(target, "a", encoding="ascii") as f:
            f.writelines(lines)
    else:
        sys.stdout.write("".join(f"{line[:160].rstrip()}{' …' if len(line) > 160 else ''}\n" for line in lines))


def joined(env: dict, name: str, count: int) -> str:
    return "".join(env.get(f"{name}{i + 1}", "") for i in range(count))


def git_head(root: Path) -> str:
    return subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in ("fetch", "check", "apply"):
        print("usage: pack_uploads.py fetch|check|apply   (run by the workflow, in the repository's checkout)", file=sys.stderr)
        return 2
    root, env = Path.cwd(), dict(os.environ)
    try:
        if argv[1] == "fetch":
            got = fetch(root, Path(env.get("RUNNER_TEMP", "/tmp")) / "pack-uploads", env)
            carried = json.dumps({k: base64.b64encode(v).decode("ascii") for k, v in sorted(got["files"].items())},
                                 separators=(",", ":"))
            text = wanted_text(got["wanted"])
            write_outputs({"note": got["note"],
                           **{f"wanted{i + 1}": c for i, c in enumerate(chunks(text, WANTED_CHUNKS, "the wanted set"))},
                           **{f"files{i + 1}": c for i, c in enumerate(chunks(carried, FILES_CHUNKS, "what was fetched"))}})
            print(got["note"])
        elif argv[1] == "check":
            wanted = parse_wanted(joined(env, "WANTED", WANTED_CHUNKS))
            try:
                carried = json.loads(joined(env, "FILES", FILES_CHUNKS) or "{}")
                if not isinstance(carried, dict):
                    raise ValueError("no object")
                files = {}
                for digest, b64 in carried.items():
                    if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest) or not isinstance(b64, str):
                        raise ValueError("not of its form")
                    files[digest] = base64.b64decode(b64, validate=True)
            except (ValueError, RecursionError) as e:
                raise Stop("what the fetch job handed on cannot be read") from e
            left: list[str] = []
            plan = make_plan(root, git_head(root), wanted, files, env, left)
            todo = bool(plan["add"] or plan["remove"] or plan["refuse"] or plan["forget"])
            text = json.dumps(plan, separators=(",", ":"), ensure_ascii=True)
            note = plan_summary(plan) + (f", {len(left)} left for the next run" if left else "")
            write_outputs({"todo": "yes" if todo else "no", "note": note,
                           **{f"plan{i + 1}": c for i, c in enumerate(chunks(text, PLAN_CHUNKS, "the plan"))}})
            print(note)
            for r in plan["refuse"]:
                print(f"refused: {label(key_of(r))} — {r['code']}")
        else:
            text = joined(env, "PLAN", PLAN_CHUNKS)
            if not text or len(text) > CHUNK * PLAN_CHUNKS:
                raise Stop("there is no plan, or one larger than a plan can be")
            try:
                plan = json.loads(text)
            except (ValueError, RecursionError) as e:
                raise Stop("the plan is not JSON") from e
            wanted = parse_wanted(joined(env, "WANTED", WANTED_CHUNKS))   # the fetch job's list, not the check job's word for it
            done = apply_plan(root, plan, git_head(root), time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), wanted, env)
            words = {"+": "+", "-": "-", "~": "~", "x": "refused "}
            title = "Pack uploads: " + (", ".join(words[line[0]] + line[2:] for line in done["lines"][:6]) or "the list")
            if len(done["lines"]) > 6:
                title += f" and {len(done['lines']) - 6} more"
            write_outputs({"pack": "yes" if done["pack"] else "no", "anything": "yes" if done["anything"] else "no",
                           "title": title[:200]})
            print("\n".join(done["lines"]) or "nothing to write")
    except Stop as e:
        print(f"STOP: {e}", file=sys.stderr)
        try:
            write_outputs({"stop": str(e).replace("\n", " ").encode("ascii", "replace").decode()[:300]})
        except Stop:
            pass
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

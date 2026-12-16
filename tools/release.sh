#!/usr/bin/env bash
# tools/release.sh — make the pack's release for the commit that is checked out.
#
# Run by the workflow (.github/workflows/release-zip.yml), never by hand on a PC: it
# needs the workflow's token (GH_TOKEN) and its variables.
#
# One release per commit, under a tag of its own:
#     pack-<UTC date of the commit, YYYYMMDD>-<the commit id's first seven digits>
# with one asset, project.zip. The tag follows from the commit alone, so a second run
# for the same commit finds its release and does nothing. Nothing is ever uploaded to a
# release that exists: an address, once handed to a server, serves the same bytes for
# good. The release is marked "latest" — that is what the job on the server and the
# website ask for (releases/latest) —, and the old release with the tag `latest` is
# not touched here at all.
#
# The zip holds what a pack is and nothing else: assets/, pack.mcmeta, pack.png — as
# git has them in this commit (git archive: the same commit always gives the same
# bytes, so the same sha1). No .DS_Store, no ._ files, nothing from __MACOSX.
#
# Before anything is released: pack.mcmeta and every .json and .mcmeta file under
# assets/ must parse. A release reaches the servers without a hand step; a file a
# client cannot read should stop here.

set -euo pipefail

REPO="${GITHUB_REPOSITORY:?GITHUB_REPOSITORY is not set — this script is run by the workflow}"
: "${GH_TOKEN:?GH_TOKEN is not set — this script is run by the workflow}"
if [ "${GITHUB_REF:-}" != "refs/heads/main" ]; then
    echo "ERROR: releases are made from main only, this run is for '${GITHUB_REF:-}'" >&2
    exit 1
fi

COMMIT="$(git rev-parse HEAD)"
DAY="$(TZ=UTC git show -s --format=%cd --date=format-local:%Y%m%d HEAD)"
TAG="pack-${DAY}-${COMMIT:0:7}"
if ! [[ "$TAG" =~ ^pack-[0-9]{8}-[0-9a-f]{7}$ ]]; then
    echo "ERROR: could not form the tag (got '$TAG')" >&2
    exit 1
fi

# ---- 1. No second release for a commit that has one -----------------------------------
# The list must be readable: if GitHub cannot be asked the run fails here, it does not
# guess. (And `gh release create` below refuses a tag that has a release.)
TAGS="$(gh api --paginate "repos/$REPO/releases" --jq '.[].tag_name')"
if grep -qxF -- "$TAG" <<<"$TAGS"; then
    echo "release $TAG exists already — nothing to do"
    exit 0
fi

# ---- 2. Every JSON file of the pack parses --------------------------------------------
git ls-files -z -- pack.mcmeta assets | python3 -c '
import json, sys
bad = 0
names = [n for n in sys.stdin.buffer.read().decode("utf-8").split("\0") if n]
for name in names:
    if not (name == "pack.mcmeta" or name.endswith((".json", ".mcmeta"))):
        continue
    try:
        with open(name, "rb") as f:
            value = json.loads(f.read().decode("utf-8"))
        if name == "pack.mcmeta" and not (isinstance(value, dict) and isinstance(value.get("pack"), dict)):
            raise ValueError("no pack section")
    except (OSError, ValueError, UnicodeDecodeError) as e:
        print(f"ERROR: {name}: {e}", file=sys.stderr)
        bad += 1
if "pack.mcmeta" not in names:
    print("ERROR: there is no pack.mcmeta", file=sys.stderr)
    bad += 1
sys.exit(1 if bad else 0)
'

# ---- 3. The zip, from the allow-list ---------------------------------------------------
rm -f project.zip
git archive --format=zip --output=project.zip HEAD -- \
    assets pack.mcmeta pack.png \
    ':(exclude,glob)**/.DS_Store' ':(exclude,glob)**/._*'
# What is in it, checked once more from the zip itself.
NAMES="$(unzip -Z1 project.zip)"
if grep -vE '^(assets/|pack\.mcmeta$|pack\.png$)' <<<"$NAMES" | grep -q . \
        || grep -qE '(^|/)(\.DS_Store|\._[^/]*)$|(^|/)__MACOSX(/|$)' <<<"$NAMES" \
        || ! grep -qx 'pack.mcmeta' <<<"$NAMES"; then
    echo "ERROR: project.zip does not hold exactly assets/, pack.mcmeta and pack.png" >&2
    exit 1
fi
SHA1="$(sha1sum project.zip | cut -d' ' -f1)"

# ---- 4. The release ---------------------------------------------------------------------
gh release create "$TAG" project.zip --repo "$REPO" --target "$COMMIT" \
    --title "$TAG" --notes "resource-pack-sha1=$SHA1" --latest
echo "released $TAG — project.zip, sha1 $SHA1"

#!/usr/bin/env bash
# export-probe.sh — ask the website's export with the pack's service token, and say who
# answered: the site itself, or something in front of it (Cloudflare's edge, the tunnel).
# Run by .github/workflows/export-probe.yml, by hand, from main.
#
# It prints, per request, the HTTP status and one yes/no — never a header and never a
# body: this repository's logs are open to every GitHub user, and an answer's headers can
# carry a login token. The Client ID and the Client Secret come from the environment
# (CF_ACCESS_CLIENT_ID, CF_ACCESS_CLIENT_SECRET) and reach curl on its standard input, as
# two lines of a config file; they stand on no command line.
#
# It decides nothing and changes nothing: what the answers should be depends on how far
# the way in is built, and the reader of the log compares them with the docs' table.
set -euo pipefail

BASE="${EXPORT_BASE:-https://kermitcraft.org}"
ID="${CF_ACCESS_CLIENT_ID:-}"
SECRET="${CF_ACCESS_CLIENT_SECRET:-}"

# The site's own answers: its refusal of a token that belongs to another Access
# application (all it can say before it knows the export), and, once the export is
# built, the list and its own "not found". The list in both spellings a JSON writer
# may give it: with and without a blank after the colon.
SITE_REFUSAL='the Access token was issued for another application'
SITE_LIST='"format":1'
SITE_LIST_SPACED='"format": 1'
SITE_EXPORT_404='no such export file'

if [ -z "$ID" ] || [ -z "$SECRET" ]; then
    echo "not configured: CF_ACCESS_CLIENT_ID or CF_ACCESS_CLIENT_SECRET is empty"
    exit 2
fi
# Each value must be able to stand between the quotes of a curl config line.
case "$ID$SECRET" in
    *[!A-Za-z0-9._-]*) echo "not usable: the Client ID or Secret holds a character outside A-Z a-z 0-9 . _ -"; exit 2 ;;
esac

BODY="$(mktemp)"
trap 'rm -f "$BODY"' EXIT

ask() {  # ask <what it is> <address> <token: yes|no>
    local code site=no
    : > "$BODY"
    if [ "$3" = yes ]; then
        code="$(printf 'header = "CF-Access-Client-Id: %s"\nheader = "CF-Access-Client-Secret: %s"\n' "$ID" "$SECRET" \
                | curl -sS -m 30 --max-filesize 1048576 -o "$BODY" -w '%{http_code}' -K - "$2" 2>/dev/null)" || code="none"
    else
        code="$(curl -sS -m 30 --max-filesize 1048576 -o "$BODY" -w '%{http_code}' "$2" 2>/dev/null </dev/null)" || code="none"
    fi
    if grep -q -F -e "$SITE_REFUSAL" -e "$SITE_LIST" -e "$SITE_LIST_SPACED" -e "$SITE_EXPORT_404" "$BODY"; then site=yes; fi
    echo "$1: HTTP $code — the site's own answer: $site"
}

ZEROS="0000000000000000000000000000000000000000000000000000000000000000"
ask "the list, with the token      " "$BASE/export/pack/v1/wanted"       yes
ask "a file, with the token        " "$BASE/export/pack/v1/file-$ZEROS"  yes
ask "the start page, with the token" "$BASE/"                           yes
ask "the list, without a token     " "$BASE/export/pack/v1/wanted"       no

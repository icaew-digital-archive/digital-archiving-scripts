#!/usr/bin/env bash
# Deploy set_security_tag_from_access.py to a droplet and run it weekly with cron.
#
# Usage: ./deploy_security_tags.sh user@droplet-ip ["cron schedule"] ["folder refs to exclude"]
#   default schedule: Sundays at 02:00 (droplet's timezone, usually UTC)
#   default exclusion: the Admin folder (871eb1fb-e562-4c68-95fa-a04228ba74d0)
#
# Each run covers the whole archive (assets and folders), applies tag changes,
# and leaves anything with a missing or unrecognised icaew:Access unchanged,
# listing it in security_tag_not_set_<timestamp>.csv, which security_tags_emailer.py
# then emails. Safe to re-run after any change.
#
# Email settings live only on the droplet, in ~/security-tags/email.env
# (EMAIL_FROM, EMAIL_TO, optional EMAIL_CC and GMAIL_TOKEN; see security_tags_emailer.py).
set -euo pipefail

HOST="${1:?usage: ./deploy_security_tags.sh user@host [\"cron schedule\"] [\"exclude refs\"]}"
SCHEDULE="${2:-0 2 * * 0}"
EXCLUDE="${3:-871eb1fb-e562-4c68-95fa-a04228ba74d0}"
DIR='security-tags'
HERE="$(cd "$(dirname "$0")" && pwd)"

[ -f "$HERE/.env" ] || { echo "No .env next to this script (Preservica credentials)"; exit 1; }

ssh "$HOST" "mkdir -p ~/$DIR && chmod 700 ~/$DIR"
scp "$HERE/set_security_tag_from_access.py" "$HERE/security_tags_emailer.py" "$HOST:$DIR/"
scp "$HERE/.env" "$HOST:$DIR/.env"

# ssh joins args into one remote command string, so quote them for the remote shell
ssh "$HOST" bash -s -- "$(printf %q "$SCHEDULE")" "$(printf %q "$EXCLUDE")" "$DIR" <<'REMOTE'
set -euo pipefail
SCHEDULE="$1"; EXCLUDE="$2"; DIR="$3"
cd ~/"$DIR"
chmod 600 .env

# Use a venv so we don't touch system Python (Ubuntu blocks pip install system-wide)
if [ ! -x venv/bin/python ]; then
    if ! python3 -m venv venv 2>/dev/null; then
        sudo apt-get update -qq && sudo apt-get install -y -qq python3-venv
        python3 -m venv venv
    fi
fi
venv/bin/pip install -q --upgrade pip
venv/bin/pip install -q --upgrade pyPreservica python-dotenv

# flock -n: if last week's run is somehow still going, skip rather than run twice
CMD="cd $HOME/$DIR && flock -n $HOME/$DIR/.run.lock $HOME/$DIR/venv/bin/python security_tags_emailer.py --preservica-folder-ref root --entity-type both --exclude-folders $EXCLUDE --yes >> $HOME/$DIR/cron.log 2>&1"
LINE="$SCHEDULE $CMD # security-tags"
# Install/replace the cron entry (tagged so re-running deploy doesn't duplicate it)
( crontab -l 2>/dev/null | grep -v '# security-tags$' || true; echo "$LINE" ) | crontab -
echo "Installed cron entry:"; crontab -l | grep '# security-tags$'
if [ ! -f email.env ]; then
    echo "WARNING: ~/$DIR/email.env not found: create it (EMAIL_FROM, EMAIL_TO) or no report will be emailed"
else
    chmod 600 email.env
fi
REMOTE

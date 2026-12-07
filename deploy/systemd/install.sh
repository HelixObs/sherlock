#!/usr/bin/env bash
# Install or upgrade Sherlock as a systemd service, from this checkout.
#
#   git checkout <commit>                       # the version to run
#   sudo deploy/systemd/install.sh <site>       # the folder name under deploy/sites/
#
# Builds a fresh virtualenv in /opt/sherlock, copies the site's settings and
# notes to /etc/sherlock, installs the unit and restarts the service. The
# previous virtualenv is kept as /opt/sherlock/venv.previous for rollback.
set -euo pipefail

SITE=${1:?usage: install.sh <site>}
REPO=$(cd "$(dirname "$0")/../.." && pwd)
SITE_DIR=$REPO/deploy/sites/$SITE
PREFIX=/opt/sherlock
CONF=/etc/sherlock
PYTHON=${PYTHON:-python3}

die() { echo "install.sh: $*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run as root (sudo)"
[ -f "$SITE_DIR/site.env" ] || die "no site settings at $SITE_DIR/site.env"
"$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 11))' \
  || die "$PYTHON is older than 3.11; set PYTHON=/path/to/python3.11+"
command -v sqlite3 >/dev/null || echo "install.sh: note: the sqlite3 CLI is not installed; you'll want it to read the audit log"

echo "==> building virtualenv"
install -d -m 0755 "$PREFIX"
rm -rf "$PREFIX/venv.new"
"$PYTHON" -m venv "$PREFIX/venv.new"
"$PREFIX/venv.new/bin/pip" install --quiet --upgrade pip
"$PREFIX/venv.new/bin/pip" install --quiet "$REPO"
if [ -d "$PREFIX/venv" ]; then
  rm -rf "$PREFIX/venv.previous"
  mv "$PREFIX/venv" "$PREFIX/venv.previous"
fi
mv "$PREFIX/venv.new" "$PREFIX/venv"
git -C "$REPO" rev-parse HEAD > "$PREFIX/VERSION" 2>/dev/null || echo unknown > "$PREFIX/VERSION"

echo "==> site settings for $SITE"
install -d -m 0755 "$CONF"
install -m 0644 "$SITE_DIR/site.env" "$CONF/site.env"
for f in site.md team-graphs.txt; do
  if [ -f "$SITE_DIR/$f" ]; then
    install -m 0644 "$SITE_DIR/$f" "$CONF/$f"
  else
    rm -f "$CONF/$f"
  fi
done
install -d -m 0700 "$CONF/github-tokens"
if [ ! -f "$CONF/secrets.env" ]; then
  install -m 0600 "$REPO/deploy/compose/secrets.env.example" "$CONF/secrets.env"
  echo "install.sh: created $CONF/secrets.env from the template. Fill it in, then: systemctl restart sherlock"
fi

echo "==> systemd unit"
install -m 0644 "$REPO/deploy/systemd/sherlock.service" /etc/systemd/system/sherlock.service
systemctl daemon-reload
systemctl enable --quiet sherlock
systemctl restart sherlock

echo "==> installed $(cat "$PREFIX/VERSION"); status: systemctl status sherlock"

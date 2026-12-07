# Sherlock on a single machine with systemd

Sherlock runs as one systemd service from a Python virtualenv. No
containers, no inbound ports: Slack is an outbound Socket Mode connection,
and the HTTP API and metrics listen on localhost only.

## What you need

- Linux with systemd, Python 3.11 or newer, `git`, and the `sqlite3` CLI.
- Outbound HTTPS to the Claude API, GitHub, Slack and the site's graph URLs.
- A small machine is plenty: Sherlock idles at a few millicores and about
  150 MB of memory. 2 vCPUs, 2–4 GB RAM and 20 GB of disk is generous.

## Install

```bash
git clone git@github.com:HelixObs/sherlock.git && cd sherlock
git checkout <commit>                        # the version to run
sudo deploy/systemd/install.sh <site>        # the folder name under deploy/sites/
sudoedit /etc/sherlock/secrets.env           # first install only
sudo systemctl restart sherlock
```

`install.sh` builds `/opt/sherlock/venv`, copies the site's `site.env` and
`site.md` and `team-graphs.txt` to `/etc/sherlock/`, installs `sherlock.service` and restarts it.

| Path | What |
|---|---|
| `/opt/sherlock/venv` | The installed version (`/opt/sherlock/VERSION` holds its commit) |
| `/opt/sherlock/venv.previous` | The version before, for rollback |
| `/etc/sherlock/site.env`, `site.md`, `team-graphs.txt` | Site settings, notes and team graphs, from `deploy/sites/<site>/` |
| `/etc/sherlock/secrets.env` | API keys and Slack tokens, mode 0600. Created once, never overwritten |
| `/etc/sherlock/github-tokens/` | One file per GitHub owner holding its token, mode 0700. Read at start: `systemctl restart sherlock` after adding one |
| `/var/lib/sherlock/` | `sherlock.db` (conversations and audit log) and the KB cache |

## Upgrade, roll back, change settings

- **Upgrade:** `git fetch && git checkout <new commit> && sudo deploy/systemd/install.sh <site>`.
- **Roll back:** the same with the previous commit. For an immediate
  rollback without rebuilding:
  `sudo mv /opt/sherlock/venv /opt/sherlock/venv.bad && sudo mv /opt/sherlock/venv.previous /opt/sherlock/venv && sudo systemctl restart sherlock`.
- **Site settings or notes:** edit them in `deploy/sites/<site>/` and re-run
  `install.sh`, or edit `/etc/sherlock/` directly and
  `sudo systemctl restart sherlock` (the next `install.sh` overwrites them).

## Check on it

```bash
systemctl status sherlock
journalctl -u sherlock -f
curl -s localhost:8082/health        # {"status": "ok", "slack": "connected"}
sudo sqlite3 -header /var/lib/sherlock/sherlock.db \
  "SELECT ts, operator_name, channel, round(cost_usd, 4) AS cost, question FROM audit ORDER BY ts DESC LIMIT 20"
```

The service runs as a dynamic system user with a read-only view of the
system: it can write only to `/var/lib/sherlock`.

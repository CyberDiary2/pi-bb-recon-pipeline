# Always-On Bug-Bounty Recon Pipeline on a Raspberry Pi 4 + LAN Dashboard

*A complete build guide: Raspberry Pi OS, the existing CT monitor, SQLite state, passive + active enrichment, Cisco Umbrella subdomains, diff alerts, Nuclei CVE/finding search, a local-network Flask dashboard, backups, timers, and an optional Kali Linux setup.*

> **Who executes what:** Every command here is for you to run. I have only written the guide and the companion source tree. Commands marked **“on the Pi”** run in an SSH shell on the Raspberry Pi; commands marked **“on your laptop”** run on your existing machine. Replace `drew` with your actual Pi username and `bbrecon-pi.local` with your Pi's hostname or IP.

---

## 0. The short answer: which OS should the Pi 4 run?

**Use Raspberry Pi OS Lite (64-bit, Trixie) for this build.** It is the better default for an always-on recon server:

- It is the official, supported Pi OS, so networking, USB SSD boot, Wi-Fi/Ethernet and firmware behave predictably.
- It has no desktop overhead on a 4 GB Pi 4, leaving RAM for SQLite, `httpx`, `nuclei` and the dashboard.
- Debian packages provide `python3-flask`, `python3-waitress`, `python3-dnspython`, `python3-tldextract` and `sqlite3` directly with `apt`.
- Every recon tool we need is a Go binary or a small Python script. You do not need Kali's metapackages for this pipeline.

**When to choose Kali instead:** if this Pi is also your general offensive-security lab machine and you want Kali's desktop/toolset. Kali works on the Pi 4 (there is an arm64 Raspberry Pi 4 image), but it is rolling-release, heavier by default, and has default credentials you must change immediately. Section 16 covers a full Kali install and the small changes this build needs. Either way, the pipeline files and commands are the same.

**Hardware recommendation:**

| Item | Recommendation |
|---|---|
| Pi | Raspberry Pi 4 Model B, **4 GB minimum, 8 GB preferred** |
| Storage | 64 GB+ **USB 3 SSD** (or good A2 microSD for a small pilot) |
| Network | Ethernet cable; Wi-Fi is fine for passive work but wired is more reliable |
| Cooling | Fan case or heatsink; `nuclei` + `httpx` will load the CPU |
| Power | Official 5 V/3 A USB-C supply; a small UPS is nice for clean shutdowns |
| Access | SSH key login; enable `linger` so user services survive logout |

**Safety and scope rule for the whole build:** passive CT monitoring is fine for every program already in your CT monitor, but **active probes (`httpx`, `nuclei`, `subfinder` against active apexes, Umbrella queries) are only run for shortlisted programs you mark active**. Before activating a program, read its policy, check for out-of-scope assets, and add out-of-scope domain suffixes to `~/bbrecon/config/excludes.txt`. The pipeline is not a substitute for reading program rules.

---

## 1. What you are building

You already have:

```
gungnir (CT firehose, filtered by roots.txt)
    -> notify.py (live-probes hosts, posts to Discord)
    -> ~/bugbounty/gungnir/domains/domains-*.txt and .pending-*.txt
```

This build keeps that discovery front-end untouched and adds a second consumer of its output files:

```
CT monitor output files ──┐
subfinder (passive, active programs only) ──┤
Cisco Umbrella Investigate /subdomains ─────┼──> ~/bbrecon/data/recon.db (SQLite, WAL)
                                             │         │
                                             │         ├── Flask + waitress dashboard on :8080
                                             │         ├── diff/alert engine -> Discord or ntfy
                                             │         ├── Nuclei findings (CVE / template IDs)
                                             │         └── daily Markdown digest + backups
                                             └── systemd user timers on the Pi 4
```

### Pipeline commands

| Command | What it does | Active probing? |
|---|---|---|
| `sync-programs` | Imports `~/bugbounty/ct-monitor/programs.json` into `programs` + `program_scopes` | No |
| `set-active <name/url>` | Marks a shortlist of programs active; activating requeues their assets | No |
| `ingest-ct` | Tails `domains-*.txt` and `.pending-*.txt` from `~/bugbounty/gungnir/domains/` into SQLite | No |
| `umbrella` | Fetches subdomains from Cisco Umbrella Investigate for active-program apexes | API only |
| `passive` | Runs `subfinder` against active-program apexes | Passive sources |
| `enrich` | DNS records + `httpx` HTTP/TLS/tech snapshot; records changes as events | Yes (HTTP to scoped hosts) |
| `nuclei` | Runs a rate-limited, tag-curated `nuclei` scan on live active-program assets | Yes (templates) |
| `notify` | Sends un-notified events to Discord webhook and/or ntfy | No |
| `digest` | Writes `reports/digest-YYYY-MM-DD.md`; `--send` posts a summary | No |
| `stats` | Prints database counts | No |

### Services installed

| Unit | Schedule (local Pi time) | Purpose |
|---|---|---|
| `recon-sync.timer` | daily 04:30 ± 10 min | Refresh program/scope registry after CT monitor refresh |
| `recon-ingest.timer` | every 10 min + 90 s after boot | Ingest new CT files |
| `recon-enrich.timer` | every 30 min + 4 min after boot | Resolve/probe up to 25 queued/stale active assets |
| `recon-passive.timer` | daily 05:15 ± 20 min | `subfinder` on active apexes |
| `recon-umbrella.timer` | daily 05:45 ± 20 min | Umbrella subdomain fetch (skips if no token) |
| `recon-nuclei.timer` | 02:20, 08:20, 14:20, 20:20 ± 10 min | Nuclei scan up to 50 live assets |
| `recon-notify.timer` | every 5 min | Discord/ntfy delivery for events ≥ low |
| `recon-digest.timer` | daily 08:00 ± 5 min | Daily digest + summary notification |
| `recon-backup.timer` | daily 03:30 ± 10 min | SQLite online backup + retention cleanup |
| `recon-dashboard.service` | always running | Waitress dashboard on `0.0.0.0:8080` |

A companion source tree with every file in this guide is saved at:

```
~/pi-bb-recon-pipeline/
```

You can `rsync` that tree to the Pi (fast path), run the interactive bootstrap script, or create the files by hand from Appendix A. The guide uses `~/bbrecon` as the project directory on the Pi. The companion tree now also contains `bootstrap.sh`, and the same self-contained script is saved at `~/pi-bb-recon-bootstrap.sh`.

---

## 1.1 Quick path: interactive bootstrap script

If you would rather not copy/paste every section, run the interactive bootstrap. It is self-contained (the pipeline, dashboard, systemd units, and ct-monitor scripts + a `programs.json`/`roots.txt` snapshot are embedded) and idempotent:

- **Saved at:** `~/pi-bb-recon-bootstrap.sh` (standalone) and `~/pi-bb-recon-pipeline/bootstrap.sh` (same file inside the companion tree)
- **Run as:** your normal login user (`drew`), **not** with `sudo`; it calls `sudo` only for apt, Go extraction, `loginctl enable-linger`, and UFW
- **Builds:** OS packages, Go + gungnir/subfinder/dnsx/httpx/nuclei (optional naabu), existing `ct-monitor` + units + scope snapshot (clones `bounty-targets-data` when absent and rebuilds `roots.txt`/`programs.json`), BBRecon pipeline + dashboard, `config/env` + excludes, SQLite init + `sync-programs`, optional program activation, systemd timers + dashboard, optional UFW LAN-only rule, and smoke checks

### Copy and run

```bash
# on your laptop
scp ~/pi-bb-recon-bootstrap.sh drew@bbrecon-pi.local:~/bootstrap.sh

# on the Pi
chmod +x ~/bootstrap.sh
./bootstrap.sh --dry-run     # preview every action; makes no changes
./bootstrap.sh               # interactive menu (recommended first run)
```

Run long Go builds inside `tmux` or `screen` so an SSH disconnect does not interrupt them.

### Interactive choices

With no `--profile` on a TTY, the script shows a 10-item menu:

1. Install/update OS packages with apt
2. Install/update Go + recon tools
3. Set up existing `ct-monitor`
4. Deploy BBRecon pipeline + dashboard files to `~/bbrecon`
5. Configure secrets, excludes and dashboard login
6. Initialize SQLite and sync programs
7. Activate a program now
8. Install and start systemd user services/timers + dashboard
9. Configure UFW firewall to allow the dashboard only from your LAN
10. Run smoke tests

It then prompts (hidden input for secrets) for the ct-monitor Discord webhooks (paid/VDP), BBRecon Discord webhook, ntfy URL, optional Umbrella token, Nuclei tag filter, dashboard Basic Auth user/password (blank generates a random password and prints it once), extra out-of-scope suffixes, an optional program activation substring, the LAN CIDR for UFW (auto-detected default), and whether to run one active `enrich` smoke pass (default **No**). Leave a secret blank to keep an existing value; type `-` to clear it (for the dashboard password, `-` rotates to a new random password).

### Non-interactive examples

```bash
# Full build, accepting safe defaults; dashboard password is generated and printed once.
# (UFW is skipped in non-interactive mode unless you pass --firewall-subnet.)
./bootstrap.sh --profile full --yes --firewall-subnet 192.168.1.0/24

# Deploy/config/update only, assuming packages, tools, and ct-monitor already exist
./bootstrap.sh --profile app

# Pick exact components non-interactively and activate one authorized program
./bootstrap.sh --profile full --yes \
  --skip services,firewall \
  --activate "Program Name Substring" \
  --discord-webhook "https://discord.com/api/webhooks/..." \
  --dashboard-user admin --dashboard-pass 'use-a-password-manager'

# Preview any of the above without touching the system
./bootstrap.sh --profile full --yes --dry-run --firewall-subnet 192.168.1.0/24
```

Useful flags (see `./bootstrap.sh --help` for the full list):

| Flag | Effect |
|---|---|
| `--profile ask\|full\|app\|custom` | Interactive menu (default on TTY), full build, app-only, or custom menu |
| `--dry-run` | Print every command/file change without making any change |
| `-y`, `--yes` | Non-interactive safe defaults (auto-generates dashboard auth if none exists) |
| `--skip apt,go,tools,ctmon,bbrecon,config,db,activate,services,firewall,smoke` | Turn off specific steps after profile/menu selection |
| `--activate "substring"` | Run `set-active` after sync (multiple matches warn unless you refine or use the CLI `--all`) |
| `--ct-src DIR` | Copy ct-monitor files from DIR instead of the embedded snapshot |
| `--reinstall-go`, `--reinstall-tools` | Force upgrade/reinstall Go or the Go binaries |
| `--upgrade-pkgs` | Run `apt full-upgrade -y` in the apt step |
| `--naabu` / `--no-naabu` | Install optional naabu (otherwise asked interactively, default No) |
| `--umbrella-token`, `--discord-webhook`, `--ntfy`, `--dashboard-user`, `--dashboard-pass`, `--ct-webhook`, `--ct-vdp-webhook` | Provide secrets without prompts |
| `--nuclei-tags TAGS` | Set `NUCLEI_TAGS` (`all` = all low+ templates) |
| `--extra-excludes "a.example,b.example"` | Append out-of-scope suffixes to `config/excludes.txt` |
| `--firewall-subnet CIDR`, `--firewall-port`, `--ssh-port` | UFW LAN-only rule for the dashboard (also enables UFW handling in `--yes` mode) |
| `--overwrite-ct-webhook`, `--smoke-active` | Replace existing `webhook.env` interactively; run one real `enrich` pass at the end |

> **Secret hygiene:** passing secrets as CLI flags can leave them in shell history and process listings. Interactive hidden prompts are safer. The script preserves existing `config/env` and `ct-monitor/webhook.env` values when you press Enter or omit flags, and keeps both files mode `600`.
>
> **Idempotence:** rerunning the script updates code/units but keeps existing `config/env`, excludes, dashboard credentials, and (unless you choose to replace it) `webhook.env`. Remove `--delete`-style worries: it does not delete your database, backups, reports, or CT domain files.

The manual sections below (2–17) walk through the same build piece by piece if you want to understand or customize each step.

---

## 2. Prepare the Raspberry Pi 4 (Raspberry Pi OS Lite 64-bit)

### 2.1 Flash the OS

On your laptop, install **Raspberry Pi Imager** and choose:

1. **Raspberry Pi Device:** Raspberry Pi 4.
2. **Operating System:** Raspberry Pi OS (other) → **Raspberry Pi OS Lite (64-bit)**. If Trixie is not listed under “other,” choose the latest 64-bit Lite image offered; Bookworm 64-bit Lite works identically for this guide.
3. **Storage:** your USB SSD (recommended) or microSD card. Writing the card/SSD erases it.
4. Click the settings gear / **Edit Settings** before writing:
   - Hostname: `bbrecon-pi`
   - Username: your username (examples below use `drew`)
   - Password: strong password (also add your SSH public key)
   - Wi-Fi + country (skip if using Ethernet)
   - Locale and timezone: set your actual timezone; timers use it
   - Services: **Enable SSH** with public-key authentication

**USB SSD boot note:** Current Raspberry Pi 4 bootloaders support USB mass storage. If the Pi does not boot from the SSD, boot once from an SD card, run `sudo rpi-eeprom-update -a`, reboot, then use `sudo raspi-config` → **Advanced Options → Boot Order → USB Boot**, or simply use a current Raspberry Pi OS image on the SSD. A USB 3 SSD gives much better SQLite/backup endurance than a microSD card.

### 2.2 First boot (on the Pi)

```bash
# on the Pi (from your laptop: ssh drew@bbrecon-pi.local)
sudo apt update && sudo apt full-upgrade -y
sudo apt install -y \
  git curl jq sqlite3 rsync openssl ca-certificates unzip \
  python3 python3-flask python3-waitress python3-dnspython python3-tldextract \
  python3-venv build-essential libpcap-dev ufw

# Set your real timezone. Check available names with: timedatectl list-timezones
# Example:
sudo timedatectl set-timezone America/Chicago
timedatectl

# Verify the tools we will use:
python3 - <<'PY'
import flask, waitress, dns.resolver, tldextract
print("flask", flask.__version__ if hasattr(flask, "__version__") else "ok")
print("waitress/dnspython/tldextract ok")
PY
```

Notes:

- If `python3-tldextract` is unavailable in your apt repo, install it with `sudo apt install python3-pip && python3 -m pip install --break-system-packages tldextract` (or use the venv approach in the Kali section).
- `python3-flask` brings Jinja2 with it.
- Optional Pi 4 power saving: if you use Ethernet only and want less heat/attack surface, add `dtoverlay=disable-wifi` and `dtoverlay=disable-bt` to `/boot/firmware/config.txt` and reboot. Do not disable Wi-Fi before Ethernet SSH works.
- If you want a different hostname, `sudo raspi-config` → System Options → Hostname, then reboot; adjust `bbrecon-pi.local` below.

---

## 3. Install Go and the recon tools

The recon binaries are Go programs. The systemd units in this guide put `%h/go/bin` before `/usr/bin`, because some distros ship a Python `httpx` CLI with a conflicting `-json` option.

### 3.1 Install a current Go toolchain (arm64)

```bash
# on the Pi
uname -m          # should print aarch64
GO_VER=$(curl -fsSL 'https://go.dev/dl/?mode=json' | jq -r '.[0].version')
echo "Latest Go: $GO_VER"     # e.g. go1.25.x
curl -fsSL "https://go.dev/dl/${GO_VER}.linux-arm64.tar.gz" -o /tmp/go.tgz
sudo rm -rf /usr/local/go
sudo tar -C /usr/local -xzf /tmp/go.tgz
rm /tmp/go.tgz

# Make Go and ~/go/bin available in every new login shell:
if ! grep -q '/usr/local/go/bin' ~/.profile; then
  echo 'export PATH=/usr/local/go/bin:$HOME/go/bin:$PATH' >> ~/.profile
fi
export PATH=/usr/local/go/bin:$HOME/go/bin:$PATH
go version
```

If `go.dev/dl/?mode=json` is blocked or returns nothing, download the latest `go*.linux-arm64.tar.gz` from <https://go.dev/dl/> manually and unpack it to `/usr/local/go`. Building the tools on a Pi 4 can take a while and uses RAM; run the `go install` commands one at a time. If the Pi runs out of memory, use a 4 GB+ board, add swap, or download official release binaries for `subfinder`, `dnsx`, `httpx`, `nuclei` from their GitHub releases (arm64) and place them in `~/go/bin`.

### 3.2 Install gungnir + discovery/enrichment tools

```bash
# on the Pi
export PATH=/usr/local/go/bin:$HOME/go/bin:$PATH
mkdir -p ~/go/bin

# Existing CT front-end
go install github.com/g0ldencybersec/gungnir/cmd/gungnir@latest

# Passive discovery + enrichment
go install -v github.com/projectdiscovery/subfinder/v2/cmd/subfinder@latest
go install -v github.com/projectdiscovery/dnsx/cmd/dnsx@latest
go install -v github.com/projectdiscovery/httpx/cmd/httpx@latest
go install -v github.com/projectdiscovery/nuclei/v3/cmd/nuclei@latest

# Optional: port scanner for later (the pipeline does not run it by default)
go install -v github.com/projectdiscovery/naabu/v2/cmd/naabu@latest
```

### 3.3 Verify the tools and download Nuclei templates

```bash
# on the Pi
export PATH=/usr/local/go/bin:$HOME/go/bin:$PATH
which -a httpx
httpx -version | head -3
subfinder -version | head -2
dnsx -version | head -2
nuclei -version | head -3
gungnir -h 2>&1 | head -5

# Fetch official nuclei templates once; pipeline scans use -duc to avoid racing updates
nuclei -update-templates -silent || true
```

**Important:** `which -a httpx` must show `/home/<you>/go/bin/httpx` **first**. If it shows `/usr/bin/httpx`, that is a different Python tool and `pipeline.py` will fail with `No such option: -json` when it runs `httpx`. The systemd units in this guide set `PATH=%h/go/bin:/usr/local/go/bin:...` first, so services are safe; just keep `~/go/bin` before `/usr/bin` in your interactive shell as well.

Optional: configure `subfinder` API keys (`~/.config/subfinder/provider-config.yaml`) for free sources that work better with keys; it also runs without keys using public passive sources. Keep `-rl 10` and don't add aggressive sources.

---

## 4. Put your existing CT monitor on the Pi

If the CT monitor is already running on the Pi, skim this section and make sure `~/bugbounty/gungnir/domains/domains-*.txt` is being written and `programs.json` exists. Otherwise copy it from your laptop.

### 4.1 Copy from laptop to Pi (on your laptop)

```bash
# on your laptop — replace drew/bbrecon-pi.local with your Pi user/hostname
rsync -av --exclude '__pycache__' \
  ~/bugbounty/ct-monitor/ drew@bbrecon-pi.local:~/bugbounty/ct-monitor/
rsync -av --exclude '.git' \
  ~/bugbounty/bounty-targets-data/ drew@bbrecon-pi.local:~/bugbounty/bounty-targets-data/
rsync -av ~/.config/systemd/user/ct-monitor* \
  drew@bbrecon-pi.local:~/.config/systemd/user/

# Optional: copy historical CT output so the new database can backfill it
rsync -av ~/bugbounty/gungnir/domains/ \
  drew@bbrecon-pi.local:~/bugbounty/gungnir/domains/
```

If `~/bugbounty/bounty-targets-data` does not exist, clone it on the Pi instead:

```bash
# on the Pi
mkdir -p ~/bugbounty
git clone https://github.com/arkadiyt/bounty-targets-data.git ~/bugbounty/bounty-targets-data
```

### 4.2 Configure and start the CT monitor on the Pi

```bash
# on the Pi
mkdir -p ~/bugbounty/gungnir/domains ~/.config/systemd/user
cd ~/bugbounty/ct-monitor
chmod +x *.sh *.py

# Recreate the Discord webhook file ONLY if it wasn't copied with the directory.
# Replace the examples with your real webhook URLs, then: chmod 600 webhook.env
if [ ! -f webhook.env ]; then
  cat > webhook.env <<'EOF'
DISCORD_WEBHOOK="https://discord.com/api/webhooks/REPLACE_ME"
DISCORD_WEBHOOK_VDP="https://discord.com/api/webhooks/REPLACE_ME_TOO"
EOF
fi
chmod 600 webhook.env

# Build roots.txt + programs.json from bounty-targets-data
python3 build_roots.py
wc -l roots.txt
python3 -c 'import json,os; d=json.load(open("programs.json")); print("apex keys:", len(d))'

# User services survive logout only if lingering is enabled:
sudo loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable --now \
  ct-monitor.service ct-monitor-refresh.timer ct-monitor-domains.timer
systemctl --user status ct-monitor.service --no-pager
systemctl --user list-timers 'ct-monitor*' --no-pager
```

Check that the CT monitor is producing files:

```bash
# on the Pi
journalctl --user -u ct-monitor.service -n 40 --no-pager
ls -la ~/bugbounty/gungnir/domains/ | tail -10
# If there are only pending files and you don't want to wait for 00:00/12:00:
~/bugbounty/ct-monitor/rotate_domains.sh
ls -la ~/bugbounty/gungnir/domains/ | tail -10
```

The new pipeline reads both `domains-*.txt` and `.pending-*.txt`, so it works whether or not rotation has happened yet. Existing `notify.py` continues posting live CT hits to Discord as before.

---

## 5. Project layout on the Pi

Create this structure. The next section copies it from the companion tree; Appendix A has every file if you prefer to create them manually.

```
~/bbrecon/
├── bbrecon/
│   ├── __init__.py
│   ├── schema.sql
│   └── pipeline.py
├── dashboard/
│   ├── __init__.py
│   ├── app.py
│   ├── static/style.css
│   └── templates/
│       ├── base.html
│       ├── overview.html
│       ├── programs.html
│       ├── program_detail.html
│       ├── search.html
│       ├── subdomains.html
│       ├── findings.html
│       ├── asset_detail.html
│       ├── events.html
│       ├── _event_table.html
│       ├── _pagination.html
│       └── error.html
├── config/
│   ├── env              # secrets/settings, chmod 600
│   └── excludes.txt     # out-of-scope suffixes
├── scripts/
│   └── backup.sh
├── systemd/
│   └── recon-*.service, recon-*.timer
├── data/
│   └── recon.db         # created by init-db
├── reports/             # daily digests
└── backups/             # compressed SQLite backups
```

The DB schema is deliberately simple but relational:

- `programs` + `program_scopes` — imported from `programs.json`; only `programs.active = 1` are probed.
- `assets` — one row per hostname, with HTTP/TLS/tech fields on the latest snapshot.
- `asset_programs` — which programs an asset belongs to (a host can map to multiple programs/programs can share an apex).
- `asset_sources` — where a host was seen (`ct`, `subfinder`, `umbrella`), first/last seen.
- `umbrella_meta` — Umbrella `firstSeen` and `securityCategories`.
- `dns_records`, `http_snapshots`, `ports` — history/state.
- `findings` — Nuclei matches with `template_id`, `cve_id`, severity, matched-at.
- `events` — diff/alert stream; `notified_at` marks delivered alerts.
- `ingest_state` — byte offsets per CT file so `ingest-ct` is incremental.
- `runs` — every pipeline run, status and JSON stats for troubleshooting.

---

## 6. Configure secrets, excludes and dashboard login

### 6.1 Fast path: copy the companion tree to the Pi

*If you ran `bootstrap.sh` with the deploy/config steps enabled, the work in Sections 5–8 is already done; this subsection and the manual commands below are for the manual path or for customizing files.*

On your laptop (the companion tree was saved at `~/pi-bb-recon-pipeline`):

```bash
# on your laptop
rsync -av --delete ~/pi-bb-recon-pipeline/ drew@bbrecon-pi.local:~/bbrecon-src/
```

On the Pi, install the tree into `~/bbrecon` and seed config:

```bash
# on the Pi
mkdir -p ~/bbrecon/{config,data,reports,backups}
cp -a ~/bbrecon-src/src/bbrecon ~/bbrecon/bbrecon
cp -a ~/bbrecon-src/src/dashboard ~/bbrecon/dashboard
cp -a ~/bbrecon-src/scripts ~/bbrecon/scripts
cp -a ~/bbrecon-src/systemd ~/bbrecon/systemd
chmod +x ~/bbrecon/scripts/backup.sh
cp ~/bbrecon-src/config/env.example ~/bbrecon/config/env
cp ~/bbrecon-src/config/excludes.txt.example ~/bbrecon/config/excludes.txt
chmod 600 ~/bbrecon/config/env
find ~/bbrecon -type d -name '__pycache__' -prune -exec rm -rf {} +
```

**Manual path:** if you are not copying the companion tree, create the directories and each file from Appendix A in the same layout, then `chmod +x ~/bbrecon/scripts/backup.sh` and `chmod 600 ~/bbrecon/config/env`.

### 6.2 Seed `config/excludes.txt`

Start from your existing CT monitor denylist, then add program-specific out-of-scope domain suffixes:

```bash
# on the Pi
cp ~/bugbounty/ct-monitor/deny_suffixes.txt ~/bbrecon/config/excludes.txt
cat >> ~/bbrecon/config/excludes.txt <<'EOF'

# --- program-specific out-of-scope suffixes (one per line) ---
# Example: an acquisition or subsidiary the program excludes:
# out-of-scope-subsidiary.example
# Do NOT add multi-tenant suffixes like github.io or ddns.net unless
# every tenant under them is out of scope; scope apexes are tenant-level.
EOF
```

How excludes work:

- A host is excluded when it equals a listed suffix or ends with `.<suffix>`.
- Excludes are checked when hosts are ingested from CT, subfinder or Umbrella.
- They are also re-checked when `enrich` and `nuclei` run: any existing asset matching an exclude is changed to `ignored` and will not be probed. (The row stays in the DB; you can restore it later with SQL if you remove the exclude.)
- The scope matcher only accepts hosts whose suffix is an apex in `programs.json` (`jbl.pr` matches `jbl.pr` and `www.jbl.pr`, but not `notjbl.pr`). Private/loopback/link-local/CGNAT resolutions are **not** probed over HTTP; `enrich` skips them and reports `skipped_private`.

### 6.3 Edit `config/env`

```bash
# on the Pi
nano ~/bbrecon/config/env
```

Set at least these values:

```ini
# Alerts: use a NEW Discord webhook for recon alerts, or reuse existing one.
# Leave both blank if you want dashboard-only events.
BBRECON_DISCORD_WEBHOOK=https://discord.com/api/webhooks/...
NTFY_URL=
NOTIFY_DELAY=1.0

# Cisco Umbrella Investigate (optional; leave blank to skip)
UMBRELLA_API_TOKEN=
UMBRELLA_DELAY=1.0
UMBRELLA_PAGE_LIMIT=100
UMBRELLA_MAX_PAGES=20
UMBRELLA_SEARCH=0
UMBRELLA_SEARCH_MAX=2000

# Pi 4 limits (safe defaults)
ENRICH_BATCH=25
ENRICH_RECHECK_HOURS=24
HTTPX_THREADS=10
HTTPX_RATE_LIMIT=20
HTTPX_TIMEOUT=900
SUBFINDER_BIN=subfinder
HTTPX_BIN=httpx
NUCLEI_BIN=nuclei
NUCLEI_BATCH=50
NUCLEI_RESCAN_DAYS=7
NUCLEI_RATE_LIMIT=15
NUCLEI_CONCURRENCY=5
NUCLEI_TIMEOUT=2400
NUCLEI_TAGS=cve,exposure,takeover,config
NUCLEI_EXCLUDE_TAGS=dos,fuzz,intrusive

# Dashboard Basic Auth — set BOTH to enable. Recommended on a LAN.
DASHBOARD_USER=admin
DASHBOARD_PASSWORD=replace-with-a-long-random-password
```

Generate a dashboard password with `openssl rand -base64 24`. The dashboard speaks plain HTTP; HTTP Basic Auth protects casual LAN access but is not encryption. Keep it on your LAN or reach it through SSH tunnel/VPN/TLS reverse proxy. Never port-forward port 8080 from the internet.

- `BBRECON_DISCORD_WEBHOOK`: to reuse the same webhook as the CT monitor, copy the value of `DISCORD_WEBHOOK` from `~/bugbounty/ct-monitor/webhook.env`; a separate webhook/channel is cleaner because BBRecon events are host/enrichment/finding changes, not raw CT hits.
- `NTFY_URL`: optional ntfy topic URL such as `https://ntfy.sh/your-long-random-topic`; works without an account, or point at your self-hosted ntfy.
- `NUCLEI_TAGS`: default curated tags (`cve,exposure,takeover,config`) keep Pi 4 scans bounded. Set `NUCLEI_TAGS=all` if you want all low+ templates (expect long runs), or use `NUCLEI_TEMPLATES=/path/to/templates` to scan explicit template files. Keep `dos,fuzz,intrusive` excluded.
- Tool paths: if you store binaries somewhere other than `~/go/bin`, set `HTTPX_BIN`, `SUBFINDER_BIN`, `NUCLEI_BIN` to absolute paths.

---

## 7. Initialize SQLite, sync scope, and activate a shortlist

```bash
# on the Pi
cd ~/bbrecon
python3 bbrecon/pipeline.py init-db
python3 bbrecon/pipeline.py sync-programs
python3 bbrecon/pipeline.py stats
```

`sync-programs` reads `~/bugbounty/ct-monitor/programs.json` and imports every program/apex. With the current data you should see hundreds of programs and thousands of apex scopes, **all inactive**. Nothing is probed until you activate a program. Re-running it is safe and idempotent; it updates the `paid` flag and adds new scopes/programs.

### 7.1 Find a program

```bash
sqlite3 ~/bbrecon/data/recon.db ".headers on" ".mode column" \
"SELECT p.id, p.name, p.platform, p.url, COUNT(s.apex) AS apexes
 FROM programs p LEFT JOIN program_scopes s ON s.program_id = p.id
 WHERE lower(p.name) LIKE '%example%' OR lower(p.url) LIKE '%example%'
 GROUP BY p.id ORDER BY p.name COLLATE NOCASE;"
```

### 7.2 Activate your shortlist

Start with **one or two programs** you are authorized to test and whose policy allows automated reconnaissance. Use a distinctive substring; if more than one program matches, `set-active` lists the matches and activates nothing until you refine it or add `--all`.

```bash
# Activate exactly one matching program
python3 bbrecon/pipeline.py set-active "Program Name Substring"

# If that prints several matches, refine the string, or use --all to activate all matches:
# python3 bbrecon/pipeline.py set-active "Program Name" --all

# Deactivate
# python3 bbrecon/pipeline.py set-active "Program Name Substring" --off
```

Verify what is active and inspect its apex scopes **before** any active probe:

```bash
sqlite3 ~/bbrecon/data/recon.db ".headers on" ".mode column" \
"SELECT id, name, platform, url FROM programs WHERE active = 1 ORDER BY name;"

sqlite3 ~/bbrecon/data/recon.db ".mode list" \
"SELECT apex FROM program_scopes s
 JOIN programs p ON p.id = s.program_id
 WHERE p.active = 1 ORDER BY apex;"
```

Read the program's policy and compare that apex list against what is in scope. Add any out-of-scope suffix to `~/bbrecon/config/excludes.txt` before continuing. `bounty-targets-data` gives scope assets, **not** complete program rules/exclusions; this manual review is mandatory.

Activating a program automatically moves its existing `passive` assets to `queued` so the next `enrich` run probes them.

---

## 8. First manual smoke run

Run these one at a time so you can see what each step does. The first `enrich` actually sends HTTP requests to hosts belonging to your activated program — make sure Section 7.2 is done.

```bash
# on the Pi
cd ~/bbrecon
python3 bbrecon/pipeline.py ingest-ct
python3 bbrecon/pipeline.py stats
python3 bbrecon/pipeline.py enrich
python3 bbrecon/pipeline.py passive
python3 bbrecon/pipeline.py umbrella      # prints "skipping" if no token; safe
python3 bbrecon/pipeline.py nuclei
python3 bbrecon/pipeline.py notify
python3 bbrecon/pipeline.py digest
python3 bbrecon/pipeline.py stats
```

Expected behavior:

- `ingest-ct` reads new lines from `~/bugbounty/gungnir/domains/domains-*.txt` and `.pending-*.txt`. Hosts under any known program apex are stored; those under an active program become `queued`, others `passive`. Out-of-scope, excluded or invalid hosts are skipped.
- `enrich` takes up to `ENRICH_BATCH=25` queued/stale active assets: resolves A/AAAA/CNAME/MX/NS/TXT, probes HTTP/HTTPS with `httpx -tech-detect -tls-grab`, stores snapshots and creates events (`new_live_host`, `new_resolved_host`, `dns_change`, `http_change`, `host_dead`, `host_came_alive`, etc.). Private-only resolutions are skipped for HTTP.
- `passive` runs `subfinder` against active apexes and adds in-scope hosts as `queued`.
- `umbrella` fetches `GET https://investigate.api.umbrella.com/subdomains/{apex}?limit=100&offsetName=...` for active apexes. See Section 10.
- `nuclei` scans up to `NUCLEI_BATCH=50` live active assets with curated low+ templates, excluding `dos,fuzz,intrusive`, storing new findings and `nuclei_finding` events. CVE IDs come from template classification or the template ID.
- `notify` sends un-notified events with severity ≥ low to Discord/ntfy; without channels configured it just leaves them un-notified for the dashboard.
- `digest` writes `reports/digest-YYYY-MM-DD.md`. `--send` also broadcasts a summary.

Useful checks:

```bash
sqlite3 ~/bbrecon/data/recon.db ".headers on" ".mode column" \
"SELECT status, COUNT(*) AS n FROM assets GROUP BY status ORDER BY n DESC;"

sqlite3 ~/bbrecon/data/recon.db ".headers on" ".mode column" \
"SELECT id, host, status, http_status, substr(COALESCE(http_title,''),1,40) AS title
 FROM assets ORDER BY last_seen DESC LIMIT 20;"

sqlite3 ~/bbrecon/data/recon.db ".headers on" ".mode column" \
"SELECT kind, started_at, finished_at, status, stats FROM runs ORDER BY id DESC LIMIT 10;"
```

Run `ingest-ct` and `enrich` again after the CT monitor produces new files or after you activate another program.

---

## 9. Test the dashboard locally, then expose it on the LAN

### 9.1 Local test first

```bash
# on the Pi
cd ~/bbrecon
# Test client / quick check on localhost only:
python3 -m waitress --listen=127.0.0.1:8080 --threads=4 dashboard.app:app
```

From your laptop you can tunnel it without opening a firewall port:

```bash
# on your laptop
ssh -L 8080:127.0.0.1:8080 drew@bbrecon-pi.local
# then open http://127.0.0.1:8080 in your laptop browser
```

Stop the foreground test with `Ctrl+C` when done.

### 9.2 Install and start the dashboard service on the LAN

```bash
# on the Pi
mkdir -p ~/.config/systemd/user
cp ~/bbrecon/systemd/recon-* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now recon-dashboard.service
systemctl --user status recon-dashboard.service --no-pager
ss -ltnp | grep 8080 || true
```

It listens on `0.0.0.0:8080`. Find the Pi's LAN address and open it from any device on the same LAN:

```bash
# on the Pi
hostname -I
# e.g. 192.168.1.50
```

Open `http://bbrecon-pi.local:8080` or `http://<pi-ip>:8080`. If `.local` doesn't resolve, use the IP (install `avahi-daemon` if needed: `sudo apt install avahi-daemon`).

### 9.3 Firewall the dashboard to your LAN only

Do not expose this dashboard to the internet. Restrict port 8080 with `ufw` to your LAN subnet. First determine your subnet:

```bash
# on the Pi
ip -4 addr show
ip route
# Example LAN: 192.168.1.0/24 — substitute yours below
```

Then:

```bash
# on the Pi
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow OpenSSH
sudo ufw allow from 192.168.1.0/24 to any port 8080 proto tcp
sudo ufw enable
sudo ufw status verbose
```

`sudo ufw enable` may drop your SSH session if you have not allowed OpenSSH; run `sudo ufw allow OpenSSH` first and keep console/physical access available. If you use a different remote-access port, allow that instead. For remote access, prefer Tailscale/WireGuard/SSH tunnel over router port forwarding.

### 9.4 What the dashboard gives you

- **Overview `/`** — counts (active programs, live hosts, findings, distinct CVE IDs, events/24h), severity/source breakdowns, active programs, recent events and pipeline runs.
- **Programs `/programs`** — search programs by **name, platform, URL, scope apex, discovered subdomain, CVE, finding name/template, or technology string**. Examples:
  - `/programs?q=CVE-2024-3400` → programs that have an asset with a matching nuclei finding.
  - `/programs?q=api.example.com` → programs that own that subdomain/apex.
  - `/programs?q=wordpress` → programs with a stored technology or finding mentioning wordpress.
  - `/programs?status=active` → your active shortlist.
- **Program detail `/program/<id>`** — apex scopes, assets, live count, findings, events, and the CLI command to activate it.
- **Subdomains `/subdomains`** — search hosts; filter by status, program, or source (`ct`, `subfinder`, `umbrella`). Columns: HTTP status, title, tech/server, programs, sources, last seen.
- **CVEs / findings `/cves` (also `/findings`)** — search CVE ID/template/name/host, filter severity/program; CVE IDs link to NVD. This is **not a full CVE database**: it lists what nuclei detected on your scoped assets.
- **Asset detail `/asset/<id>`** — HTTP snapshot, TLS/CDN/WAF, resolved IPs, programs, discovery sources, Cisco Umbrella first-seen/categories, DNS records (active/inactive), findings, HTTP history, events.
- **Events `/events`** — filter by severity, type, text, or “unnotified only”; shows alert delivery time.
- **Global search `/search?q=...`** — one box across programs, assets/tech/title, and findings/CVE IDs.
- **`/api/health`** — JSON counts/health (also protected by Basic Auth if enabled).

Honest limitation: program-by-CVE search only knows CVEs that your Nuclei scans detected on assets (or that appear in a template/finding name). It does not index every CVE that might affect a program's stack. That is intentional: findings are evidence-based and tied to an asset/program.

---

## 10. Cisco Umbrella Investigate (optional, reused in subdomain search)

Cisco Umbrella Investigate is an add-on API that can return subdomains observed for a domain, with `firstSeen` and `securityCategories`. It is not a replacement for CT logs or `subfinder`; it is an extra passive source stored with source `umbrella`.

### 10.1 Requirements

- A Cisco Umbrella Investigate API token with permission to call the legacy Investigate API (`https://investigate.api.umbrella.com`). Access depends on your Cisco Umbrella license/trial; many accounts do not have it. **If you have no token, skip this step** — the rest of the pipeline works, and `pipeline.py umbrella` exits cleanly with a “skipping” message.
- Set `UMBRELLA_API_TOKEN=<token>` in `~/bbrecon/config/env`. The code sends `Authorization: Bearer <token>`.

### 10.2 Test the token manually

```bash
# on the Pi — read the token from config/env and test it without printing it
UMBRELLA_API_TOKEN="$(grep -E '^UMBRELLA_API_TOKEN=' ~/bbrecon/config/env | head -1 | cut -d= -f2-)"
curl -sS -H "Authorization: Bearer ${UMBRELLA_API_TOKEN}" \
  "https://investigate.api.umbrella.com/subdomains/example.com?limit=5" | jq .
```

You should get a JSON array like:

```json
[
  {"name": "www.example.com", "firstSeen": 1612088333, "securityCategories": []},
  {"name": "api.example.com", "firstSeen": 1615427410, "securityCategories": ["Cryptomining"]}
]
```

If you get 401/403, the token or license does not permit Investigate; leave the token blank or accept that the `recon-umbrella` run will record an error.

### 10.3 What the pipeline calls

- **Primary endpoint:** `GET /subdomains/{apex}?limit=100&offsetName=<last-name-from-previous-page>`.
  - Default page size in the API is 20; the maximum is 100 (`UMBRELLA_PAGE_LIMIT=100`).
  - The pipeline follows `offsetName` pages up to `UMBRELLA_MAX_PAGES=20` (at most 2,000 returned names per active apex per run) and stops when a page is short, repeats, or yields no fresh names.
  - `UMBRELLA_DELAY=1.0` sleeps between calls to stay politely under any rate limit. HTTP 429 is retried once using `Retry-After`.
  - Results are restricted to names that equal the apex or end with `.apex` and pass the scope/exclude guard.
  - Stored in `assets` with source `umbrella` and in `umbrella_meta`: converted `firstSeen` (epoch seconds or milliseconds → UTC ISO), `securityCategories`.
- **Optional legacy wildcard search:** set `UMBRELLA_SEARCH=1` in `config/env` to also call `GET /search/{regexp}?start=-30days&limit=...&offset=...&includecategory=true` with regexp `.*[.]<escaped-apex>` up to `UMBRELLA_SEARCH_MAX=2000` results per apex. This API is legacy and heavier on quota; it is **off by default**. Leave it off unless you have confirmed your token supports it and you need a 30-day backfill.

### 10.4 Run it and view it

```bash
# on the Pi
cd ~/bbrecon
python3 bbrecon/pipeline.py umbrella
python3 bbrecon/pipeline.py stats
```

In the dashboard:

- `/subdomains?source=umbrella` lists all hosts first seen from Umbrella.
- An asset detail page shows **Cisco Umbrella Investigate** first-seen and security categories.
- Program/subdomain search includes those hosts and their program mappings automatically.

Quota tip: Umbrella calls scale with **number of active apexes × pages**. Start with 1–2 active programs and `UMBRELLA_MAX_PAGES=20` or lower; check `runs.stats` (`api_calls`, `api_items`, `errors`) before enabling the timer broadly. Umbrella-discovered hosts from active programs become `queued` and are picked up by the next `enrich` run.

---

## 11. Install and enable all systemd user timers

Copy the unit files (if you have not already), reload, and enable the timers. Run the dashboard separately as shown earlier.

```bash
# on the Pi
mkdir -p ~/.config/systemd/user
cp ~/bbrecon/systemd/recon-* ~/.config/systemd/user/
systemctl --user daemon-reload

# Dashboard is a long-running service:
systemctl --user enable --now recon-dashboard.service

# All pipeline jobs are timers:
systemctl --user enable --now \
  recon-sync.timer recon-ingest.timer recon-enrich.timer recon-passive.timer \
  recon-umbrella.timer recon-nuclei.timer recon-notify.timer recon-digest.timer \
  recon-backup.timer

# List them:
systemctl --user list-timers 'recon-*' --all --no-pager
```

All `recon-*.service` units are `Type=oneshot`, so their timers run them to completion; they also set generous `TimeoutStartSec` values (short 90-second defaults would otherwise kill long `nuclei`/`subfinder` runs). They run as your user and load `~/bbrecon/config/env`. Enable lingering once so they continue after logout/reboot:

```bash
sudo loginctl enable-linger "$USER"
```

Useful operations:

```bash
# Run a job immediately instead of waiting for its timer:
systemctl --user start recon-sync.service
systemctl --user start recon-ingest.service
systemctl --user start recon-enrich.service
systemctl --user start recon-notify.service

# Watch logs:
journalctl --user -u recon-enrich.service -n 80 --no-pager
journalctl --user -u recon-nuclei.service -n 120 --no-pager
journalctl --user -f -u recon-ingest.service -u recon-enrich.service

# Check the dashboard:
systemctl --user status recon-dashboard.service --no-pager
journalctl --user -u recon-dashboard.service -n 50 --no-pager
```

Schedule behavior to know:

- **04:30 sync** comes after the CT monitor's daily refresh/build, so new programs/scopes are picked up.
- **05:15 passive** and **05:45 umbrella** run in the early morning window, spaced apart.
- **02:20 / 08:20 / 14:20 / 20:20 nuclei** run every 6 hours; **enrich** runs every 30 minutes.
- **03:30 backup** takes an online-consistent SQLite backup and prunes old files.
- Times are local Pi time (`timedatectl`); adjust `OnCalendar=` in the timer files with `systemctl --user edit <timer>` or edit the copies and `daemon-reload` if you prefer a different window.
- Each service reads limits from `config/env`; if you edit env, the next timer run uses the new values (no daemon-reload needed for env changes, only for unit changes).

---

## 12. Backups, retention, restore, and offsite copies

`recon-backup.timer` runs `~/bbrecon/scripts/backup.sh` once a day at 03:30. The script:

1. Uses SQLite's `.backup` command to make an online-consistent copy (safe while WAL writers are active) into `~/bbrecon/backups/`.
2. Gzips it as `recon-YYYYMMDD-HHMMSS.db.gz`.
3. Prunes DB backups older than 14 days.
4. Prunes digest reports older than 90 days.
5. Prunes `~/bbrecon/screenshots/` older than 30 days if you later add screenshots (the pipeline does not capture screenshots by default).

Test a backup immediately:

```bash
# on the Pi
BBRECON_HOME=$HOME/bbrecon bash ~/bbrecon/scripts/backup.sh
ls -lh ~/bbrecon/backups/
```

Copy backups off the Pi regularly (from your laptop, e.g. with cron/launchd or manually):

```bash
# on your laptop
rsync -av drew@bbrecon-pi.local:~/bbrecon/backups/ ~/bbrecon-backups/
```

Restore procedure:

```bash
# on the Pi
systemctl --user stop \
  recon-dashboard.service recon-sync.timer recon-ingest.timer recon-enrich.timer \
  recon-passive.timer recon-umbrella.timer recon-nuclei.timer recon-notify.timer \
  recon-digest.timer recon-backup.timer

cd ~/bbrecon
cp data/recon.db data/recon.db.before-restore.$(date +%Y%m%d-%H%M%S)
gunzip -c backups/recon-YYYYMMDD-HHMMSS.db.gz > data/recon.db.restore
mv data/recon.db.restore data/recon.db
rm -f data/recon.db-wal data/recon.db-shm

# Re-enable/start services
systemctl --user start recon-dashboard.service
systemctl --user start recon-sync.timer recon-ingest.timer recon-enrich.timer \
  recon-passive.timer recon-umbrella.timer recon-nuclei.timer recon-notify.timer \
  recon-digest.timer recon-backup.timer
python3 bbrecon/pipeline.py stats
```

Never copy a live SQLite DB by plain `cp` while services are writing; use `.backup` (the script) or stop writers first.

---

## 13. Pi 4 tuning, limits, and ongoing operations

### Resource limits baked into the defaults

| Area | Default | Env knob |
|---|---|---|
| HTTP probing | 10 threads, 20 req/s, 8 s timeout, batch 25 | `HTTPX_THREADS`, `HTTPX_RATE_LIMIT`, `ENRICH_BATCH` |
| Subfinder | 10 req/s, 30 s source timeout | edit `-rl` in `pipeline.py` if needed |
| Umbrella | 1 s between calls, 100 per page, max 20 pages | `UMBRELLA_DELAY`, `UMBRELLA_PAGE_LIMIT`, `UMBRELLA_MAX_PAGES` |
| Nuclei | 5 templates concurrency, 15 req/s, 10 s timeout, curated tags, excludes dos/fuzz/intrusive | `NUCLEI_CONCURRENCY`, `NUCLEI_RATE_LIMIT`, `NUCLEI_TAGS`, `NUCLEI_EXCLUDE_TAGS`, `NUCLEI_TIMEOUT` |
| Asset rescan | Enrich stale after 24 h; Nuclei rescan after 7 days | `ENRICH_RECHECK_HOURS`, `NUCLEI_RESCAN_DAYS` |

This pipeline's rate limits are **global per tool**, not per bug-bounty program. For a small shortlist that is fine. If you activate many programs, lower the global values and/or split them into separate days/windows; do not increase concurrency on a Pi 4.

### Daily/weekly checks

```bash
# on the Pi
systemctl --user list-timers 'recon-*' --all --no-pager
systemctl --user is-active recon-dashboard.service
free -h
df -h ~
vcgencmd measure_temp 2>/dev/null || true
vcgencmd get_throttled 2>/dev/null || true   # 0x0 = no throttling
python3 ~/bbrecon/bbrecon/pipeline.py stats

# Update tools/templates occasionally (during a quiet window):
export PATH=/usr/local/go/bin:$HOME/go/bin:$PATH
nuclei -update-templates -silent || true
```

Weekly/periodic maintenance:

- Review active programs and assets; if a program's policy changes, deactivate it with `set-active ... --off` and add out-of-scope suffixes to `config/excludes.txt`.
- Check `runs` for errors (`SELECT * FROM runs WHERE status != 'ok' ORDER BY id DESC LIMIT 20;`). Common errors: Umbrella token/license, missing tool in PATH, timeout.
- Keep the OS updated (`sudo apt update && sudo apt full-upgrade -y`), reboot if kernel/firmware changed.
- Prune journal if needed: `sudo journalctl --vacuum-size=200M`.
- Keep the Pi cool and on a UPS if possible; SQLite WAL is crash-safe but power loss can lose the latest uncommitted writes.
- Update the existing CT monitor scope/data via its own refresh timer; run `python3 ~/bbrecon/bbrecon/pipeline.py sync-programs` afterwards if you don't want to wait for the 04:30 timer.
- Copy backups offsite.

### Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| `httpx` error `No such option: -json` or `-status-code` | System is calling the wrong `httpx`. Run `which -a httpx`; ensure `~/go/bin` is first in PATH. Units already set it. Check `HTTPX_BIN` in `config/env`. |
| `subfinder not found` / `nuclei not found` | User systemd PATH missing Go bin, or binary not installed. Test `sudo -u "$USER" env PATH=$HOME/go/bin:$PATH which subfinder`; set absolute `SUBFINDER_BIN`/`NUCLEI_BIN`. |
| Service stops at ~90 s | A custom unit lacks `TimeoutStartSec`; provided units set it. Check `journalctl --user -u <unit>`. |
| `database is locked` | Two long writers overlapped (e.g. manual `nuclei` during a timer run). WAL + 10 s busy timeout handled; avoid manual jobs during scheduled windows; `sqlite3 recon.db "PRAGMA busy_timeout=10000;"`. |
| Umbrella 401/403 or `errors` in stats | Token wrong/expired or license does not include Investigate. Test with `curl` from Section 10.2. Leave token blank to skip. |
| Umbrella 429 | Rate limited; increase `UMBRELLA_DELAY` to 2–3 s, reduce `UMBRELLA_MAX_PAGES`, shorten active apex list. One Retry-After retry is automatic. |
| No CT hosts in DB | Check `~/bugbounty/gungnir/domains/` has `domains-*.txt` / `.pending-*.txt`; check `ct-monitor.service`; run `rotate_domains.sh`; ensure active program has scopes in `program_scopes`; `ingest-ct` only imports hosts under known apexes and active/known programs, and skips excludes. |
| `ingest-ct` sees lines but `new=0` | Hosts already exist, are out of scope, or excluded; inspect `config/excludes.txt` and `programs.json` apexes. |
| Dashboard `500` / `database not found` | `~/bbrecon/data/recon.db` missing or service can't find it. Run `init-db`; service runs `WorkingDirectory=%h/bbrecon` and default DB is `~/bbrecon/data/recon.db`. Check `DB_PATH_STR` in footer or `journalctl --user -u recon-dashboard`. |
| Dashboard reachable on Pi but not LAN | Service bound to 127.0.0.1 instead of 0.0.0.0; firewall blocking 8080; client on guest/isolated Wi-Fi; wrong IP. Check `ss -ltnp | grep 8080`, `sudo ufw status`, `hostname -I`. |
| `tldextract` import error | `sudo apt install python3-tldextract`; or venv route. Needed by existing `notify.py`/`build_roots.py`, not by `pipeline.py`. |
| `externally-managed-environment` from pip | Use apt packages or a venv (Kali section). |
| Nuclei takes forever / times out | Keep curated `NUCLEI_TAGS`; reduce `NUCLEI_BATCH` to 20–25 or `NUCLEI_CONCURRENCY` to 3; ensure `NUCLEI_TIMEOUT` is not too low; update templates; Pi 4 is not a scanning server for thousands of hosts. |
| Nuclei no findings | First `enrich` must mark hosts `live`; check statuses; some templates need info severity (excluded by design); curated tags only run CVEs/exposures/takeovers/config. Add tags or set `NUCLEI_TAGS=all` for a one-off manual run. |
| No alerts in Discord/ntfy | `notify` runs every 5 min with `--min-severity low`; info events intentionally stay in dashboard. Check env is loaded (`grep -c '^BBRECON_DISCORD_WEBHOOK=.' config/env`), check `recon-notify.service` journal, check `events.notified_at`. |
| Pi hot / throttled | Improve cooling, lower `HTTPX_THREADS` to 5–10, `NUCLEI_CONCURRENCY` to 3, `NUCLEI_BATCH` to 25; schedule passive/nuclei apart. |

---

## 14. Safety, ethics, and program-policy checklist

Before activating each program and before each scanning change:

1. **Authorization:** Only test programs where you are participating under their published policy. Never test a domain just because it appeared in CT logs or an old program dump.
2. **Scope review:** Open the program's policy URL. Check for out-of-scope assets, subsidiaries, acquisitions, third-party services, customer content, and prohibited techniques. Add out-of-scope domain suffixes to `config/excludes.txt`.
3. **Active vs passive:** `ingest-ct` and `umbrella` are passive data collection; `enrich`, `passive` (subfinder queries passive sources on active apexes) and `nuclei` touch external services. Keep the active list short and intentional.
4. **Rate limits:** Do not raise `HTTPX_THREADS`, `NUCLEI_CONCURRENCY` or `NUCLEI_RATE_LIMIT` beyond polite levels, especially on shared hosts. One Pi 4 and one IP should not look like a denial-of-service test.
5. **No intrusive templates:** `dos`, `fuzz`, `intrusive` are excluded. Do not run default-login/brute-force/etc. unless the program explicitly allows it and you have adapted rules. Curated tags reduce risk but **you** remain responsible for what each template does.
6. **Private IPs:** The pipeline skips HTTP probing for hosts whose A/AAAA records are not globally routable; still verify a host resolves publicly before troubleshooting.
7. **Data handling:** Findings can include sensitive URLs or data. Keep the dashboard on the LAN, protect backups, do not upload raw scan data to third parties, and report findings privately through the program's channel.
8. **Secrets:** `config/env` and `webhook.env` contain secrets; `chmod 600`, never commit, rotate if leaked. Do not put tokens in systemd unit files.
9. **Cisco Umbrella terms:** Use only under a valid license/entitlement; don't share API tokens. Optional `UMBRELLA_SEARCH` is legacy and quota-heavy; use sparingly.
10. **Use your own lab first:** Test the whole stack against a domain you own (or `example.com` only if you control it) before pointing `enrich`/`nuclei` at a live program.

---

## 15. Build order (phased) and video arc

### Phased build order

1. **Foundation:** Flash Raspberry Pi OS Lite 64-bit, update, configure Ethernet/SSH/static DHCP reservation, USB SSD, timezone, packages.
2. **Tools:** Go + gungnir + subfinder/dnsx/httpx/nuclei, verify PATH and versions, fetch templates.
3. **Existing CT monitor:** Copy ct-monitor + bounty-targets-data + units, webhook.env, build_roots, start services, rotate files, confirm domains output.
4. **Pipeline + DB:** Copy companion tree, configure env/excludes, `init-db`, `sync-programs`, `stats`.
5. **First scoped host:** Activate one program, `ingest-ct`, `enrich`, inspect assets/events/dashboard.
6. **Dashboard:** Local waitress test, LAN service, ufw, Basic Auth, run search queries for a CVE, subdomain, tech, program.
7. **Discovery expansion:** `passive` (subfinder), optional Umbrella token and `umbrella`, check source filters and metadata.
8. **Findings:** `nuclei` with curated tags, verify `findings`, `/cves`, `/programs?q=CVE-...`, notifications.
9. **Automation:** Enable all timers, check `list-timers`, journal, `runs`, first backup, offsite rsync.
10. **Hardening/ops:** ufw, secret permissions, Pi cooling, review policies, backup restore drill.
11. **Optional Kali:** Separate SD/SSD with Kali arm64, same project layout via venv if needed, compare stability.

### Video arc idea (if you're documenting the build)

- **Cold open / demo:** Show the dashboard: search `CVE-…` and land on the program; search an Umbrella-discovered subdomain; show an event hitting Discord/ntfy.
- **Architecture in 90 seconds:** Existing CT monitor (gungnir → notify.py → Discord + domain files) plus the new SQLite state, passive/active split, diff engine, dashboard.
- **OS decision:** Why Raspberry Pi OS Lite for a 24/7 Pi 4, what Kali adds, SSD boot, cooling, power.
- **Build montage:** Go tools install, copy existing CT monitor, companion tree, config secrets blurred, systemd timers.
- **The scope guard:** Demonstrate activating one program, excluding a suffix, watching a host get `ignored`, private-IP skip, why `bounty-targets-data` isn't enough policy.
- **Umbrella segment:** Token test, `/subdomains/{domain}?limit=100&offsetName=...`, firstSeen/securityCategories in asset detail, quota math and why `UMBRELLA_SEARCH` is off.
- **Findings segment:** Curated nuclei tags, a finding view, CVE link, program search by CVE, why it's evidence-based not a CVE database.
- **Always-on operations:** Timers, logs, backup test, restore, Pi temp/throttle, alert delivery.
- **Failure segment:** Wrong `httpx` in PATH, 401 from Umbrella, missing DB, locked DB — real troubleshooting is good content.
- **Optional Kali episode:** Same build on Kali headless, venv, rolling-update caveats, when Kali is worth it.
- **Never show:** real webhook URLs, API tokens, live out-of-scope data, or unredacted findings without permission.

---

## 16. Optional: Kali Linux on the Raspberry Pi 4

Use this if you want Kali on the Pi instead of Raspberry Pi OS, or as a second boot card/SSD. The BBRecon project code is identical; only OS packages, Python environment and desktop services differ.

### 16.1 Flash Kali

1. Go to <https://www.kali.org/get-kali/> → **ARM** images and download the **Raspberry Pi 4 (64-bit arm64)** image, e.g. `kali-linux-2026.x-raspberry-pi-arm64.img.xz`. (Kali also offers 32-bit armhf for older Pis; use arm64 on a Pi 4.)
2. Verify its SHA256 against the value shown on kali.org:
   ```bash
   sha256sum kali-linux-*-raspberry-pi-arm64.img.xz
   ```
3. Flash with Raspberry Pi Imager → **Use custom image** (choose the `.img.xz`), or from Linux:
   ```bash
   # on your laptop — DANGER: /dev/sdX must be the SD/SSD, not your system disk!
   xzcat kali-linux-*-raspberry-pi-arm64.img.xz | sudo dd of=/dev/sdX bs=4M status=progress conv=fsync
   ```
4. Boot the Pi 4 with Ethernet (or prepare Wi-Fi; Kali supports Raspberry Pi Imager customisation in recent images, or `wpa_supplicant.conf` on the boot partition per Kali ARM docs).

### 16.2 First login and headless setup

Default credentials on the Kali ARM image are **`kali` / `kali`** — change them immediately:

```bash
# on the Pi console / SSH
passwd
# If SSH is not running yet:
sudo systemctl enable --now ssh
sudo apt update && sudo apt full-upgrade -y
```

For a headless always-on Pi, free RAM by not starting the desktop:

```bash
sudo systemctl disable --now lightdm 2>/dev/null || true
sudo systemctl set-default multi-user.target
```

(If you want the Kali desktop, leave it enabled and expect higher RAM use; 4 GB+ strongly recommended.)

### 16.3 Packages and Python environment

Try the same apt packages first:

```bash
sudo apt install -y \
  git curl jq sqlite3 rsync openssl ca-certificates unzip \
  python3 python3-flask python3-waitress python3-dnspython python3-tldextract \
  python3-venv build-essential libpcap-dev ufw avahi-daemon
```

If any Python package is missing on your Kali snapshot, use a venv for the dashboard/pipeline and point the units at it:

```bash
sudo apt install -y python3-venv python3-pip
python3 -m venv ~/bbrecon/.venv
~/bbrecon/.venv/bin/pip install --upgrade pip
~/bbrecon/.venv/bin/pip install flask waitress dnspython
```

Then change the Python path in the unit files from `/usr/bin/python3` to `%h/bbrecon/.venv/bin/python` before copying them:

```bash
sed -i 's#/usr/bin/python3#%h/bbrecon/.venv/bin/python#' ~/bbrecon/systemd/recon-*.service
cp ~/bbrecon/systemd/recon-* ~/.config/systemd/user/
systemctl --user daemon-reload
```

`build_roots.py`/`notify.py` still call `python3` from the CT monitor scripts and need `tldextract`. If `python3-tldextract` is missing from apt, either install it via pip (`python3 -m pip install --break-system-packages tldextract`) or run `notify.py` with the venv interpreter by editing `run.sh` / the CT monitor unit.

### 16.4 Go tools

Install Go and the Go tools exactly as in Section 3 (official Go tarball + `go install`). Kali may ship older Go or its own `httpx` package; using the official Go toolchain in `/usr/local/go` and `~/go/bin` first in PATH avoids stale versions and the Python-`httpx` name collision. After that, follow Sections 4–13 unchanged to copy the CT monitor, deploy `~/bbrecon`, configure env/excludes, enable timers and dashboard.

### 16.5 Kali caveats for an always-on box

- **Rolling release:** `apt full-upgrade` can bring larger changes more often. Reboot when the kernel/firmware updates; re-test the dashboard and one pipeline run after big upgrades.
- **Default services:** Disable `lightdm` for headless use as above; check `systemctl --failed` after updates.
- **Credentials:** Change the default `kali/kali` password before exposing SSH; use key-only SSH if possible (`PasswordAuthentication no` in `/etc/ssh/sshd_config.d/`). UFW rules from Section 9.3 apply.
- **Boot/Kali ARM quirks:** Kali ARM docs note `systemctl enable --now hciuart.service` for Bluetooth; you don't need Bluetooth for this build. If booting from USB SSD, use the same Pi 4 boot order steps from Section 2.
- **Choice summary:** Kali is great if you also want a portable offensive lab. For a quiet, low-maintenance 24/7 recon sensor, Raspberry Pi OS Lite remains the recommended default.

---

## 17. Quick command reference

```bash
# Service / timer health
systemctl --user list-timers 'ct-monitor*' 'recon-*' --all --no-pager
systemctl --user status recon-dashboard.service --no-pager
journalctl --user -u recon-enrich.service -n 80 --no-pager

# Scope management
cd ~/bbrecon
python3 bbrecon/pipeline.py sync-programs
python3 bbrecon/pipeline.py set-active "Program Name"
python3 bbrecon/pipeline.py set-active "Program Name" --off
python3 bbrecon/pipeline.py stats

# Manual pipeline steps
python3 bbrecon/pipeline.py ingest-ct
python3 bbrecon/pipeline.py enrich
python3 bbrecon/pipeline.py passive
python3 bbrecon/pipeline.py umbrella
python3 bbrecon/pipeline.py nuclei
python3 bbrecon/pipeline.py notify --min-severity medium
python3 bbrecon/pipeline.py digest --send
```

Useful SQL:

```sql
-- On the Pi: sqlite3 ~/bbrecon/data/recon.db
.headers on
.mode column

SELECT status, COUNT(*) AS n FROM assets GROUP BY status ORDER BY n DESC;
SELECT severity, COUNT(*) AS n FROM findings GROUP BY severity;
SELECT id, host, http_status, http_title FROM assets WHERE status='live' ORDER BY last_seen DESC LIMIT 20;
SELECT kind, started_at, status, stats FROM runs ORDER BY id DESC LIMIT 15;
SELECT id, event_type, severity, title, notified_at FROM events ORDER BY id DESC LIMIT 20;

-- Programs matched by a CVE finding
SELECT DISTINCT p.id, p.name, p.platform, p.active
FROM findings f
JOIN assets a ON a.id = f.asset_id
JOIN asset_programs ap ON ap.asset_id = a.id
JOIN programs p ON p.id = ap.program_id
WHERE f.cve_id LIKE '%CVE-2024-3400%';

-- Programs matched by a subdomain substring
SELECT DISTINCT p.id, p.name, p.platform, p.active
FROM assets a
JOIN asset_programs ap ON ap.asset_id = a.id
JOIN programs p ON p.id = ap.program_id
WHERE a.host LIKE '%api.example.com%';

-- Restore assets that were marked ignored after an exclude was removed
UPDATE assets SET status='queued'
WHERE status='ignored' AND id IN (
  SELECT ap.asset_id FROM asset_programs ap
  JOIN programs p ON p.id = ap.program_id WHERE p.active = 1
);
```

---

## Appendix A — Full project files (manual creation path)

If you did **not** copy `~/pi-bb-recon-pipeline` from your laptop, create the directory tree from Section 5 and write the following files on the Pi. Every listing below is the exact file used by the guide. Secret-bearing files (`config/env`, `webhook.env`) are not included verbatim; use the templates/instructions in Sections 4 and 6.

> Files live under `~/bbrecon/` on the Pi as shown in each heading. After creating them:
> `chmod +x ~/bbrecon/scripts/backup.sh && chmod 600 ~/bbrecon/config/env`

### A.1 Core pipeline and dashboard files

#### `~/bbrecon/bbrecon/__init__.py`

```python
# intentionally empty (marks a Python package)
```

#### `~/bbrecon/bbrecon/schema.sql`

```sql
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS ingest_state (
  path TEXT PRIMARY KEY,
  dev INTEGER NOT NULL,
  ino INTEGER NOT NULL,
  offset INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS programs (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  platform TEXT NOT NULL DEFAULT '',
  url TEXT NOT NULL DEFAULT '',
  paid INTEGER NOT NULL DEFAULT 1,
  active INTEGER NOT NULL DEFAULT 0,
  notes TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at TEXT NOT NULL DEFAULT (datetime('now')),
  UNIQUE(name, platform, url)
);

CREATE TABLE IF NOT EXISTS program_scopes (
  program_id INTEGER NOT NULL REFERENCES programs(id) ON DELETE CASCADE,
  apex TEXT NOT NULL,
  PRIMARY KEY (program_id, apex)
);
CREATE INDEX IF NOT EXISTS idx_scopes_apex ON program_scopes(apex);

CREATE TABLE IF NOT EXISTS assets (
  id INTEGER PRIMARY KEY,
  host TEXT NOT NULL UNIQUE,
  status TEXT NOT NULL DEFAULT 'new',
  first_seen TEXT NOT NULL DEFAULT (datetime('now')),
  last_seen TEXT NOT NULL DEFAULT (datetime('now')),
  last_checked TEXT,
  last_nuclei_at TEXT,
  resolved_ips TEXT,
  http_url TEXT,
  final_url TEXT,
  http_status INTEGER,
  http_title TEXT,
  http_tech TEXT,
  http_server TEXT,
  http_content_length INTEGER,
  tls_issuer TEXT,
  tls_not_after TEXT,
  cdn TEXT,
  waf TEXT,
  screenshot TEXT,
  notes TEXT
);
CREATE INDEX IF NOT EXISTS idx_assets_status ON assets(status);
CREATE INDEX IF NOT EXISTS idx_assets_checked ON assets(last_checked);

CREATE TABLE IF NOT EXISTS asset_programs (
  asset_id INTEGER NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
  program_id INTEGER NOT NULL REFERENCES programs(id) ON DELETE CASCADE,
  PRIMARY KEY (asset_id, program_id)
);
CREATE INDEX IF NOT EXISTS idx_asset_programs_program ON asset_programs(program_id);

CREATE TABLE IF NOT EXISTS asset_sources (
  asset_id INTEGER NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
  source TEXT NOT NULL,
  first_seen TEXT NOT NULL DEFAULT (datetime('now')),
  last_seen TEXT NOT NULL DEFAULT (datetime('now')),
  PRIMARY KEY (asset_id, source)
);
CREATE INDEX IF NOT EXISTS idx_asset_sources_source ON asset_sources(source);

CREATE TABLE IF NOT EXISTS umbrella_meta (
  asset_id INTEGER PRIMARY KEY REFERENCES assets(id) ON DELETE CASCADE,
  first_seen_iso TEXT,
  security_categories TEXT,
  fetched_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS dns_records (
  id INTEGER PRIMARY KEY,
  asset_id INTEGER NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
  rtype TEXT NOT NULL,
  value TEXT NOT NULL,
  first_seen TEXT NOT NULL DEFAULT (datetime('now')),
  last_seen TEXT NOT NULL DEFAULT (datetime('now')),
  active INTEGER NOT NULL DEFAULT 1,
  UNIQUE(asset_id, rtype, value)
);
CREATE INDEX IF NOT EXISTS idx_dns_asset ON dns_records(asset_id);

CREATE TABLE IF NOT EXISTS http_snapshots (
  id INTEGER PRIMARY KEY,
  asset_id INTEGER NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
  checked_at TEXT NOT NULL DEFAULT (datetime('now')),
  url TEXT,
  status_code INTEGER,
  title TEXT,
  server TEXT,
  tech TEXT,
  content_length INTEGER,
  tls_issuer TEXT,
  tls_not_after TEXT,
  cdn TEXT,
  waf TEXT
);
CREATE INDEX IF NOT EXISTS idx_http_snapshots_asset ON http_snapshots(asset_id);

CREATE TABLE IF NOT EXISTS ports (
  id INTEGER PRIMARY KEY,
  asset_id INTEGER NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
  port INTEGER NOT NULL,
  service TEXT,
  first_seen TEXT NOT NULL DEFAULT (datetime('now')),
  last_seen TEXT NOT NULL DEFAULT (datetime('now')),
  active INTEGER NOT NULL DEFAULT 1,
  UNIQUE(asset_id, port)
);

CREATE TABLE IF NOT EXISTS findings (
  id INTEGER PRIMARY KEY,
  asset_id INTEGER NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
  template_id TEXT NOT NULL,
  cve_id TEXT,
  name TEXT,
  severity TEXT,
  matched_at TEXT NOT NULL,
  extracted TEXT,
  first_seen TEXT NOT NULL DEFAULT (datetime('now')),
  last_seen TEXT NOT NULL DEFAULT (datetime('now')),
  status TEXT NOT NULL DEFAULT 'new',
  UNIQUE(asset_id, template_id, matched_at)
);
CREATE INDEX IF NOT EXISTS idx_findings_cve ON findings(cve_id);
CREATE INDEX IF NOT EXISTS idx_findings_severity ON findings(severity);

CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY,
  asset_id INTEGER REFERENCES assets(id) ON DELETE CASCADE,
  program_id INTEGER REFERENCES programs(id) ON DELETE SET NULL,
  event_type TEXT NOT NULL,
  severity TEXT NOT NULL DEFAULT 'info',
  title TEXT NOT NULL,
  detail TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  notified_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_created ON events(created_at);
CREATE INDEX IF NOT EXISTS idx_events_notified ON events(notified_at);

CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL,
  started_at TEXT NOT NULL DEFAULT (datetime('now')),
  finished_at TEXT,
  status TEXT NOT NULL DEFAULT 'running',
  stats TEXT
);
```

#### `~/bbrecon/bbrecon/pipeline.py`

```python
#!/usr/bin/env python3
"""BBRecon pipeline: scope sync, CT/Umbrella ingestion, enrichment, diffing, alerts.

Commands:
  init-db         create the SQLite schema
  sync-programs   seed programs/scopes from ct-monitor's programs.json
  set-active      activate/deactivate programs by name or URL substring
  ingest-ct       import new hosts from ct-monitor's gungnir domain files
  umbrella        fetch subdomains from Cisco Umbrella Investigate (active programs)
  passive         run subfinder against active program apexes
  enrich          resolve DNS and probe HTTP for queued/stale assets, emit changes
  nuclei          run a rate-limited curated nuclei scan on live assets
  notify          deliver un-notified events to Discord/ntfy
  digest          write (and optionally send) a 24-hour markdown digest
  stats           print database counts
"""
from __future__ import annotations

import argparse
import concurrent.futures
import difflib
import glob
import ipaddress
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import dns.exception
import dns.resolver

BBRECON_HOME = Path(os.environ.get("BBRECON_HOME", Path.home() / "bbrecon"))
DB_PATH = BBRECON_HOME / "data" / "recon.db"
SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"
EXCLUDES_FILE = BBRECON_HOME / "config" / "excludes.txt"
ENV_FILE = BBRECON_HOME / "config" / "env"
CT_DIR = Path(os.environ.get("BBRECON_CT_DIR", Path.home() / "bugbounty" / "gungnir" / "domains"))
PROGRAMS_JSON = Path(os.environ.get("BBRECON_PROGRAMS_JSON", Path.home() / "bugbounty" / "ct-monitor" / "programs.json"))

HOST_RE = re.compile(
    r"^(?=.{1,253}$)(?!-)[a-z0-9_-]{1,63}(?<!-)(\.(?!-)[a-z0-9_-]{1,63}(?<!-))+$"
)
SEVERITY_ORDER = {"info": 0, "low": 1, "medium": 2, "high": 3, "critical": 4, "unknown": 0}


def load_env_file(path: Path = ENV_FILE) -> None:
    """Load simple KEY=VALUE lines into os.environ without overriding existing vars."""
    if not path.exists():
        return
    for raw in path.read_text(errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, value)


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def db() -> sqlite3.Connection:
    BBRECON_HOME.joinpath("data").mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_PATH.read_text())
    conn.commit()


def load_excludes() -> list[str]:
    if not EXCLUDES_FILE.exists():
        return []
    out: list[str] = []
    for raw in EXCLUDES_FILE.read_text(errors="replace").splitlines():
        line = raw.split("#", 1)[0].strip().lower().strip(".")
        if line:
            out.append(line)
    return out


def host_excluded(host: str, excludes: list[str]) -> bool:
    return any(host == d or host.endswith("." + d) for d in excludes)


def ignore_excluded_assets(conn: sqlite3.Connection, excludes: list[str]) -> int:
    """Retroactively mark previously ingested hosts ignored when an exclude suffix is added."""
    if not excludes:
        return 0
    marked = 0
    for row in conn.execute("SELECT id, host FROM assets WHERE status != 'ignored'").fetchall():
        if host_excluded(row["host"], excludes):
            conn.execute("UPDATE assets SET status = 'ignored' WHERE id = ?", (row["id"],))
            marked += 1
    if marked:
        conn.commit()
    return marked


def normalize_host(value: str) -> str:
    host = (value or "").strip().lower().rstrip(".")
    if host.startswith("*."):
        host = host[2:]
    return host


def valid_host(host: str) -> bool:
    return bool(HOST_RE.fullmatch(host))


def load_scope_map(conn: sqlite3.Connection) -> dict[str, list[tuple[int, int]]]:
    """Return apex -> [(program_id, active), ...]."""
    scope: dict[str, list[tuple[int, int]]] = {}
    rows = conn.execute(
        "SELECT s.apex, p.id AS program_id, p.active FROM program_scopes s "
        "JOIN programs p ON p.id = s.program_id"
    ).fetchall()
    for row in rows:
        scope.setdefault(row["apex"], []).append((row["program_id"], row["active"]))
    return scope


def host_programs(host: str, scope_map: dict[str, list[tuple[int, int]]]) -> list[tuple[int, int]]:
    labels = host.split(".")
    found: list[tuple[int, int]] = []
    seen: set[int] = set()
    for i in range(len(labels) - 1):
        cand = ".".join(labels[i:])
        for pid, active in scope_map.get(cand, ()):
            if pid not in seen:
                seen.add(pid)
                found.append((pid, active))
    return found


def add_host(
    conn: sqlite3.Connection,
    host: str,
    source: str,
    scope_map: dict[str, list[tuple[int, int]]],
    excludes: list[str],
    umbrella_meta: dict | None = None,
) -> tuple[int | None, bool, bool]:
    """Insert/update an asset if it is in a known program scope.

    Returns (asset_id, was_new, belongs_to_active_program).
    """
    host = normalize_host(host)
    if not valid_host(host) or host_excluded(host, excludes):
        return None, False, False
    matches = host_programs(host, scope_map)
    if not matches:
        return None, False, False
    active_any = any(bool(active) for _, active in matches)
    now = utcnow()
    cur = conn.execute(
        "INSERT OR IGNORE INTO assets(host, status, first_seen, last_seen) VALUES(?, 'new', ?, ?)",
        (host, now, now),
    )
    is_new = cur.rowcount == 1
    row = conn.execute("SELECT id, status FROM assets WHERE host = ?", (host,)).fetchone()
    aid = int(row["id"])
    if not is_new:
        conn.execute("UPDATE assets SET last_seen = ? WHERE id = ?", (now, aid))
    for pid, _ in matches:
        conn.execute("INSERT OR IGNORE INTO asset_programs(asset_id, program_id) VALUES(?, ?)", (aid, pid))
    conn.execute(
        "INSERT INTO asset_sources(asset_id, source, first_seen, last_seen) VALUES(?, ?, ?, ?) "
        "ON CONFLICT(asset_id, source) DO UPDATE SET last_seen = excluded.last_seen",
        (aid, source, now, now),
    )
    if umbrella_meta:
        conn.execute(
            "INSERT INTO umbrella_meta(asset_id, first_seen_iso, security_categories, fetched_at) "
            "VALUES(?, ?, ?, ?) ON CONFLICT(asset_id) DO UPDATE SET "
            "first_seen_iso = COALESCE(excluded.first_seen_iso, umbrella_meta.first_seen_iso), "
            "security_categories = COALESCE(excluded.security_categories, umbrella_meta.security_categories), "
            "fetched_at = excluded.fetched_at",
            (
                aid,
                umbrella_meta.get("first_seen_iso"),
                json.dumps(umbrella_meta.get("security_categories") or []),
                now,
            ),
        )
    if is_new:
        conn.execute("UPDATE assets SET status = ? WHERE id = ?", ("queued" if active_any else "passive", aid))
    elif active_any and row["status"] in ("new", "passive") and not umbrella_meta:
        conn.execute("UPDATE assets SET status = 'queued' WHERE id = ?", (aid,))
    return aid, is_new, active_any


def add_event(
    conn: sqlite3.Connection,
    asset_id: int,
    event_type: str,
    severity: str,
    title: str,
    detail=None,
) -> None:
    prow = conn.execute(
        "SELECT ap.program_id FROM asset_programs ap JOIN programs p ON p.id = ap.program_id "
        "WHERE ap.asset_id = ? ORDER BY p.active DESC, p.id LIMIT 1",
        (asset_id,),
    ).fetchone()
    program_id = prow["program_id"] if prow else None
    if detail is not None and not isinstance(detail, str):
        detail = json.dumps(detail, sort_keys=True)
    conn.execute(
        "INSERT INTO events(asset_id, program_id, event_type, severity, title, detail) "
        "VALUES(?, ?, ?, ?, ?, ?)",
        (asset_id, program_id, event_type, severity, title, detail),
    )


def start_run(conn: sqlite3.Connection, kind: str) -> int:
    cur = conn.execute("INSERT INTO runs(kind, started_at, status) VALUES(?, ?, 'running')", (kind, utcnow()))
    conn.commit()
    return int(cur.lastrowid)


def finish_run(conn: sqlite3.Connection, run_id: int, status: str, stats: dict) -> None:
    conn.execute(
        "UPDATE runs SET finished_at = ?, status = ?, stats = ? WHERE id = ?",
        (utcnow(), status, json.dumps(stats, sort_keys=True), run_id),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Programs and scope
# ---------------------------------------------------------------------------
def cmd_init_db(args) -> int:
    BBRECON_HOME.joinpath("data").mkdir(parents=True, exist_ok=True)
    BBRECON_HOME.joinpath("reports").mkdir(exist_ok=True)
    conn = db()
    init_schema(conn)
    print(f"schema ready at {DB_PATH}")
    return 0


def cmd_sync_programs(args) -> int:
    conn = db()
    init_schema(conn)
    rid = start_run(conn, "sync-programs")
    if not PROGRAMS_JSON.exists():
        print(f"missing {PROGRAMS_JSON}", file=sys.stderr)
        finish_run(conn, rid, "error", {"error": "missing programs.json"})
        return 1
    data = json.loads(PROGRAMS_JSON.read_text())
    new_programs = new_scopes = 0
    desired_scopes: set[tuple[int, str]] = set()
    seen_programs: set[int] = set()
    for apex_raw, buckets in data.items():
        apex = normalize_host(apex_raw)
        if not valid_host(apex) or not isinstance(buckets, dict):
            continue
        for kind, paid in (("p", 1), ("v", 0)):
            for entry in buckets.get(kind) or []:
                if not isinstance(entry, (list, tuple)) or not entry:
                    continue
                name = str(entry[0] if len(entry) > 0 else "").strip()
                platform = str(entry[1] if len(entry) > 1 else "").strip()
                url = str(entry[2] if len(entry) > 2 else "").strip()
                if not name:
                    continue
                row = conn.execute(
                    "SELECT id FROM programs WHERE name = ? AND platform = ? AND url = ?",
                    (name, platform, url),
                ).fetchone()
                if row:
                    pid = int(row["id"])
                    conn.execute(
                        "UPDATE programs SET paid = ?, updated_at = ? WHERE id = ?",
                        (paid, utcnow(), pid),
                    )
                else:
                    cur = conn.execute(
                        "INSERT INTO programs(name, platform, url, paid, active) VALUES(?, ?, ?, ?, 0)",
                        (name, platform, url, paid),
                    )
                    pid = int(cur.lastrowid)
                    new_programs += 1
                cur = conn.execute(
                    "INSERT OR IGNORE INTO program_scopes(program_id, apex) VALUES(?, ?)",
                    (pid, apex),
                )
                new_scopes += cur.rowcount
                desired_scopes.add((pid, apex))
                seen_programs.add(pid)
    # Reconcile removals: if a scope or whole program disappears from
    # programs.json (e.g. scope shrank or program was removed/denied), drop the
    # stale scope and deactivate the vanished program so it is never probed.
    removed_scopes = 0
    existing = conn.execute("SELECT program_id, apex FROM program_scopes").fetchall()
    for row in existing:
        key = (int(row["program_id"]), row["apex"])
        if key not in desired_scopes:
            conn.execute(
                "DELETE FROM program_scopes WHERE program_id = ? AND apex = ?", key
            )
            removed_scopes += 1
    deactivated = 0
    now = utcnow()
    for prow in conn.execute("SELECT id FROM programs").fetchall():
        if int(prow["id"]) not in seen_programs:
            cur = conn.execute(
                "UPDATE programs SET active = 0, updated_at = ? WHERE id = ? AND active = 1",
                (now, prow["id"]),
            )
            deactivated += cur.rowcount
    conn.commit()
    total_p = conn.execute("SELECT COUNT(*) AS c FROM programs").fetchone()["c"]
    total_s = conn.execute("SELECT COUNT(*) AS c FROM program_scopes").fetchone()["c"]
    stats = {
        "new_programs": new_programs, "new_scopes": new_scopes,
        "removed_scopes": removed_scopes, "deactivated_programs": deactivated,
        "programs": total_p, "scopes": total_s,
    }
    finish_run(conn, rid, "ok", stats)
    print(json.dumps(stats))
    return 0


def cmd_set_active(args) -> int:
    conn = db()
    init_schema(conn)
    pattern = f"%{args.pattern.strip().lower()}%"
    rows = conn.execute(
        "SELECT id, name, platform, url, active FROM programs "
        "WHERE lower(name) LIKE ? OR lower(url) LIKE ? ORDER BY name, platform",
        (pattern, pattern),
    ).fetchall()
    if not rows:
        print("no program matched", file=sys.stderr)
        return 1
    if len(rows) > 1 and not args.all:
        print(f"{len(rows)} programs matched; refine the pattern or pass --all:")
        for r in rows[:100]:
            print(f"  [{r['id']}] {r['name']} ({r['platform']}) {r['url']}")
        return 2
    new_state = 0 if args.off else 1
    for r in rows:
        conn.execute("UPDATE programs SET active = ?, updated_at = ? WHERE id = ?", (new_state, utcnow(), r["id"]))
        if new_state:
            conn.execute(
                "UPDATE assets SET status = 'queued' WHERE status = 'passive' AND id IN "
                "(SELECT asset_id FROM asset_programs WHERE program_id = ?)",
                (r["id"],),
            )
        print(f"{'activated' if new_state else 'deactivated'}: [{r['id']}] {r['name']} ({r['platform']})")
    conn.commit()
    return 0


# ---------------------------------------------------------------------------
# Ingest CT monitor output
# ---------------------------------------------------------------------------
def ingest_file(conn: sqlite3.Connection, path: Path, scope_map, excludes: list[str]) -> dict:
    stats = {"lines": 0, "new": 0, "existing": 0, "skipped": 0}
    try:
        st = path.stat()
    except FileNotFoundError:
        return stats
    row = conn.execute("SELECT dev, ino, offset FROM ingest_state WHERE path = ?", (str(path),)).fetchone()
    offset = 0
    if row and int(row["dev"]) == int(st.st_dev) and int(row["ino"]) == int(st.st_ino) and int(row["offset"]) <= st.st_size:
        offset = int(row["offset"])
    if offset >= st.st_size:
        return stats
    consumed = 0
    with path.open("rb") as fh:
        fh.seek(offset)
        data = fh.read()
    for raw in data.splitlines(keepends=True):
        if not raw.endswith(b"\n"):
            break
        consumed += len(raw)
        host = raw.decode("utf-8", "ignore").strip().lower()
        if not host or host.startswith("#"):
            stats["skipped"] += 1
            continue
        stats["lines"] += 1
        aid, is_new, _active = add_host(conn, host, "ct", scope_map, excludes)
        if aid is None:
            stats["skipped"] += 1
        elif is_new:
            stats["new"] += 1
        else:
            stats["existing"] += 1
    new_offset = offset + consumed
    conn.execute(
        "INSERT INTO ingest_state(path, dev, ino, offset, updated_at) VALUES(?, ?, ?, ?, ?) "
        "ON CONFLICT(path) DO UPDATE SET dev = excluded.dev, ino = excluded.ino, "
        "offset = excluded.offset, updated_at = excluded.updated_at",
        (str(path), int(st.st_dev), int(st.st_ino), new_offset, utcnow()),
    )
    return stats


def cmd_ingest_ct(args) -> int:
    conn = db()
    init_schema(conn)
    rid = start_run(conn, "ingest-ct")
    scope_map = load_scope_map(conn)
    excludes = load_excludes()
    files = sorted(glob.glob(str(CT_DIR / "domains-*.txt")))
    files += sorted(glob.glob(str(CT_DIR / ".pending-*.txt")))
    totals = {"files": 0, "lines": 0, "new": 0, "existing": 0, "skipped": 0}
    try:
        for fname in files:
            res = ingest_file(conn, Path(fname), scope_map, excludes)
            totals["files"] += 1
            for k in ("lines", "new", "existing", "skipped"):
                totals[k] += res[k]
            conn.commit()
        finish_run(conn, rid, "ok", totals)
        print(json.dumps(totals))
        return 0
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        finish_run(conn, rid, "error", {"error": str(exc)})
        raise


# ---------------------------------------------------------------------------
# Cisco Umbrella Investigate
# ---------------------------------------------------------------------------
def umbrella_first_seen_iso(value) -> str | None:
    if value is None:
        return None
    try:
        num = float(value)
        if num > 10**12:  # some Umbrella endpoints return milliseconds
            num /= 1000.0
        return datetime.fromtimestamp(num, timezone.utc).isoformat()
    except (TypeError, ValueError, OSError):
        return str(value)


def umbrella_get(path: str, token: str):
    base = os.environ.get("UMBRELLA_BASE", "https://investigate.api.umbrella.com").rstrip("/")
    url = base + path
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": "bbrecon/1.0",
        },
    )
    for attempt in (1, 2):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            body = exc.read(300).decode("utf-8", "replace")
            if exc.code == 429 and attempt == 1:
                wait = 10.0
                try:
                    wait = float(exc.headers.get("Retry-After", wait))
                except (TypeError, ValueError):
                    pass
                print(f"[umbrella] 429 rate limited, sleeping {wait:.1f}s", file=sys.stderr)
                time.sleep(wait + 0.5)
                continue
            if exc.code in (401, 403):
                raise RuntimeError(f"Umbrella auth/permission error {exc.code}: {body}") from exc
            print(f"[umbrella] HTTP {exc.code} for {path}: {body}", file=sys.stderr)
            return None
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            print(f"[umbrella] request error for {path}: {exc}", file=sys.stderr)
            return None
    return None


def cmd_umbrella(args) -> int:
    conn = db()
    init_schema(conn)
    token = os.environ.get("UMBRELLA_API_TOKEN", "").strip()
    if not token:
        print("UMBRELLA_API_TOKEN is not set; skipping Umbrella fetch")
        return 0
    rid = start_run(conn, "umbrella")
    scope_map = load_scope_map(conn)
    excludes = load_excludes()
    delay = float(os.environ.get("UMBRELLA_DELAY", "1.0"))
    search_enabled = os.environ.get("UMBRELLA_SEARCH", "0").strip().lower() in ("1", "true", "yes")
    search_max = int(os.environ.get("UMBRELLA_SEARCH_MAX", "2000"))
    max_pages = int(os.environ.get("UMBRELLA_MAX_PAGES", "20"))
    page_limit = int(os.environ.get("UMBRELLA_PAGE_LIMIT", "100"))
    page_limit = max(1, min(100, page_limit))
    apexes = [
        r["apex"]
        for r in conn.execute(
            "SELECT DISTINCT s.apex FROM program_scopes s JOIN programs p ON p.id = s.program_id "
            "WHERE p.active = 1 ORDER BY s.apex"
        ).fetchall()
    ]
    stats = {
        "apexes": len(apexes), "api_calls": 0, "api_items": 0,
        "new_assets": 0, "new_scopes": 0, "errors": 0,
    }
    try:
        for apex in apexes:
            seen_names: set[str] = set()
            offset_name: str | None = None
            for _page in range(max_pages):
                query = {"limit": str(page_limit)}
                if offset_name:
                    query["offsetName"] = offset_name
                data = umbrella_get(
                    f"/subdomains/{urllib.parse.quote(apex, safe='')}?{urllib.parse.urlencode(query)}",
                    token,
                )
                stats["api_calls"] += 1
                time.sleep(delay)
                if data is None or not isinstance(data, list):
                    stats["errors"] += 1
                    break
                fresh_names = 0
                last_name = ""
                for item in data:
                    if not isinstance(item, dict):
                        continue
                    name = normalize_host(str(item.get("name", "")))
                    if not name or name in seen_names:
                        continue
                    seen_names.add(name)
                    fresh_names += 1
                    last_name = name
                    if not (name == apex or name.endswith("." + apex)):
                        continue
                    stats["api_items"] += 1
                    meta = {
                        "first_seen_iso": umbrella_first_seen_iso(
                            item.get("firstSeen") or item.get("firstSeenISO")
                        ),
                        "security_categories": item.get("securityCategories") or [],
                    }
                    aid, is_new, active_any = add_host(conn, name, "umbrella", scope_map, excludes, meta)
                    if aid is None:
                        continue
                    if is_new:
                        stats["new_assets"] += 1
                        if active_any:
                            stats["new_scopes"] += 1
                conn.commit()
                if len(data) < page_limit or not fresh_names or not last_name:
                    break
                if last_name == offset_name:
                    break
                offset_name = last_name
            if search_enabled:
                expr = r".*[.]" + re.escape(apex)
                offset = 0
                fetched = 0
                while fetched < search_max:
                    limit = min(1000, search_max - fetched)
                    path = "/search/" + urllib.parse.quote(expr, safe="") + (
                        f"?start=-30days&limit={limit}&offset={offset}&includecategory=true"
                    )
                    res = umbrella_get(path, token)
                    stats["api_calls"] += 1
                    time.sleep(delay)
                    if not isinstance(res, dict):
                        stats["errors"] += 1
                        break
                    matches = res.get("matches") or []
                    for item in matches:
                        if not isinstance(item, dict):
                            continue
                        name = normalize_host(str(item.get("name", "")))
                        if not (name == apex or name.endswith("." + apex)):
                            continue
                        stats["api_items"] += 1
                        meta = {
                            "first_seen_iso": umbrella_first_seen_iso(item.get("firstSeen")),
                            "security_categories": item.get("securityCategories") or [],
                        }
                        aid, is_new, _active_any = add_host(conn, name, "umbrella", scope_map, excludes, meta)
                        if aid is not None and is_new:
                            stats["new_assets"] += 1
                    fetched += len(matches)
                    offset += len(matches)
                    if not matches or not res.get("moreDataAvailable"):
                        break
        finish_run(conn, rid, "ok", stats)
        print(json.dumps(stats))
        return 0
    except RuntimeError as exc:
        conn.commit()
        finish_run(conn, rid, "error", {"error": str(exc), **stats})
        print(f"[umbrella] {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        conn.commit()
        finish_run(conn, rid, "error", {"error": str(exc), **stats})
        raise


# ---------------------------------------------------------------------------
# Passive subdomain discovery with subfinder
# ---------------------------------------------------------------------------
def cmd_passive(args) -> int:
    conn = db()
    init_schema(conn)
    rid = start_run(conn, "passive")
    scope_map = load_scope_map(conn)
    excludes = load_excludes()
    apexes = [
        r["apex"]
        for r in conn.execute(
            "SELECT DISTINCT s.apex FROM program_scopes s JOIN programs p ON p.id = s.program_id "
            "WHERE p.active = 1 ORDER BY s.apex"
        ).fetchall()
    ]
    stats = {"apexes": len(apexes), "output_hosts": 0, "new_assets": 0}
    if not apexes:
        finish_run(conn, rid, "ok", stats)
        print("no active programs; activate one first")
        return 0
    subfinder = os.environ.get("SUBFINDER_BIN", "subfinder")
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as tf:
        tf.write("\n".join(apexes) + "\n")
        apex_file = tf.name
    try:
        cmd = [
            subfinder, "-dL", apex_file, "-silent", "-json", "-timeout", "30",
            "-max-time", "15", "-rl", "10", "-duc",
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        except subprocess.TimeoutExpired:
            finish_run(conn, rid, "error", {"error": "subfinder timeout", **stats})
            print("subfinder timed out after 1800s", file=sys.stderr)
            return 1
        if proc.stderr.strip():
            print(proc.stderr[:2000], file=sys.stderr)
        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            host = normalize_host(str(obj.get("host") or obj.get("input") or ""))
            if not host:
                continue
            stats["output_hosts"] += 1
            aid, is_new, _ = add_host(conn, host, "subfinder", scope_map, excludes)
            if aid is not None and is_new:
                stats["new_assets"] += 1
        conn.commit()
        finish_run(conn, rid, "ok", stats)
        print(json.dumps(stats))
        return 0
    except FileNotFoundError:
        finish_run(conn, rid, "error", {"error": "subfinder not found"})
        print("subfinder not found; check PATH", file=sys.stderr)
        return 1
    finally:
        try:
            os.unlink(apex_file)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# DNS + HTTP enrichment and change detection
# ---------------------------------------------------------------------------
def resolve_dns(host: str) -> list[tuple[str, str]]:
    resolver = dns.resolver.Resolver(configure=True)
    resolver.timeout = 2.0
    resolver.lifetime = 4.0
    found: set[tuple[str, str]] = set()
    for rtype in ("A", "AAAA", "CNAME", "MX", "NS", "TXT"):
        try:
            answers = resolver.resolve(host, rtype, raise_on_no_answer=False)
            for rr in answers:
                if rtype == "TXT" and hasattr(rr, "strings"):
                    value = "".join(
                        s.decode("utf-8", "replace") if isinstance(s, bytes) else str(s)
                        for s in rr.strings
                    )
                else:
                    value = rr.to_text().strip('"').rstrip(".")
                value = value.strip()
                if value:
                    found.add((rtype, value[:500]))
        except (dns.exception.DNSException, OSError):
            continue
    return sorted(found)


def _score_http(obj: dict) -> int:
    score = 0
    url = str(obj.get("url") or "")
    if url.startswith("https://"):
        score += 10
    try:
        status = int(obj.get("status_code") or 0)
    except (TypeError, ValueError):
        status = 0
    if status:
        score += 5
    if 200 <= status < 400:
        score += 3
    return score


def run_httpx(hosts: list[str]) -> dict[str, dict]:
    if not hosts:
        return {}
    httpx_bin = os.environ.get("HTTPX_BIN", "httpx")
    threads = os.environ.get("HTTPX_THREADS", "10")
    rate = os.environ.get("HTTPX_RATE_LIMIT", "20")
    timeout = int(os.environ.get("HTTPX_TIMEOUT", "900"))
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as tf:
        tf.write("\n".join(hosts) + "\n")
        host_file = tf.name
    try:
        cmd = [
            httpx_bin, "-silent", "-json", "-l", host_file,
            "-status-code", "-title", "-tech-detect", "-server", "-tls-grab",
            "-content-length", "-follow-redirects",
            "-threads", threads, "-rate-limit", rate,
            "-timeout", "8", "-retries", "1", "-duc",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if proc.stderr.strip():
            print(proc.stderr[:2000], file=sys.stderr)
    except FileNotFoundError:
        print("httpx not found (or wrong httpx chosen); check PATH", file=sys.stderr)
        return {}
    except subprocess.TimeoutExpired:
        print("httpx timed out", file=sys.stderr)
        return {}
    finally:
        try:
            os.unlink(host_file)
        except OSError:
            pass
    results: dict[str, dict] = {}
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        inp = str(obj.get("input") or obj.get("host") or "")
        if "://" in inp:
            inp = urllib.parse.urlparse(inp).hostname or ""
        else:
            inp = urllib.parse.urlparse("//" + inp).hostname or ""
        inp = normalize_host(inp)
        if not inp:
            continue
        prev = results.get(inp)
        if prev is None or _score_http(obj) > _score_http(prev):
            results[inp] = obj
    return results


def extract_http_fields(obj: dict) -> dict:
    tls = obj.get("tls") if isinstance(obj.get("tls"), dict) else {}
    tech = obj.get("tech")
    if not isinstance(tech, list):
        tech = [tech] if tech else []
    cdn = obj.get("cdn")
    if cdn is True:
        cdn = "detected"
    elif not cdn:
        cdn = None
    waf = obj.get("waf")
    if waf is True:
        waf = "detected"
    elif not waf:
        waf = None
    try:
        content_length = int(obj.get("content_length")) if obj.get("content_length") is not None else None
    except (TypeError, ValueError):
        content_length = None
    try:
        status = int(obj.get("status_code")) if obj.get("status_code") is not None else None
    except (TypeError, ValueError):
        status = None
    issuer = tls.get("issuer_cn") or tls.get("issuer_dn") or tls.get("issuer")
    if isinstance(issuer, dict):
        issuer = json.dumps(issuer)
    return {
        "url": str(obj.get("url") or "") or None,
        "status": status,
        "title": (str(obj.get("title")) if obj.get("title") is not None else None),
        "tech": json.dumps(tech) if tech else None,
        "server": obj.get("server") or obj.get("webserver"),
        "content_length": content_length,
        "tls_issuer": str(issuer)[:300] if issuer else None,
        "tls_not_after": str(tls.get("not_after") or tls.get("expired_at") or "")[:100] or None,
        "cdn": str(cdn) if cdn else None,
        "waf": str(waf) if waf else None,
    }


def update_dns(conn: sqlite3.Connection, asset_id: int, records: list[tuple[str, str]]):
    now = utcnow()
    prior = {
        (r["rtype"], r["value"])
        for r in conn.execute(
            "SELECT rtype, value FROM dns_records WHERE asset_id = ? AND active = 1", (asset_id,)
        ).fetchall()
    }
    current = set(records)
    added = current - prior
    removed = prior - current
    for rtype, value in current:
        conn.execute(
            "INSERT INTO dns_records(asset_id, rtype, value, first_seen, last_seen, active) "
            "VALUES(?, ?, ?, ?, ?, 1) ON CONFLICT(asset_id, rtype, value) DO UPDATE SET "
            "last_seen = excluded.last_seen, active = 1",
            (asset_id, rtype, value, now, now),
        )
    for rtype, value in removed:
        conn.execute(
            "UPDATE dns_records SET active = 0 WHERE asset_id = ? AND rtype = ? AND value = ?",
            (asset_id, rtype, value),
        )
    return added, removed


def dns_all_public(records: list[tuple[str, str]]) -> bool:
    """True only when the host has A/AAAA records and every address is globally routable.

    Prevents HTTP/nuclei probing from being pointed at RFC1918, loopback, link-local,
    CGNAT or other non-public addresses (including DNS rebinding to a LAN target).
    """
    ips = [value for rtype, value in records if rtype in ("A", "AAAA")]
    if not ips:
        return False
    try:
        return all(ipaddress.ip_address(ip).is_global for ip in ips)
    except ValueError:
        return False


def cmd_enrich(args) -> int:
    conn = db()
    init_schema(conn)
    rid = start_run(conn, "enrich")
    batch = int(os.environ.get("ENRICH_BATCH", "25"))
    recheck_hours = int(os.environ.get("ENRICH_RECHECK_HOURS", "24"))
    excludes = load_excludes()
    ignored_now = ignore_excluded_assets(conn, excludes)
    rows = conn.execute(
        """
        SELECT DISTINCT a.* FROM assets a
        JOIN asset_programs ap ON ap.asset_id = a.id
        JOIN programs p ON p.id = ap.program_id
        WHERE p.active = 1 AND a.status NOT IN ('ignored')
          AND (a.last_checked IS NULL OR a.last_checked < datetime('now', ?))
        ORDER BY (a.last_checked IS NOT NULL), a.id
        LIMIT ?
        """,
        (f"-{recheck_hours} hours", batch),
    ).fetchall()
    stats = {
        "candidates": len(rows), "ignored_excluded": ignored_now, "dns_ok": 0, "http_ok": 0, "live": 0,
        "resolved": 0, "dead": 0, "skipped_private": 0, "events": 0,
    }
    if not rows:
        finish_run(conn, rid, "ok", stats)
        print(json.dumps(stats))
        return 0
    hosts = [r["host"] for r in rows]
    dns_map: dict[str, list[tuple[str, str]]] = {}
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(hosts))) as pool:
            for host, records in zip(hosts, pool.map(resolve_dns, hosts)):
                dns_map[host] = records
    except Exception as exc:  # noqa: BLE001
        print(f"[enrich] dns pool error: {exc}", file=sys.stderr)
        dns_map = {host: [] for host in hosts}
    resolving = [h for h in hosts if dns_map.get(h)]
    probe_hosts = [h for h in resolving if dns_all_public(dns_map[h])]
    stats["skipped_private"] = len(resolving) - len(probe_hosts)
    http_map = run_httpx(probe_hosts)
    events_before = conn.execute("SELECT COUNT(*) AS c FROM events").fetchone()["c"]
    for asset in rows:
        aid = int(asset["id"])
        host = asset["host"]
        first_check = asset["last_checked"] is None
        old_status = asset["status"]
        records = dns_map.get(host, [])
        added, removed = update_dns(conn, aid, records)
        still_resolves = bool(records)
        http = http_map.get(host)
        if http:
            hf = extract_http_fields(http)
        else:
            hf = {
                "url": None, "status": None, "title": None, "tech": None, "server": None,
                "content_length": None, "tls_issuer": None, "tls_not_after": None,
                "cdn": None, "waf": None,
            }
        new_status = "live" if http else ("resolved" if still_resolves else "dead")
        now = utcnow()
        old_http = {
            "http_status": asset["http_status"],
            "http_title": asset["http_title"],
            "http_tech": asset["http_tech"],
            "http_server": asset["http_server"],
            "tls_issuer": asset["tls_issuer"],
        }
        new_http = {
            "http_status": hf["status"],
            "http_title": hf["title"],
            "http_tech": hf["tech"],
            "http_server": hf["server"],
            "tls_issuer": hf["tls_issuer"],
        }
        if first_check:
            if http:
                add_event(
                    conn, aid, "new_live_host", "medium",
                    f"New live host: {host} [{hf['status']}]",
                    {"url": hf["url"], "title": hf["title"], "tech": hf["tech"], "server": hf["server"]},
                )
            elif still_resolves:
                add_event(
                    conn, aid, "new_resolved_host", "low", f"New resolved host: {host}",
                    {"ips": sorted(v for t, v in records if t in ("A", "AAAA")), "dns": records},
                )
        else:
            if added or removed:
                add_event(
                    conn, aid, "dns_change", "info", f"DNS changed: {host}",
                    {"added": sorted(added), "removed": sorted(removed)},
                )
            if http is None:
                if not still_resolves and old_status in ("live", "resolved"):
                    add_event(
                        conn, aid, "host_dead", "medium", f"Host no longer resolves: {host}",
                        {"previous_status": old_status, "removed": sorted(removed)},
                    )
                elif still_resolves and old_status == "live":
                    add_event(
                        conn, aid, "http_down", "medium", f"HTTP went down: {host}",
                        {"previous_http_status": old_http["http_status"], "resolves": True},
                    )
            else:
                if old_http["http_status"] is None and old_status in ("queued", "resolved", "dead", "passive", "new"):
                    add_event(
                        conn, aid, "host_came_alive", "medium",
                        f"Host is now live: {host} [{hf['status']}]",
                        {"url": hf["url"], "title": hf["title"], "tech": hf["tech"]},
                    )
                else:
                    changed = {
                        k: {"old": old_http[k], "new": new_http[k]}
                        for k in new_http if old_http[k] != new_http[k]
                    }
                    if changed:
                        add_event(
                            conn, aid, "http_change", "info", f"HTTP changed: {host}",
                            {"url": hf["url"], "changes": changed},
                        )
        http_changed = any(old_http[k] != new_http[k] for k in new_http)
        if http and (first_check or http_changed):
            conn.execute(
                "INSERT INTO http_snapshots(asset_id, checked_at, url, status_code, title, server, tech, "
                "content_length, tls_issuer, tls_not_after, cdn, waf) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    aid, now, hf["url"], hf["status"], hf["title"], hf["server"], hf["tech"],
                    hf["content_length"], hf["tls_issuer"], hf["tls_not_after"], hf["cdn"], hf["waf"],
                ),
            )
        resolved_ips = sorted(v for t, v in records if t in ("A", "AAAA"))
        conn.execute(
            """
            UPDATE assets SET status = ?, last_checked = ?, last_seen = CASE WHEN ? THEN ? ELSE last_seen END,
              resolved_ips = ?, http_url = ?, final_url = ?, http_status = ?, http_title = ?,
              http_tech = ?, http_server = ?, http_content_length = ?, tls_issuer = ?,
              tls_not_after = ?, cdn = ?, waf = ?
            WHERE id = ?
            """,
            (
                new_status, now, 1 if (still_resolves or http) else 0, now,
                json.dumps(resolved_ips) if resolved_ips else None,
                hf["url"], hf["url"], hf["status"], hf["title"], hf["tech"], hf["server"],
                hf["content_length"], hf["tls_issuer"], hf["tls_not_after"], hf["cdn"], hf["waf"], aid,
            ),
        )
        stats["live" if http else ("resolved" if still_resolves else "dead")] += 1
        if still_resolves:
            stats["dns_ok"] += 1
        if http:
            stats["http_ok"] += 1
        conn.commit()
    events_after = conn.execute("SELECT COUNT(*) AS c FROM events").fetchone()["c"]
    stats["events"] = events_after - events_before
    finish_run(conn, rid, "ok", stats)
    print(json.dumps(stats))
    return 0


# ---------------------------------------------------------------------------
# Nuclei scan
# ---------------------------------------------------------------------------
def extract_cves(info: dict, template_id: str) -> str | None:
    classification = info.get("classification") if isinstance(info.get("classification"), dict) else {}
    cves = classification.get("cve-id") or classification.get("cve_id") or []
    if isinstance(cves, str):
        cves = [cves]
    if not cves:
        cves = re.findall(r"CVE-\d{4}-\d{4,}", template_id.upper())
    clean = sorted({str(c).upper() for c in cves if str(c).strip()})
    return ",".join(clean) if clean else None


def cmd_nuclei(args) -> int:
    conn = db()
    init_schema(conn)
    rid = start_run(conn, "nuclei")
    batch = int(os.environ.get("NUCLEI_BATCH", "50"))
    days = int(os.environ.get("NUCLEI_RESCAN_DAYS", "7"))
    excluded_now = ignore_excluded_assets(conn, load_excludes())
    rows = conn.execute(
        """
        SELECT DISTINCT a.* FROM assets a
        JOIN asset_programs ap ON ap.asset_id = a.id
        JOIN programs p ON p.id = ap.program_id
        WHERE p.active = 1 AND a.status = 'live'
          AND (a.last_nuclei_at IS NULL OR a.last_nuclei_at < datetime('now', ?))
        ORDER BY (a.last_nuclei_at IS NOT NULL), a.id
        LIMIT ?
        """,
        (f"-{days} days", batch),
    ).fetchall()
    stats = {
        "candidates": len(rows), "ignored_excluded": excluded_now,
        "findings_seen": 0, "new_findings": 0, "events": 0,
    }
    if not rows:
        finish_run(conn, rid, "ok", stats)
        print(json.dumps(stats))
        return 0
    nuclei_bin = os.environ.get("NUCLEI_BIN", "nuclei")
    by_url: dict[str, int] = {}
    for r in rows:
        url = r["http_url"] or f"https://{r['host']}"
        by_url[url] = int(r["id"])
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as tf:
        tf.write("\n".join(by_url.keys()) + "\n")
        input_file = tf.name
    try:
        cmd = [
            nuclei_bin, "-silent", "-jsonl", "-l", input_file,
            "-severity", "low,medium,high,critical",
            "-etags", os.environ.get("NUCLEI_EXCLUDE_TAGS", "dos,fuzz,intrusive"),
            "-rl", os.environ.get("NUCLEI_RATE_LIMIT", "15"),
            "-c", os.environ.get("NUCLEI_CONCURRENCY", "5"),
            "-timeout", "10", "-retries", "1", "-ni", "-duc",
        ]
        # Curated template set by default so a Pi 4 is not overwhelmed by every
        # template on every live host. Set NUCLEI_TAGS=all to use all low+ templates,
        # or NUCLEI_TEMPLATES=/path/to/templates-or-tag-file for explicit templates.
        nuclei_tags = os.environ.get("NUCLEI_TAGS", "cve,exposure,takeover,config").strip()
        if nuclei_tags and nuclei_tags.lower() not in ("all", "*", "none"):
            cmd += ["-tags", nuclei_tags]
        for template in os.environ.get("NUCLEI_TEMPLATES", "").split(","):
            template = template.strip()
            if template:
                cmd += ["-t", template]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=int(os.environ.get("NUCLEI_TIMEOUT", "2400")))
        if proc.stderr.strip():
            print(proc.stderr[:2000], file=sys.stderr)
    except FileNotFoundError:
        finish_run(conn, rid, "error", {"error": "nuclei not found"})
        print("nuclei not found; check PATH", file=sys.stderr)
        return 1
    except subprocess.TimeoutExpired:
        finish_run(conn, rid, "error", {"error": "nuclei timeout"})
        print("nuclei timed out", file=sys.stderr)
        return 1
    finally:
        try:
            os.unlink(input_file)
        except OSError:
            pass
    now = utcnow()
    seen_assets: set[int] = set()
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        matched = str(obj.get("matched-at") or obj.get("url") or obj.get("host") or "")
        matched_host = urllib.parse.urlparse(matched if "://" in matched else "//" + matched).hostname or ""
        matched_host = normalize_host(matched_host)
        if not matched_host:
            continue
        arow = conn.execute("SELECT id FROM assets WHERE host = ?", (matched_host,)).fetchone()
        if not arow:
            # fall back to matching the original input URL's host
            host_guess = normalize_host(urllib.parse.urlparse(matched).hostname or "")
            if host_guess:
                arow = conn.execute("SELECT id FROM assets WHERE host = ?", (host_guess,)).fetchone()
        if not arow:
            continue
        aid = int(arow["id"])
        seen_assets.add(aid)
        template = str(obj.get("template-id") or obj.get("templateID") or "unknown")
        info = obj.get("info") if isinstance(obj.get("info"), dict) else {}
        name = str(info.get("name") or template)
        severity = str(info.get("severity") or "unknown").lower()
        cve_id = extract_cves(info, template)
        extracted = obj.get("extracted-results") or obj.get("matcher-name")
        if not isinstance(extracted, str):
            extracted = json.dumps(extracted) if extracted else None
        matched_at = matched[:1000]
        cur = conn.execute(
            "INSERT OR IGNORE INTO findings(asset_id, template_id, cve_id, name, severity, "
            "matched_at, extracted, first_seen, last_seen, status) VALUES(?,?,?,?,?,?,?,?,?,'new')",
            (aid, template[:200], cve_id, name[:300], severity, matched_at, extracted, now, now),
        )
        stats["findings_seen"] += 1
        if cur.rowcount == 1:
            stats["new_findings"] += 1
            add_event(
                conn, aid, "nuclei_finding", severity,
                f"[{severity.upper()}] {name} on {matched_host}",
                {"template": template, "cve": cve_id, "matched_at": matched_at, "extracted": extracted},
            )
        else:
            conn.execute(
                "UPDATE findings SET last_seen = ? WHERE asset_id = ? AND template_id = ? AND matched_at = ?",
                (now, aid, template[:200], matched_at),
            )
    conn.commit()
    for aid in {int(r["id"]) for r in rows}:
        conn.execute("UPDATE assets SET last_nuclei_at = ? WHERE id = ?", (now, aid))
    conn.commit()
    stats["events"] = stats["new_findings"]
    finish_run(conn, rid, "ok", stats)
    print(json.dumps(stats))
    return 0


# ---------------------------------------------------------------------------
# Notifications and digest
# ---------------------------------------------------------------------------
def send_discord(webhook: str, content: str) -> bool:
    payload = json.dumps({"content": content[:1900], "allowed_mentions": {"parse": []}}).encode()
    for attempt in (1, 2):
        req = urllib.request.Request(
            webhook, data=payload,
            headers={"Content-Type": "application/json", "User-Agent": "bbrecon/1.0"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                resp.read()
            return True
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt == 1:
                wait = 2.0
                try:
                    wait = float(json.loads(exc.read()).get("retry_after", wait))
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(min(wait, 30) + 0.2)
                continue
            print(f"[notify] Discord HTTP {exc.code}: {exc.reason}", file=sys.stderr)
            return False
        except Exception as exc:  # noqa: BLE001
            print(f"[notify] Discord error: {exc}", file=sys.stderr)
            return False
    return False


def send_ntfy(topic_url: str, message: str, title: str, severity: str) -> bool:
    priority = "high" if severity in ("high", "critical") else ("low" if severity in ("info", "low") else "default")
    req = urllib.request.Request(
        topic_url, data=message.encode("utf-8"),
        headers={
            "Title": title[:200],
            "Priority": priority,
            "Tags": "satellite" if severity == "info" else "warning",
            "User-Agent": "bbrecon/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"[notify] ntfy error: {exc}", file=sys.stderr)
        return False


def broadcast(message: str, title: str = "BBRecon", severity: str = "info") -> bool:
    webhook = os.environ.get("BBRECON_DISCORD_WEBHOOK", "").strip()
    ntfy = os.environ.get("NTFY_URL", "").strip()
    if not webhook and not ntfy:
        return False
    ok = True
    if webhook:
        ok = send_discord(webhook, message) and ok
    if ntfy:
        ok = send_ntfy(ntfy, message, title, severity) and ok
    return ok


def cmd_notify(args) -> int:
    load_env_file()
    conn = db()
    threshold = SEVERITY_ORDER.get(getattr(args, "min_severity", None) or "info", 0)
    candidates = conn.execute(
        "SELECT * FROM events WHERE notified_at IS NULL ORDER BY id ASC LIMIT 2000"
    ).fetchall()
    candidates = [r for r in candidates if SEVERITY_ORDER.get(str(r["severity"]).lower(), 0) >= threshold]
    candidates.sort(key=lambda r: (-SEVERITY_ORDER.get(str(r["severity"]).lower(), 0), r["id"]))
    rows = candidates[:100]
    if not rows:
        print("no un-notified events")
        return 0
    webhook = os.environ.get("BBRECON_DISCORD_WEBHOOK", "").strip()
    ntfy = os.environ.get("NTFY_URL", "").strip()
    if not webhook and not ntfy:
        print(f"{len(rows)} un-notified events; configure BBRECON_DISCORD_WEBHOOK and/or NTFY_URL")
        return 0
    delay = float(os.environ.get("NOTIFY_DELAY", "1.0"))
    sent = failed = 0
    for ev in rows:
        program = ""
        if ev["program_id"]:
            prow = conn.execute("SELECT name, platform FROM programs WHERE id = ?", (ev["program_id"],)).fetchone()
            if prow:
                program = f" ({prow['name']} / {prow['platform']})"
        detail = ev["detail"] or ""
        if len(detail) > 1500:
            detail = detail[:1500] + "…"
        msg = (
            f"[{str(ev['severity']).upper()}] {ev['title']}{program}\n"
            f"{ev['created_at']} UTC · {ev['event_type']}\n{detail}"
        ).strip()
        ok = broadcast(msg, title=f"BBRecon {ev['event_type']}", severity=str(ev["severity"]))
        if ok:
            conn.execute("UPDATE events SET notified_at = ? WHERE id = ?", (utcnow(), ev["id"]))
            conn.commit()
            sent += 1
        else:
            failed += 1
        if delay:
            time.sleep(delay)
    print(json.dumps({"sent": sent, "failed": failed}))
    return 0 if failed == 0 else 1


def cmd_digest(args) -> int:
    load_env_file()
    conn = db()
    init_schema(conn)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    report_path = BBRECON_HOME / "reports" / f"digest-{today}.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    counts = {
        "programs": conn.execute("SELECT COUNT(*) AS c FROM programs").fetchone()["c"],
        "active_programs": conn.execute("SELECT COUNT(*) AS c FROM programs WHERE active = 1").fetchone()["c"],
        "assets": conn.execute("SELECT COUNT(*) AS c FROM assets").fetchone()["c"],
        "live": conn.execute("SELECT COUNT(*) AS c FROM assets WHERE status = 'live'").fetchone()["c"],
        "findings": conn.execute("SELECT COUNT(*) AS c FROM findings").fetchone()["c"],
        "cves": conn.execute("SELECT COUNT(*) AS c FROM findings WHERE cve_id IS NOT NULL AND cve_id != ''").fetchone()["c"],
    }
    new_assets = conn.execute(
        "SELECT a.host, a.status, a.http_status, a.http_title, "
        "(SELECT GROUP_CONCAT(DISTINCT p.name) FROM asset_programs ap JOIN programs p ON p.id = ap.program_id WHERE ap.asset_id = a.id) AS programs, "
        "(SELECT GROUP_CONCAT(DISTINCT s.source) FROM asset_sources s WHERE s.asset_id = a.id) AS sources "
        "FROM assets a WHERE a.first_seen >= datetime('now', '-24 hours') ORDER BY a.first_seen DESC LIMIT 40"
    ).fetchall()
    new_findings = conn.execute(
        "SELECT f.severity, f.cve_id, f.template_id, f.name, f.matched_at, a.host, "
        "(SELECT GROUP_CONCAT(DISTINCT p.name) FROM asset_programs ap JOIN programs p ON p.id = ap.program_id WHERE ap.asset_id = a.id) AS programs "
        "FROM findings f JOIN assets a ON a.id = f.asset_id "
        "WHERE f.first_seen >= datetime('now', '-24 hours') ORDER BY "
        "CASE f.severity WHEN 'critical' THEN 5 WHEN 'high' THEN 4 WHEN 'medium' THEN 3 WHEN 'low' THEN 2 ELSE 1 END DESC LIMIT 40"
    ).fetchall()
    events_24h = conn.execute(
        "SELECT COUNT(*) AS c FROM events WHERE created_at >= datetime('now', '-24 hours')"
    ).fetchone()["c"]
    runs = conn.execute(
        "SELECT kind, started_at, finished_at, status, stats FROM runs "
        "WHERE started_at >= datetime('now', '-24 hours') ORDER BY id DESC LIMIT 20"
    ).fetchall()
    lines = [
        f"# BBRecon digest — {today}",
        "",
        f"Generated: {utcnow()} UTC",
        "",
        "## Counts",
        "",
        f"- Programs: {counts['programs']} total, {counts['active_programs']} active",
        f"- Assets: {counts['assets']} total, {counts['live']} live",
        f"- Findings: {counts['findings']} total, {counts['cves']} with CVE IDs",
        f"- Events in last 24h: {events_24h}",
        "",
        f"## New assets (last 24h, up to 40)",
        "",
        "| Host | Status | HTTP | Title | Sources | Programs |",
        "|---|---|---|---|---|---|",
    ]
    for r in new_assets:
        title = (r["http_title"] or "").replace("|", "/")[:80]
        lines.append(
            f"| {r['host']} | {r['status']} | {r['http_status'] or ''} | {title} | {r['sources'] or ''} | {(r['programs'] or '')[:100]} |"
        )
    lines += ["", "## New findings (last 24h, up to 40)", ""]
    if new_findings:
        lines += ["| Severity | CVE | Template | Host | Program |", "|---|---|---|---|---|"]
        for f in new_findings:
            lines.append(
                f"| {f['severity']} | {f['cve_id'] or ''} | {f['template_id']} | {f['host']} | {(f['programs'] or '')[:80]} |"
            )
    else:
        lines.append("No new findings.")
    lines += ["", "## Pipeline runs (last 24h)", "", "| Kind | Started | Finished | Status | Stats |", "|---|---|---|---|---|"]
    for r in runs:
        lines.append(
            f"| {r['kind']} | {r['started_at']} | {r['finished_at'] or ''} | {r['status']} | {(r['stats'] or '')[:120]} |"
        )
    text = "\n".join(lines) + "\n"
    report_path.write_text(text)
    print(f"wrote {report_path}")
    if args.send:
        summary = (
            f"BBRecon daily digest {today}: {counts['active_programs']} active programs, "
            f"{counts['assets']} assets ({counts['live']} live), {events_24h} events/24h, "
            f"{len(new_findings)} new findings/24h. Report: {report_path}"
        )
        if broadcast(summary, title="BBRecon daily digest", severity="info"):
            print("digest sent")
        else:
            print("digest not sent (no notification channels configured or send failed)")
    return 0


def cmd_stats(args) -> int:
    conn = db()
    init_schema(conn)
    out = {}
    queries = {
        "programs": "SELECT COUNT(*) AS c FROM programs",
        "active_programs": "SELECT COUNT(*) AS c FROM programs WHERE active = 1",
        "assets": "SELECT COUNT(*) AS c FROM assets",
        "queued": "SELECT COUNT(*) AS c FROM assets WHERE status = 'queued'",
        "live": "SELECT COUNT(*) AS c FROM assets WHERE status = 'live'",
        "resolved": "SELECT COUNT(*) AS c FROM assets WHERE status = 'resolved'",
        "dead": "SELECT COUNT(*) AS c FROM assets WHERE status = 'dead'",
        "findings": "SELECT COUNT(*) AS c FROM findings",
        "cve_findings": "SELECT COUNT(*) AS c FROM findings WHERE cve_id IS NOT NULL AND cve_id != ''",
        "events": "SELECT COUNT(*) AS c FROM events",
        "unnotified_events": "SELECT COUNT(*) AS c FROM events WHERE notified_at IS NULL",
    }
    for name, sql in queries.items():
        out[name] = conn.execute(sql).fetchone()["c"]
    out["sources"] = {
        r["source"]: r["c"]
        for r in conn.execute("SELECT source, COUNT(*) AS c FROM asset_sources GROUP BY source ORDER BY c DESC").fetchall()
    }
    print(json.dumps(out, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="BBRecon pipeline")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init-db").set_defaults(func=cmd_init_db)
    sub.add_parser("sync-programs").set_defaults(func=cmd_sync_programs)
    sp = sub.add_parser("set-active")
    sp.add_argument("pattern")
    sp.add_argument("--off", action="store_true")
    sp.add_argument("--all", action="store_true", help="apply to every matched program")
    sp.set_defaults(func=cmd_set_active)
    sub.add_parser("ingest-ct").set_defaults(func=cmd_ingest_ct)
    sub.add_parser("umbrella").set_defaults(func=cmd_umbrella)
    sub.add_parser("passive").set_defaults(func=cmd_passive)
    sub.add_parser("enrich").set_defaults(func=cmd_enrich)
    sub.add_parser("nuclei").set_defaults(func=cmd_nuclei)
    nt = sub.add_parser("notify")
    nt.add_argument("--min-severity", choices=list(SEVERITY_ORDER), default="info")
    nt.set_defaults(func=cmd_notify)
    dg = sub.add_parser("digest")
    dg.add_argument("--send", action="store_true")
    dg.set_defaults(func=cmd_digest)
    sub.add_parser("stats").set_defaults(func=cmd_stats)
    return p


def main() -> int:
    load_env_file()
    args = build_parser().parse_args()
    return int(args.func(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
```

#### `~/bbrecon/dashboard/__init__.py`

```python
# intentionally empty (marks a Python package)
```

#### `~/bbrecon/dashboard/app.py`

```python
#!/usr/bin/env python3
"""BBRecon read-only dashboard (Flask + Jinja2, served by waitress).

Run locally:
  BBRECON_HOME=~/bbrecon python3 ~/bbrecon/dashboard/app.py
Or via waitress (production on the Pi):
  waitress-serve --listen=0.0.0.0:8080 --threads=6 dashboard.app:app

Environment:
  BBRECON_HOME             default ~/bbrecon (DB is $BBRECON_HOME/data/recon.db)
  DASHBOARD_USER           optional HTTP Basic auth username
  DASHBOARD_PASSWORD       optional HTTP Basic auth password (set BOTH to enable)
"""
from __future__ import annotations

import hmac
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, Response, abort, g, render_template, request, url_for

BASE_DIR = Path(__file__).resolve().parent
BBRECON_HOME = Path(os.environ.get("BBRECON_HOME", Path.home() / "bbrecon"))
DB_PATH = Path(os.environ.get("BBRECON_DB", BBRECON_HOME / "data" / "recon.db"))

SEVERITIES = ("critical", "high", "medium", "low", "info", "unknown")
SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4, "unknown": 5}
STATUSES = ("live", "resolved", "dead", "queued", "passive", "new", "ignored")
CVE_RE = re.compile(r"^CVE-\d{4}-\d{4,}$", re.I)

app = Flask(__name__)
app.config["JSON_SORT_KEYS"] = False


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------
def get_db() -> sqlite3.Connection:
    if "db" not in g:
        if not DB_PATH.exists():
            raise RuntimeError(f"database not found: {DB_PATH}")
        conn = sqlite3.connect(str(DB_PATH), timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        g.db = conn
    return g.db


@app.teardown_appcontext
def close_db(_exc) -> None:
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def rows(sql: str, params=()) -> list[sqlite3.Row]:
    return get_db().execute(sql, params).fetchall()


def one(sql: str, params=()):
    return get_db().execute(sql, params).fetchone()


def scalar(sql: str, params=()) -> int:
    row = one(sql, params)
    return int(row[0]) if row and row[0] is not None else 0


def page_args(default_size: int = 100, max_size: int = 500) -> tuple[int, int, int]:
    try:
        page = max(1, int(request.args.get("page", "1")))
    except ValueError:
        page = 1
    try:
        size = int(request.args.get("size", default_size))
    except ValueError:
        size = default_size
    size = max(10, min(max_size, size))
    return page, size, (page - 1) * size


def pagination(total: int, page: int, size: int) -> dict:
    pages = max(1, (total + size - 1) // size)
    args = request.args.to_dict(flat=True)
    args.pop("page", None)

    def page_url(n: int) -> str:
        q = dict(args)
        q["page"] = n
        return url_for(request.endpoint, **(request.view_args or {}), **q)

    return {
        "page": page,
        "pages": pages,
        "size": size,
        "total": total,
        "has_prev": page > 1,
        "has_next": page < pages,
        "prev_url": page_url(page - 1) if page > 1 else None,
        "next_url": page_url(page + 1) if page < pages else None,
    }


# ---------------------------------------------------------------------------
# Templating helpers
# ---------------------------------------------------------------------------
@app.template_filter("sev_class")
def sev_class(value) -> str:
    v = str(value or "unknown").lower()
    return v if v in SEVERITY_ORDER else "unknown"


@app.template_filter("status_class")
def status_class(value) -> str:
    v = str(value or "").lower()
    return v if v in STATUSES else "unknown"


@app.template_filter("json_list")
def json_list(value) -> list[str]:
    if not value:
        return []
    if isinstance(value, (list, tuple)):
        return [str(x) for x in value]
    try:
        obj = json.loads(value)
    except (TypeError, ValueError):
        return [str(value)]
    if isinstance(obj, list):
        return [str(x) for x in obj]
    if isinstance(obj, dict):
        return [f"{k}: {v}" for k, v in obj.items()]
    return [str(obj)]


@app.template_filter("pretty_json")
def pretty_json(value) -> str:
    if not value:
        return ""
    try:
        return json.dumps(json.loads(value), indent=2, sort_keys=True)
    except (TypeError, ValueError):
        return str(value)


@app.context_processor
def inject_globals():
    now = datetime.now(timezone.utc)
    return {"now_utc": now, "DB_PATH_STR": str(DB_PATH), "CVE_RE": CVE_RE}


@app.before_request
def basic_auth():
    user = os.environ.get("DASHBOARD_USER", "")
    password = os.environ.get("DASHBOARD_PASSWORD", "")
    if not user or not password:
        return None
    auth = request.authorization
    ok = bool(
        auth
        and auth.type == "basic"
        and hmac.compare_digest(str(auth.username or ""), user)
        and hmac.compare_digest(str(auth.password or ""), password)
    )
    if ok:
        return None
    return Response(
        "Authentication required.", 401,
        {"WWW-Authenticate": 'Basic realm="BBRecon Dashboard", charset="UTF-8"'},
    )


@app.after_request
def security_headers(resp: Response) -> Response:
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "base-uri 'none'; form-action 'self'",
    )
    return resp


# ---------------------------------------------------------------------------
# Shared search helpers
# ---------------------------------------------------------------------------
def program_search_where(q: str, status: str = "all") -> tuple[str, list, list[str]]:
    """Return (WHERE clause, params, notes). q matches name/url, scope apex, host, CVE, finding."""
    clauses: list[str] = []
    params: list = []
    notes: list[str] = []
    if status == "active":
        clauses.append("p.active = 1")
    elif status == "inactive":
        clauses.append("p.active = 0")
    if q:
        like = f"%{q}%"
        clauses.append(
            "("
            "lower(p.name) LIKE lower(?) OR lower(p.platform) LIKE lower(?) OR lower(p.url) LIKE lower(?) "
            "OR EXISTS (SELECT 1 FROM program_scopes s WHERE s.program_id = p.id AND lower(s.apex) LIKE lower(?)) "
            "OR EXISTS (SELECT 1 FROM asset_programs ap JOIN assets a ON a.id = ap.asset_id "
            "           WHERE ap.program_id = p.id AND lower(a.host) LIKE lower(?)) "
            "OR EXISTS (SELECT 1 FROM asset_programs ap JOIN assets a ON a.id = ap.asset_id "
            "           JOIN findings f ON f.asset_id = a.id WHERE ap.program_id = p.id "
            "           AND (lower(f.cve_id) LIKE lower(?) OR lower(f.template_id) LIKE lower(?) "
            "                OR lower(COALESCE(f.name, '')) LIKE lower(?))) "
            "OR EXISTS (SELECT 1 FROM asset_programs ap JOIN assets a ON a.id = ap.asset_id "
            "           WHERE ap.program_id = p.id AND lower(COALESCE(a.http_tech, '')) LIKE lower(?))"
            ")"
        )
        params += [like] * 9
        if CVE_RE.match(q.strip()):
            notes.append(f"Interpreted as CVE identifier: {q.strip().upper()}")
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    return where, params, notes


def program_rows(q: str, status: str, limit: int, offset: int) -> list[sqlite3.Row]:
    where, params, _ = program_search_where(q, status)
    sql = f"""
        SELECT p.*,
          (SELECT COUNT(*) FROM program_scopes s WHERE s.program_id = p.id) AS scope_count,
          (SELECT COUNT(*) FROM asset_programs ap WHERE ap.program_id = p.id) AS asset_count,
          (SELECT COUNT(*) FROM asset_programs ap JOIN assets a ON a.id = ap.asset_id
            WHERE ap.program_id = p.id AND a.status = 'live') AS live_count,
          (SELECT COUNT(*) FROM asset_programs ap JOIN findings f ON f.asset_id = ap.asset_id
            WHERE ap.program_id = p.id) AS finding_count,
          (SELECT GROUP_CONCAT(apex, ', ') FROM (
              SELECT apex FROM program_scopes s2 WHERE s2.program_id = p.id ORDER BY apex LIMIT 6
          )) AS sample_scopes
        FROM programs p
        {where}
        ORDER BY p.active DESC, p.name COLLATE NOCASE, p.platform, p.id
        LIMIT ? OFFSET ?
    """
    return rows(sql, params + [limit, offset])


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.route("/")
def overview():
    counts = {
        "programs": scalar("SELECT COUNT(*) FROM programs"),
        "active_programs": scalar("SELECT COUNT(*) FROM programs WHERE active = 1"),
        "assets": scalar("SELECT COUNT(*) FROM assets"),
        "live": scalar("SELECT COUNT(*) FROM assets WHERE status = 'live'"),
        "resolved": scalar("SELECT COUNT(*) FROM assets WHERE status = 'resolved'"),
        "dead": scalar("SELECT COUNT(*) FROM assets WHERE status = 'dead'"),
        "queued": scalar("SELECT COUNT(*) FROM assets WHERE status = 'queued'"),
        "findings": scalar("SELECT COUNT(*) FROM findings"),
        "cves": scalar("SELECT COUNT(DISTINCT cve_id) FROM findings WHERE cve_id IS NOT NULL AND cve_id != ''"),
        "events_24h": scalar("SELECT COUNT(*) FROM events WHERE created_at >= datetime('now', '-24 hours')"),
    }
    severity_counts = rows(
        "SELECT severity, COUNT(*) AS c FROM findings GROUP BY severity "
        "ORDER BY CASE lower(severity) WHEN 'critical' THEN 0 WHEN 'high' THEN 1 "
        "WHEN 'medium' THEN 2 WHEN 'low' THEN 3 WHEN 'info' THEN 4 ELSE 5 END"
    )
    source_counts = rows(
        "SELECT source, COUNT(*) AS c FROM asset_sources GROUP BY source ORDER BY c DESC"
    )
    recent_events = rows(
        "SELECT e.*, a.host, p.name AS program_name, p.platform FROM events e "
        "LEFT JOIN assets a ON a.id = e.asset_id LEFT JOIN programs p ON p.id = e.program_id "
        "ORDER BY e.id DESC LIMIT 20"
    )
    top_findings = rows(
        "SELECT f.*, a.host FROM findings f JOIN assets a ON a.id = f.asset_id "
        "ORDER BY CASE lower(f.severity) WHEN 'critical' THEN 0 WHEN 'high' THEN 1 "
        "WHEN 'medium' THEN 2 WHEN 'low' THEN 3 WHEN 'info' THEN 4 ELSE 5 END, f.id DESC LIMIT 10"
    )
    runs = rows("SELECT * FROM runs ORDER BY id DESC LIMIT 12")
    active_programs = rows(
        "SELECT p.*, (SELECT COUNT(*) FROM asset_programs ap WHERE ap.program_id = p.id) AS asset_count "
        "FROM programs p WHERE p.active = 1 ORDER BY p.name COLLATE NOCASE LIMIT 12"
    )
    return render_template(
        "overview.html", counts=counts, severity_counts=severity_counts, source_counts=source_counts,
        recent_events=recent_events, top_findings=top_findings, runs=runs, active_programs=active_programs,
    )


@app.route("/programs")
def programs():
    q = (request.args.get("q") or "").strip()
    status = request.args.get("status") or "all"
    if status not in ("all", "active", "inactive"):
        status = "all"
    page, size, offset = page_args(50, 200)
    where, params, notes = program_search_where(q, status)
    total = scalar(f"SELECT COUNT(*) FROM programs p {where}", params)
    items = program_rows(q, status, size, offset)
    return render_template(
        "programs.html", programs=items, q=q, status=status, notes=notes,
        pagination=pagination(total, page, size),
    )


@app.route("/program/<int:pid>")
def program_detail(pid: int):
    program = one("SELECT * FROM programs WHERE id = ?", (pid,))
    if not program:
        abort(404)
    scopes = rows("SELECT apex FROM program_scopes WHERE program_id = ? ORDER BY apex", (pid,))
    assets = rows(
        "SELECT a.*, "
        "(SELECT GROUP_CONCAT(DISTINCT s.source) FROM asset_sources s WHERE s.asset_id = a.id) AS sources "
        "FROM asset_programs ap JOIN assets a ON a.id = ap.asset_id "
        "WHERE ap.program_id = ? ORDER BY a.last_seen DESC, a.id DESC LIMIT 500",
        (pid,),
    )
    findings = rows(
        "SELECT f.*, a.host FROM findings f JOIN assets a ON a.id = f.asset_id "
        "JOIN asset_programs ap ON ap.asset_id = a.id WHERE ap.program_id = ? "
        "ORDER BY CASE lower(f.severity) WHEN 'critical' THEN 0 WHEN 'high' THEN 1 "
        "WHEN 'medium' THEN 2 WHEN 'low' THEN 3 WHEN 'info' THEN 4 ELSE 5 END, f.id DESC LIMIT 300",
        (pid,),
    )
    events = rows(
        "SELECT e.*, a.host FROM events e LEFT JOIN assets a ON a.id = e.asset_id "
        "WHERE e.program_id = ? OR e.asset_id IN (SELECT asset_id FROM asset_programs WHERE program_id = ?) "
        "ORDER BY e.id DESC LIMIT 100",
        (pid, pid),
    )
    stats = {
        "scopes": len(scopes),
        "assets": scalar("SELECT COUNT(*) FROM asset_programs WHERE program_id = ?", (pid,)),
        "live": scalar(
            "SELECT COUNT(*) FROM asset_programs ap JOIN assets a ON a.id = ap.asset_id "
            "WHERE ap.program_id = ? AND a.status = 'live'", (pid,)
        ),
        "findings": scalar(
            "SELECT COUNT(*) FROM findings f JOIN asset_programs ap ON ap.asset_id = f.asset_id "
            "WHERE ap.program_id = ?", (pid,)
        ),
        "cves": scalar(
            "SELECT COUNT(DISTINCT f.cve_id) FROM findings f JOIN asset_programs ap ON ap.asset_id = f.asset_id "
            "WHERE ap.program_id = ? AND f.cve_id IS NOT NULL AND f.cve_id != ''", (pid,)
        ),
    }
    return render_template(
        "program_detail.html", program=program, scopes=scopes, assets=assets, findings=findings,
        events=events, stats=stats,
    )


@app.route("/search")
def search():
    q = (request.args.get("q") or "").strip()
    if not q:
        return render_template("search.html", q=q, program_results=[], asset_results=[], finding_results=[])
    like = f"%{q}%"
    program_where, program_params, notes = program_search_where(q, "all")
    program_results = rows(
        f"""
        SELECT p.*,
          (SELECT COUNT(*) FROM program_scopes s WHERE s.program_id = p.id) AS scope_count,
          (SELECT COUNT(*) FROM asset_programs ap WHERE ap.program_id = p.id) AS asset_count,
          (SELECT COUNT(*) FROM asset_programs ap WHERE ap.program_id = p.id) AS live_count,
          (SELECT COUNT(*) FROM asset_programs ap JOIN findings f ON f.asset_id = ap.asset_id
            WHERE ap.program_id = p.id) AS finding_count,
          (SELECT GROUP_CONCAT(apex, ', ') FROM (
              SELECT apex FROM program_scopes s2 WHERE s2.program_id = p.id ORDER BY apex LIMIT 6
          )) AS sample_scopes
        FROM programs p {program_where}
        ORDER BY p.active DESC, p.name COLLATE NOCASE LIMIT 60
        """,
        program_params,
    )
    asset_results = rows(
        "SELECT a.*, (SELECT GROUP_CONCAT(DISTINCT p.name) FROM asset_programs ap "
        "JOIN programs p ON p.id = ap.program_id WHERE ap.asset_id = a.id) AS program_names "
        "FROM assets a WHERE lower(a.host) LIKE lower(?) OR lower(COALESCE(a.http_title, '')) LIKE lower(?) "
        "OR lower(COALESCE(a.http_tech, '')) LIKE lower(?) "
        "ORDER BY CASE a.status WHEN 'live' THEN 0 WHEN 'resolved' THEN 1 ELSE 2 END, a.last_seen DESC LIMIT 80",
        (like, like, like),
    )
    finding_results = rows(
        "SELECT f.*, a.host, "
        "(SELECT GROUP_CONCAT(DISTINCT p.name) FROM asset_programs ap JOIN programs p ON p.id = ap.program_id "
        " WHERE ap.asset_id = a.id) AS program_names "
        "FROM findings f JOIN assets a ON a.id = f.asset_id "
        "WHERE lower(COALESCE(f.cve_id, '')) LIKE lower(?) OR lower(f.template_id) LIKE lower(?) "
        "OR lower(COALESCE(f.name, '')) LIKE lower(?) OR lower(a.host) LIKE lower(?) "
        "ORDER BY CASE lower(f.severity) WHEN 'critical' THEN 0 WHEN 'high' THEN 1 "
        "WHEN 'medium' THEN 2 WHEN 'low' THEN 3 WHEN 'info' THEN 4 ELSE 5 END, f.id DESC LIMIT 80",
        (like, like, like, like),
    )
    return render_template(
        "search.html", q=q, notes=notes, program_results=program_results,
        asset_results=asset_results, finding_results=finding_results,
    )


@app.route("/subdomains")
def subdomains():
    q = (request.args.get("q") or "").strip()
    status = request.args.get("status") or ""
    program_id = request.args.get("program_id") or ""
    source = (request.args.get("source") or "").strip()
    page, size, offset = page_args(100, 500)
    joins: list[str] = []
    clauses: list[str] = []
    params: list = []
    if q:
        clauses.append("lower(a.host) LIKE lower(?)")
        params.append(f"%{q}%")
    if status in STATUSES:
        clauses.append("a.status = ?")
        params.append(status)
    if "program_id" in request.args and program_id:
        try:
            pid = int(program_id)
        except ValueError:
            pid = 0
        joins.append("JOIN asset_programs apf ON apf.asset_id = a.id AND apf.program_id = ?")
        params.append(pid)
    if source:
        joins.append(
            "JOIN (SELECT asset_id FROM asset_sources WHERE lower(source) = lower(?)) asf ON asf.asset_id = a.id"
        )
        params.append(source)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    base_from = " FROM assets a " + " ".join(joins) + where
    total = scalar(f"SELECT COUNT(DISTINCT a.id) {base_from}", params)
    items = rows(
        f"""
        SELECT a.*,
          (SELECT GROUP_CONCAT(DISTINCT p.name) FROM asset_programs ap JOIN programs p ON p.id = ap.program_id
            WHERE ap.asset_id = a.id) AS program_names,
          (SELECT GROUP_CONCAT(DISTINCT s.source) FROM asset_sources s WHERE s.asset_id = a.id) AS sources
        {base_from}
        ORDER BY CASE a.status WHEN 'live' THEN 0 WHEN 'resolved' THEN 1 WHEN 'queued' THEN 2
                  WHEN 'dead' THEN 3 ELSE 4 END, a.last_seen DESC, a.id DESC
        LIMIT ? OFFSET ?
        """,
        params + [size, offset],
    )
    all_programs = rows("SELECT id, name, platform, active FROM programs ORDER BY active DESC, name COLLATE NOCASE")
    sources = rows("SELECT DISTINCT source FROM asset_sources ORDER BY source")
    return render_template(
        "subdomains.html", assets=items, q=q, status=status, program_id=str(program_id),
        source=source, programs=all_programs, sources=[r["source"] for r in sources],
        pagination=pagination(total, page, size),
    )


@app.route("/findings")
@app.route("/cves")
def findings():
    q = (request.args.get("q") or "").strip()
    severity = (request.args.get("severity") or "").lower()
    program_id = request.args.get("program_id") or ""
    page, size, offset = page_args(100, 500)
    clauses: list[str] = []
    params: list = []
    if q:
        like = f"%{q}%"
        clauses.append(
            "(lower(COALESCE(f.cve_id, '')) LIKE lower(?) OR lower(f.template_id) LIKE lower(?) "
            "OR lower(COALESCE(f.name, '')) LIKE lower(?) OR lower(a.host) LIKE lower(?))"
        )
        params += [like, like, like, like]
    if severity in SEVERITIES:
        clauses.append("lower(f.severity) = ?")
        params.append(severity)
    join_program = ""
    if "program_id" in request.args and program_id:
        try:
            pid = int(program_id)
        except ValueError:
            pid = 0
        join_program = "JOIN asset_programs apf ON apf.asset_id = f.asset_id AND apf.program_id = ?"
        params.append(pid)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    base_from = " FROM findings f JOIN assets a ON a.id = f.asset_id " + join_program + where
    total = scalar(f"SELECT COUNT(DISTINCT f.id) {base_from}", params)
    items = rows(
        f"""
        SELECT f.*, a.host, a.status AS asset_status, a.http_url,
          (SELECT GROUP_CONCAT(DISTINCT p.name) FROM asset_programs ap JOIN programs p ON p.id = ap.program_id
            WHERE ap.asset_id = a.id) AS program_names
        {base_from}
        ORDER BY CASE lower(f.severity) WHEN 'critical' THEN 0 WHEN 'high' THEN 1
                 WHEN 'medium' THEN 2 WHEN 'low' THEN 3 WHEN 'info' THEN 4 ELSE 5 END,
                 f.last_seen DESC, f.id DESC
        LIMIT ? OFFSET ?
        """,
        params + [size, offset],
    )
    all_programs = rows("SELECT id, name, platform, active FROM programs ORDER BY active DESC, name COLLATE NOCASE")
    return render_template(
        "findings.html", findings=items, q=q, severity=severity, program_id=str(program_id),
        programs=all_programs, severities=SEVERITIES, pagination=pagination(total, page, size),
    )


@app.route("/asset/<int:aid>")
def asset_detail(aid: int):
    asset = one("SELECT * FROM assets WHERE id = ?", (aid,))
    if not asset:
        abort(404)
    programs_for_asset = rows(
        "SELECT p.* FROM asset_programs ap JOIN programs p ON p.id = ap.program_id "
        "WHERE ap.asset_id = ? ORDER BY p.active DESC, p.name COLLATE NOCASE", (aid,)
    )
    sources = rows("SELECT * FROM asset_sources WHERE asset_id = ? ORDER BY source", (aid,))
    umbrella = one("SELECT * FROM umbrella_meta WHERE asset_id = ?", (aid,))
    dns_records = rows(
        "SELECT * FROM dns_records WHERE asset_id = ? ORDER BY active DESC, rtype, value", (aid,)
    )
    snapshots = rows(
        "SELECT * FROM http_snapshots WHERE asset_id = ? ORDER BY checked_at DESC, id DESC LIMIT 60", (aid,)
    )
    ports = rows("SELECT * FROM ports WHERE asset_id = ? ORDER BY active DESC, port", (aid,))
    asset_findings = rows(
        "SELECT * FROM findings WHERE asset_id = ? ORDER BY CASE lower(severity) WHEN 'critical' THEN 0 "
        "WHEN 'high' THEN 1 WHEN 'medium' THEN 2 WHEN 'low' THEN 3 WHEN 'info' THEN 4 ELSE 5 END, id DESC",
        (aid,),
    )
    asset_events = rows(
        "SELECT e.*, a.host, p.name AS program_name, p.platform FROM events e "
        "LEFT JOIN assets a ON a.id = e.asset_id LEFT JOIN programs p ON p.id = e.program_id "
        "WHERE e.asset_id = ? ORDER BY e.id DESC LIMIT 80", (aid,)
    )
    return render_template(
        "asset_detail.html", asset=asset, programs=programs_for_asset, sources=sources,
        umbrella=umbrella, dns_records=dns_records, snapshots=snapshots, ports=ports,
        findings=asset_findings, events=asset_events,
    )


@app.route("/events")
def events():
    severity = (request.args.get("severity") or "").lower()
    event_type = (request.args.get("event_type") or "").strip()
    q = (request.args.get("q") or "").strip()
    unnotified = request.args.get("unnotified") == "1"
    page, size, offset = page_args(100, 500)
    clauses: list[str] = []
    params: list = []
    if severity in SEVERITIES:
        clauses.append("lower(e.severity) = ?")
        params.append(severity)
    if event_type:
        clauses.append("e.event_type = ?")
        params.append(event_type)
    if q:
        like = f"%{q}%"
        clauses.append("(lower(e.title) LIKE lower(?) OR lower(COALESCE(e.detail, '')) LIKE lower(?) "
                       "OR lower(COALESCE(a.host, '')) LIKE lower(?))")
        params += [like, like, like]
    if unnotified:
        clauses.append("e.notified_at IS NULL")
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    base_from = " FROM events e LEFT JOIN assets a ON a.id = e.asset_id LEFT JOIN programs p ON p.id = e.program_id " + where
    total = scalar(f"SELECT COUNT(*) {base_from}", params)
    items = rows(
        f"""
        SELECT e.*, a.host, p.name AS program_name, p.platform
        {base_from}
        ORDER BY e.id DESC LIMIT ? OFFSET ?
        """,
        params + [size, offset],
    )
    event_types = rows("SELECT DISTINCT event_type FROM events ORDER BY event_type")
    return render_template(
        "events.html", events=items, severity=severity, event_type=event_type, q=q,
        unnotified=unnotified, event_types=[r["event_type"] for r in event_types],
        severities=SEVERITIES, pagination=pagination(total, page, size),
    )


@app.route("/api/health")
def api_health():
    try:
        counts = {
            "ok": True,
            "programs": scalar("SELECT COUNT(*) FROM programs"),
            "active_programs": scalar("SELECT COUNT(*) FROM programs WHERE active = 1"),
            "assets": scalar("SELECT COUNT(*) FROM assets"),
            "live": scalar("SELECT COUNT(*) FROM assets WHERE status = 'live'"),
            "findings": scalar("SELECT COUNT(*) FROM findings"),
            "events": scalar("SELECT COUNT(*) FROM events"),
        }
        return app.response_class(json.dumps(counts), mimetype="application/json")
    except Exception as exc:  # noqa: BLE001
        return app.response_class(
            json.dumps({"ok": False, "error": str(exc)}), status=503, mimetype="application/json"
        )


@app.errorhandler(404)
def not_found(_exc):
    return render_template("error.html", code=404, message="Not found"), 404


@app.errorhandler(500)
def server_error(_exc):
    return render_template("error.html", code=500, message="Server error"), 500


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8080, debug=False)
```

#### `~/bbrecon/dashboard/static/style.css`

```css
:root {
  --bg: #0b1020;
  --bg-2: #10172c;
  --panel: #121b33;
  --panel-2: #18233f;
  --border: #263454;
  --text: #e7ecf7;
  --muted: #93a0bc;
  --accent: #70d6ff;
  --accent-2: #8af0c5;
  --link: #8cc8ff;
  --critical: #ff5f7e;
  --high: #ff8a5b;
  --medium: #ffd166;
  --low: #6fd6ff;
  --info: #9aa8c7;
  --ok: #5ee6a8;
  --radius: 10px;
}
* { box-sizing: border-box; }
html { color-scheme: dark; }
body {
  margin: 0;
  font-family: ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
  font-size: 15px;
  line-height: 1.5;
  color: var(--text);
  background: linear-gradient(180deg, #0a0f1e 0%, #0c1224 45%, #0b1020 100%);
  min-height: 100vh;
}
a { color: var(--link); text-decoration: none; }
a:hover { text-decoration: underline; }
code, pre, .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace; }
code { font-size: 0.88em; color: #cfe4ff; background: rgba(112, 214, 255, 0.08); padding: 1px 5px; border-radius: 4px; }
pre { margin: 8px 0 0; padding: 10px 12px; background: #0a1022; border: 1px solid var(--border); border-radius: 8px; overflow: auto; max-height: 320px; font-size: 12px; white-space: pre-wrap; word-break: break-word; }
.wrap { width: min(1480px, calc(100% - 32px)); margin: 0 auto; }
.muted { color: var(--muted); }
.small { font-size: 12.5px; }
.num { text-align: right; font-variant-numeric: tabular-nums; }
.nowrap { white-space: nowrap; }
.wrap-json, .wrap { overflow-wrap: anywhere; word-break: break-word; }
.dim { opacity: 0.55; }
.empty { padding: 28px; text-align: center; color: var(--muted); background: var(--panel); border: 1px dashed var(--border); border-radius: var(--radius); }

/* header */
.topbar { position: sticky; top: 0; z-index: 20; background: rgba(9, 14, 29, 0.92); backdrop-filter: blur(10px); border-bottom: 1px solid var(--border); }
.topbar-inner { display: flex; align-items: center; gap: 22px; min-height: 62px; flex-wrap: wrap; padding: 10px 0; }
.brand { font-weight: 750; font-size: 18px; color: var(--text); letter-spacing: 0.2px; text-decoration: none !important; white-space: nowrap; }
.brand-mark { color: var(--accent); }
.nav { display: flex; gap: 4px; flex-wrap: wrap; }
.nav a { color: var(--muted); padding: 7px 11px; border-radius: 7px; font-size: 14px; font-weight: 550; }
.nav a:hover { color: var(--text); background: rgba(255, 255, 255, 0.05); text-decoration: none; }
.nav a.active { color: var(--text); background: rgba(112, 214, 255, 0.12); }
.global-search { margin-left: auto; display: flex; gap: 6px; flex: 1 1 280px; max-width: 470px; }
input[type="search"], input[type="text"], select {
  background: #0d152a; color: var(--text); border: 1px solid var(--border);
  border-radius: 7px; padding: 8px 10px; font: inherit; min-width: 0;
}
input[type="search"] { flex: 1 1 200px; }
input:focus, select:focus { outline: 2px solid rgba(112, 214, 255, 0.35); outline-offset: 1px; border-color: var(--accent); }
button, .button-link {
  background: #1d2b4d; color: var(--text); border: 1px solid #33466f;
  border-radius: 7px; padding: 8px 12px; font: inherit; font-weight: 600; cursor: pointer; white-space: nowrap;
  display: inline-block; text-decoration: none;
}
button:hover, .button-link:hover { background: #263861; text-decoration: none; }

main { padding: 26px 0 34px; }
.page-head { display: flex; align-items: flex-end; justify-content: space-between; gap: 18px; flex-wrap: wrap; margin-bottom: 18px; }
.page-head h1 { margin: 0 0 4px; font-size: 27px; letter-spacing: -0.4px; line-height: 1.2; }
.page-head p { margin: 0; max-width: 800px; }
.breadcrumb { margin: 0 0 10px; font-size: 13px; color: var(--muted); }
h2 { font-size: 17px; margin: 0 0 12px; letter-spacing: -0.15px; }
h3 { font-size: 14px; margin: 18px 0 8px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em; }
.head-actions { display: flex; gap: 8px; flex-wrap: wrap; }

/* panels and grids */
.panel { background: var(--panel); border: 1px solid var(--border); border-radius: var(--radius); padding: 18px; margin-bottom: 18px; }
.panel-head { display: flex; justify-content: space-between; align-items: baseline; gap: 12px; flex-wrap: wrap; }
.grid-2 { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 18px; align-items: start; }
.grid-2 > .panel { margin-bottom: 18px; }
.stat-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 14px; margin-bottom: 18px; }
.small-grid { grid-template-columns: repeat(5, minmax(0, 1fr)); }
.stat-card { display: flex; flex-direction: column; gap: 2px; background: var(--panel); border: 1px solid var(--border); border-radius: var(--radius); padding: 15px 16px; color: var(--text); text-decoration: none; }
a.stat-card:hover { border-color: #3f5a90; background: var(--panel-2); text-decoration: none; }
.stat-card.static:hover { border-color: var(--border); background: var(--panel); }
.stat-label { color: var(--muted); font-size: 12.5px; text-transform: uppercase; letter-spacing: 0.06em; }
.stat-value { font-size: 30px; font-weight: 750; line-height: 1.15; font-variant-numeric: tabular-nums; }
.small-grid .stat-value { font-size: 25px; }
.stat-sub { color: var(--muted); font-size: 12.5px; }

/* forms */
.inline-search { display: flex; gap: 6px; flex: 1 1 320px; max-width: 460px; }
.filter-bar { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; background: var(--panel); border: 1px solid var(--border); border-radius: var(--radius); padding: 12px; margin-bottom: 14px; }
.filter-bar input[type="search"] { flex: 1 1 260px; }
.filter-bar select { max-width: 260px; }
.filter-bar .check { display: flex; align-items: center; gap: 6px; color: var(--muted); font-size: 13px; white-space: nowrap; }
.big-search { display: flex; gap: 8px; margin-bottom: 16px; }
.big-search input { padding: 12px 14px; font-size: 16px; }
.big-search button { padding: 12px 18px; }
.notice { background: rgba(112, 214, 255, 0.08); border: 1px solid rgba(112, 214, 255, 0.28); color: #c9ecff; border-radius: 8px; padding: 9px 12px; margin: 0 0 12px; }
.hint { color: var(--muted); font-size: 13px; margin: 12px 0 0; }

/* tables */
.table-scroll { overflow-x: auto; border: 1px solid var(--border); border-radius: 8px; background: #0e162b; }
.panel > .table-scroll { border-color: #22304f; }
table.data { width: 100%; border-collapse: collapse; font-size: 13.5px; }
table.data th { text-align: left; font-size: 11.5px; text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted); background: #121c35; padding: 9px 10px; border-bottom: 1px solid var(--border); white-space: nowrap; }
table.data td { padding: 9px 10px; border-bottom: 1px solid rgba(38, 52, 84, 0.6); vertical-align: top; }
table.data tr:last-child td { border-bottom: 0; }
table.data tbody tr:hover { background: rgba(112, 214, 255, 0.035); }
table.compact td { padding: 7px 9px; }
table.data th.num, table.data td.num { text-align: right; }
.strong-link { font-weight: 650; }
.tech { color: #a9d8ff; font-size: 12.5px; }

/* badges, pills */
.badge { display: inline-block; padding: 1px 7px; border-radius: 999px; font-size: 11.5px; font-weight: 700; letter-spacing: 0.02em; line-height: 1.55; border: 1px solid transparent; white-space: nowrap; vertical-align: middle; }
.sev-critical { background: rgba(255, 95, 126, 0.16); color: var(--critical); border-color: rgba(255, 95, 126, 0.4); }
.sev-high { background: rgba(255, 138, 91, 0.15); color: var(--high); border-color: rgba(255, 138, 91, 0.4); }
.sev-medium { background: rgba(255, 209, 102, 0.13); color: var(--medium); border-color: rgba(255, 209, 102, 0.35); }
.sev-low { background: rgba(111, 214, 255, 0.13); color: var(--low); border-color: rgba(111, 214, 255, 0.35); }
.sev-info, .sev-unknown { background: rgba(154, 168, 199, 0.13); color: var(--info); border-color: rgba(154, 168, 199, 0.3); }
.badge.active, .badge.ok, .status-live { background: rgba(94, 230, 168, 0.13); color: var(--ok); border-color: rgba(94, 230, 168, 0.36); }
.status-resolved { background: rgba(112, 214, 255, 0.12); color: var(--accent); border-color: rgba(112, 214, 255, 0.32); }
.status-queued, .status-new { background: rgba(255, 209, 102, 0.12); color: var(--medium); border-color: rgba(255, 209, 102, 0.32); }
.status-passive { background: rgba(154, 168, 199, 0.12); color: var(--info); border-color: rgba(154, 168, 199, 0.28); }
.status-dead, .status-error, .status-ignored { background: rgba(255, 95, 126, 0.1); color: #ff9db1; border-color: rgba(255, 95, 126, 0.3); }
.badge.inactive { background: rgba(154, 168, 199, 0.1); color: var(--muted); border-color: rgba(154, 168, 199, 0.25); font-weight: 550; }
.badge.subtle { background: rgba(154, 168, 199, 0.1); color: var(--muted); border-color: rgba(154, 168, 199, 0.22); font-weight: 550; }
.pill-row { display: flex; gap: 7px; flex-wrap: wrap; align-items: center; }
.pill { display: inline-block; padding: 3px 9px; border-radius: 7px; background: #16223e; border: 1px solid #2a3b60; color: #cfdcf4; font-size: 12.5px; text-decoration: none; }
a.pill:hover { border-color: #48639a; text-decoration: none; color: #fff; }
.pill b { color: var(--accent); }

/* lists / kv / pagination */
.plain-list { margin: 0; padding: 0; list-style: none; }
.plain-list li { padding: 6px 0; border-bottom: 1px solid rgba(38, 52, 84, 0.55); display: flex; justify-content: space-between; gap: 10px; align-items: baseline; flex-wrap: wrap; }
.plain-list li:last-child { border-bottom: 0; }
.kv { display: grid; grid-template-columns: 170px minmax(0, 1fr); gap: 7px 14px; margin: 0; font-size: 13.5px; }
.kv dt { color: var(--muted); }
.kv dd { margin: 0; overflow-wrap: anywhere; }
.pagination { display: flex; justify-content: center; align-items: center; gap: 16px; margin: 16px 0; font-size: 13.5px; flex-wrap: wrap; }
.pagination .disabled { color: #5d6b89; }
.page-info { color: var(--muted); }
details { margin-top: 3px; }
summary { cursor: pointer; color: var(--muted); font-size: 12px; }
.footer { display: flex; justify-content: space-between; gap: 12px; flex-wrap: wrap; padding-top: 14px; padding-bottom: 26px; color: #7281a0; font-size: 12px; border-top: 1px solid rgba(38, 52, 84, 0.6); }
.error-panel { max-width: 560px; margin: 40px auto; text-align: center; }
.error-panel h1 { font-size: 46px; margin: 0; color: var(--accent); }

@media (max-width: 1050px) {
  .grid-2 { grid-template-columns: 1fr; }
  .stat-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .small-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .global-search { max-width: none; order: 5; flex-basis: 100%; }
}
@media (max-width: 640px) {
  .wrap { width: calc(100% - 20px); }
  .topbar-inner { gap: 10px; }
  .page-head h1 { font-size: 22px; }
  .small-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .kv { grid-template-columns: 1fr; gap: 2px; }
  .kv dd { margin-bottom: 9px; }
  .panel { padding: 13px; }
}
```

#### `~/bbrecon/dashboard/templates/base.html`

```html
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{% block title %}BBRecon{% endblock %} · BBRecon</title>
  <link rel="stylesheet" href="{{ url_for('static', filename='style.css') }}">
</head>
<body>
  <header class="topbar">
    <div class="wrap topbar-inner">
      <a class="brand" href="{{ url_for('overview') }}"><span class="brand-mark">◈</span> BBRecon</a>
      <nav class="nav" aria-label="Primary">
        <a href="{{ url_for('overview') }}" class="{% if request.endpoint == 'overview' %}active{% endif %}">Overview</a>
        <a href="{{ url_for('programs') }}" class="{% if request.endpoint in ('programs', 'program_detail') %}active{% endif %}">Programs</a>
        <a href="{{ url_for('subdomains') }}" class="{% if request.endpoint in ('subdomains', 'asset_detail') %}active{% endif %}">Subdomains</a>
        <a href="{{ url_for('findings') }}" class="{% if request.endpoint == 'findings' %}active{% endif %}">CVEs / findings</a>
        <a href="{{ url_for('events') }}" class="{% if request.endpoint == 'events' %}active{% endif %}">Events</a>
      </nav>
      <form class="global-search" action="{{ url_for('search') }}" method="get" role="search">
        <input type="search" name="q" value="{{ q if q is defined else '' }}" placeholder="Search programs, subdomain, CVE, tech…" aria-label="Global search">
        <button type="submit">Search</button>
      </form>
    </div>
  </header>

  <main class="wrap">
    {% block content %}{% endblock %}
  </main>

  <footer class="wrap footer">
    <span>BBRecon local dashboard · read-only</span>
    <span>DB: <code>{{ DB_PATH_STR }}</code></span>
    <span>{{ now_utc.strftime('%Y-%m-%d %H:%M UTC') }}</span>
  </footer>
</body>
</html>
```

#### `~/bbrecon/dashboard/templates/overview.html`

```html
{% extends "base.html" %}
{% block title %}Overview{% endblock %}
{% block content %}
<div class="page-head">
  <div>
    <h1>Overview</h1>
    <p class="muted">Always-on attack-surface state from CT logs, passive sources, Umbrella, DNS/HTTP probes and nuclei.</p>
  </div>
  <form class="inline-search" action="{{ url_for('search') }}" method="get">
    <input type="search" name="q" placeholder="CVE-2024-…, api.example.com, wordpress">
    <button type="submit">Search everything</button>
  </form>
</div>

<section class="stat-grid">
  <a class="stat-card" href="{{ url_for('programs', status='active') }}">
    <span class="stat-label">Active programs</span>
    <span class="stat-value">{{ counts.active_programs }}</span>
    <span class="stat-sub">{{ counts.programs }} total in scope registry</span>
  </a>
  <a class="stat-card" href="{{ url_for('subdomains', status='live') }}">
    <span class="stat-label">Live hosts</span>
    <span class="stat-value">{{ counts.live }}</span>
    <span class="stat-sub">{{ counts.assets }} assets total</span>
  </a>
  <a class="stat-card" href="{{ url_for('findings') }}">
    <span class="stat-label">Findings</span>
    <span class="stat-value">{{ counts.findings }}</span>
    <span class="stat-sub">{{ counts.cves }} distinct CVE IDs</span>
  </a>
  <a class="stat-card" href="{{ url_for('events') }}">
    <span class="stat-label">Events (24h)</span>
    <span class="stat-value">{{ counts.events_24h }}</span>
    <span class="stat-sub">{{ counts.queued }} queued · {{ counts.resolved }} resolved · {{ counts.dead }} dead</span>
  </a>
</section>

<div class="grid-2">
  <section class="panel">
    <h2>Findings by severity</h2>
    {% if severity_counts %}
      <div class="pill-row">
      {% for row in severity_counts %}
        <a class="badge sev-{{ row.severity|sev_class }}" href="{{ url_for('findings', severity=row.severity) }}">{{ row.severity }}: {{ row.c }}</a>
      {% endfor %}
      </div>
    {% else %}<p class="muted">No nuclei findings yet.</p>{% endif %}
    <h3>Discovery sources</h3>
    {% if source_counts %}
      <div class="pill-row">
      {% for row in source_counts %}
        <a class="pill" href="{{ url_for('subdomains', source=row.source) }}">{{ row.source }} <b>{{ row.c }}</b></a>
      {% endfor %}
      </div>
    {% else %}<p class="muted">No assets ingested. Run <code>ingest-ct</code> after activating programs.</p>{% endif %}
    <h3>Active programs</h3>
    {% if active_programs %}
      <ul class="plain-list">
      {% for p in active_programs %}
        <li>
          <a href="{{ url_for('program_detail', pid=p.id) }}">{{ p.name }}</a>
          <span class="muted small">{{ p.platform }} · {{ p.asset_count }} assets</span>
        </li>
      {% endfor %}
      </ul>
      <p><a href="{{ url_for('programs', status='active') }}">All active programs →</a></p>
    {% else %}
      <p class="muted">No active programs. Activate a shortlist from the CLI: <code>pipeline.py set-active &lt;name-or-url&gt;</code>.</p>
    {% endif %}
  </section>

  <section class="panel">
    <h2>Top findings</h2>
    {% if top_findings %}
    <div class="table-scroll">
    <table class="data compact">
      <thead><tr><th>Severity</th><th>Finding</th><th>Host</th><th>CVE</th></tr></thead>
      <tbody>
      {% for f in top_findings %}
        <tr>
          <td><span class="badge sev-{{ f.severity|sev_class }}">{{ f.severity }}</span></td>
          <td><code>{{ f.template_id }}</code><br><span class="small">{{ f.name }}</span></td>
          <td><a href="{{ url_for('asset_detail', aid=f.asset_id) }}">{{ f.host }}</a></td>
          <td class="small">{% if f.cve_id %}{% for cve in f.cve_id.split(',') %}<a href="https://nvd.nist.gov/vuln/detail/{{ cve|trim }}" target="_blank" rel="noopener noreferrer">{{ cve|trim }}</a>{% if not loop.last %}<br>{% endif %}{% endfor %}{% else %}—{% endif %}</td>
        </tr>
      {% endfor %}
      </tbody>
    </table>
    </div>
    {% else %}<p class="muted">No findings yet. The nuclei timer scans active-program live hosts after enrichment.</p>{% endif %}
  </section>
</div>

<section class="panel">
  <div class="panel-head">
    <h2>Recent events</h2>
    <a href="{{ url_for('events') }}">All events →</a>
  </div>
  {% include "_event_table.html" %}
</section>

<section class="panel">
  <h2>Recent pipeline runs</h2>
  {% if runs %}
  <div class="table-scroll">
  <table class="data compact">
    <thead><tr><th>Kind</th><th>Started (UTC)</th><th>Finished</th><th>Status</th><th>Stats</th></tr></thead>
    <tbody>
    {% for r in runs %}
      <tr>
        <td><code>{{ r.kind }}</code></td>
        <td class="small nowrap">{{ r.started_at }}</td>
        <td class="small nowrap">{{ r.finished_at or '—' }}</td>
        <td><span class="badge status-{{ r.status }}">{{ r.status }}</span></td>
        <td class="small"><code class="wrap-json">{{ r.stats or '' }}</code></td>
      </tr>
    {% endfor %}
    </tbody>
  </table>
  </div>
  {% else %}<p class="muted">No runs recorded.</p>{% endif %}
</section>
{% endblock %}
```

#### `~/bbrecon/dashboard/templates/programs.html`

```html
{% extends "base.html" %}
{% block title %}Programs{% endblock %}
{% block content %}
<div class="page-head">
  <div>
    <h1>Programs</h1>
    <p class="muted">Search by program name, platform, URL, scope apex, discovered subdomain, CVE, header finding, or technology string.</p>
  </div>
</div>

<form class="filter-bar" method="get" action="{{ url_for('programs') }}">
  <input type="search" name="q" value="{{ q }}" placeholder="e.g. CVE-2024-3400, api.example.com, wordpress, hackerone">
  <select name="status" aria-label="Status">
    <option value="all" {% if status == 'all' %}selected{% endif %}>All programs</option>
    <option value="active" {% if status == 'active' %}selected{% endif %}>Active only</option>
    <option value="inactive" {% if status == 'inactive' %}selected{% endif %}>Inactive only</option>
  </select>
  <button type="submit">Filter</button>
  {% if q or status != 'all' %}<a class="button-link" href="{{ url_for('programs') }}">Reset</a>{% endif %}
</form>

{% for note in notes %}<p class="notice">{{ note }}</p>{% endfor %}

{% if programs %}
<div class="table-scroll">
<table class="data">
  <thead>
    <tr><th>Program</th><th>Platform</th><th>State</th><th>Scopes</th><th>Assets</th><th>Findings</th><th>Sample scope apexes</th></tr>
  </thead>
  <tbody>
  {% for p in programs %}
    <tr>
      <td>
        <a class="strong-link" href="{{ url_for('program_detail', pid=p.id) }}">{{ p.name }}</a>
        {% if p.paid %}<span class="badge subtle">paid</span>{% else %}<span class="badge subtle">VDP</span>{% endif %}
        {% if p.url %}<br><span class="small muted">{{ p.url }}</span>{% endif %}
      </td>
      <td>{{ p.platform }}</td>
      <td>{% if p.active %}<span class="badge active">active</span>{% else %}<span class="badge inactive">inactive</span>{% endif %}</td>
      <td class="num">{{ p.scope_count }}</td>
      <td class="num">{{ p.asset_count }}{% if p.live_count %} <span class="muted small">({{ p.live_count }} live)</span>{% endif %}</td>
      <td class="num">{% if p.finding_count %}<a href="{{ url_for('findings', program_id=p.id) }}">{{ p.finding_count }}</a>{% else %}0{% endif %}</td>
      <td class="small"><code>{{ p.sample_scopes or '—' }}</code></td>
    </tr>
  {% endfor %}
  </tbody>
</table>
</div>
{% include "_pagination.html" %}
{% else %}
<p class="empty">No programs matched.{% if q %} Try a shorter substring, an apex like <code>example.com</code>, or a CVE like <code>CVE-2024-1234</code>.{% endif %}</p>
{% endif %}
{% endblock %}
```

#### `~/bbrecon/dashboard/templates/program_detail.html`

```html
{% extends "base.html" %}
{% block title %}{{ program.name }}{% endblock %}
{% block content %}
<p class="breadcrumb"><a href="{{ url_for('programs') }}">Programs</a> / {{ program.name }}</p>
<div class="page-head">
  <div>
    <h1>{{ program.name }}
      {% if program.active %}<span class="badge active">active</span>{% else %}<span class="badge inactive">inactive</span>{% endif %}
      {% if program.paid %}<span class="badge subtle">paid</span>{% else %}<span class="badge subtle">VDP</span>{% endif %}
    </h1>
    <p class="muted">
      {{ program.platform }}
      {% if program.url %} · <a href="{{ program.url }}" target="_blank" rel="noopener noreferrer">{{ program.url }}</a>{% endif %}
    </p>
    {% if program.notes %}<p>{{ program.notes }}</p>{% endif %}
  </div>
  <div class="head-actions">
    <a class="button-link" href="{{ url_for('subdomains', program_id=program.id) }}">Subdomains</a>
    <a class="button-link" href="{{ url_for('findings', program_id=program.id) }}">Findings</a>
  </div>
</div>

<section class="stat-grid small-grid">
  <div class="stat-card static"><span class="stat-label">Scope apexes</span><span class="stat-value">{{ stats.scopes }}</span></div>
  <div class="stat-card static"><span class="stat-label">Assets</span><span class="stat-value">{{ stats.assets }}</span></div>
  <div class="stat-card static"><span class="stat-label">Live</span><span class="stat-value">{{ stats.live }}</span></div>
  <div class="stat-card static"><span class="stat-label">Findings</span><span class="stat-value">{{ stats.findings }}</span></div>
  <div class="stat-card static"><span class="stat-label">Distinct CVEs</span><span class="stat-value">{{ stats.cves }}</span></div>
</section>

<section class="panel">
  <h2>In-scope root domains ({{ scopes|length }})</h2>
  {% if scopes %}
  <div class="pill-row">
    {% for s in scopes %}<a class="pill" href="{{ url_for('subdomains', q=s.apex, program_id=program.id) }}">{{ s.apex }}</a>{% endfor %}
  </div>
  {% else %}<p class="muted">No domain scopes imported for this program.</p>{% endif %}
  <p class="hint">Only hosts under these apexes (and not in <code>config/excludes.txt</code>) are stored or actively probed. Activate with:<br><code>python3 ~/bbrecon/bbrecon/pipeline.py set-active {{ program.name }}</code></p>
</section>

<section class="panel">
  <h2>Findings ({{ findings|length }}{% if stats.findings > findings|length %}+{% endif %})</h2>
  {% if findings %}
  <div class="table-scroll">
  <table class="data compact">
    <thead><tr><th>Severity</th><th>CVE</th><th>Template</th><th>Host</th><th>Matched at</th><th>First seen</th></tr></thead>
    <tbody>
    {% for f in findings %}
      <tr>
        <td><span class="badge sev-{{ f.severity|sev_class }}">{{ f.severity }}</span></td>
        <td class="small">{% if f.cve_id %}{% for cve in f.cve_id.split(',') %}<a href="https://nvd.nist.gov/vuln/detail/{{ cve|trim }}" target="_blank" rel="noopener noreferrer">{{ cve|trim }}</a>{% if not loop.last %}<br>{% endif %}{% endfor %}{% else %}—{% endif %}</td>
        <td><code>{{ f.template_id }}</code></td>
        <td><a href="{{ url_for('asset_detail', aid=f.asset_id) }}">{{ f.host }}</a></td>
        <td class="small wrap">{{ f.matched_at }}</td>
        <td class="small nowrap">{{ f.first_seen }}</td>
      </tr>
    {% endfor %}
    </tbody>
  </table>
  </div>
  {% else %}<p class="muted">No findings for this program yet.</p>{% endif %}
</section>

<section class="panel">
  <h2>Assets ({{ assets|length }}{% if stats.assets > assets|length %}+{% endif %})</h2>
  {% if assets %}
  <div class="table-scroll">
  <table class="data compact">
    <thead><tr><th>Host</th><th>Status</th><th>HTTP</th><th>Title / tech</th><th>Sources</th><th>Last seen</th></tr></thead>
    <tbody>
    {% for a in assets %}
      <tr>
        <td><a href="{{ url_for('asset_detail', aid=a.id) }}">{{ a.host }}</a>{% if a.resolved_ips %}<br><span class="small muted">{{ a.resolved_ips|json_list|join(', ') }}</span>{% endif %}</td>
        <td><span class="badge status-{{ a.status|status_class }}">{{ a.status }}</span></td>
        <td class="num">{{ a.http_status or '—' }}</td>
        <td>{{ a.http_title or '' }}{% if a.http_tech %}<br><span class="tech">{{ a.http_tech|json_list|join(' · ') }}</span>{% endif %}</td>
        <td class="small">{{ a.sources or '' }}</td>
        <td class="small nowrap">{{ a.last_seen }}</td>
      </tr>
    {% endfor %}
    </tbody>
  </table>
  </div>
  {% else %}<p class="muted">No assets recorded for this program yet. Activate it, then run ingest/enrichment or wait for the timers.</p>{% endif %}
</section>

<section class="panel">
  <h2>Events</h2>
  {% include "_event_table.html" %}
</section>
{% endblock %}
```

#### `~/bbrecon/dashboard/templates/search.html`

```html
{% extends "base.html" %}
{% block title %}Search{% endblock %}
{% block content %}
<div class="page-head">
  <div>
    <h1>Search everything</h1>
    <p class="muted">One query across programs, scopes, assets, findings, CVE IDs, technologies and HTTP titles.</p>
  </div>
</div>

<form class="big-search" action="{{ url_for('search') }}" method="get">
  <input type="search" name="q" value="{{ q }}" placeholder="CVE-2024-3400 · api.example.com · wordpress · nginx" autofocus>
  <button type="submit">Search</button>
</form>

{% if q %}
  {% for note in notes %}<p class="notice">{{ note }}</p>{% endfor %}
  <p class="muted">Showing matches for <strong>{{ q }}</strong>:
    {{ program_results|length }} program(s), {{ asset_results|length }} asset(s), {{ finding_results|length }} finding(s).</p>

  <section class="panel">
    <div class="panel-head">
      <h2>Programs ({{ program_results|length }})</h2>
      <a href="{{ url_for('programs', q=q) }}">Open in program search →</a>
    </div>
    {% if program_results %}
    <div class="table-scroll">
    <table class="data compact">
      <thead><tr><th>Program</th><th>Platform</th><th>State</th><th>Scopes</th><th>Assets</th><th>Findings</th><th>Sample scope apexes</th></tr></thead>
      <tbody>
      {% for p in program_results %}
        <tr>
          <td><a class="strong-link" href="{{ url_for('program_detail', pid=p.id) }}">{{ p.name }}</a>{% if p.url %}<br><span class="small muted">{{ p.url }}</span>{% endif %}</td>
          <td>{{ p.platform }}</td>
          <td>{% if p.active %}<span class="badge active">active</span>{% else %}<span class="badge inactive">inactive</span>{% endif %}</td>
          <td class="num">{{ p.scope_count }}</td>
          <td class="num">{{ p.asset_count }}</td>
          <td class="num">{{ p.finding_count }}</td>
          <td class="small"><code>{{ p.sample_scopes or '—' }}</code></td>
        </tr>
      {% endfor %}
      </tbody>
    </table>
    </div>
    {% else %}<p class="muted">No programs matched.</p>{% endif %}
  </section>

  <section class="panel">
    <div class="panel-head">
      <h2>Subdomains / assets ({{ asset_results|length }})</h2>
      <a href="{{ url_for('subdomains', q=q) }}">Open in subdomain search →</a>
    </div>
    {% if asset_results %}
    <div class="table-scroll">
    <table class="data compact">
      <thead><tr><th>Host</th><th>Status</th><th>HTTP</th><th>Title</th><th>Tech</th><th>Programs</th></tr></thead>
      <tbody>
      {% for a in asset_results %}
        <tr>
          <td><a href="{{ url_for('asset_detail', aid=a.id) }}">{{ a.host }}</a></td>
          <td><span class="badge status-{{ a.status|status_class }}">{{ a.status }}</span></td>
          <td class="num">{{ a.http_status or '—' }}</td>
          <td>{{ a.http_title or '—' }}</td>
          <td class="small">{% if a.http_tech %}{{ a.http_tech|json_list|join(' · ') }}{% else %}—{% endif %}</td>
          <td class="small">{{ a.program_names or '—' }}</td>
        </tr>
      {% endfor %}
      </tbody>
    </table>
    </div>
    {% else %}<p class="muted">No assets matched.</p>{% endif %}
  </section>

  <section class="panel">
    <div class="panel-head">
      <h2>CVE / findings ({{ finding_results|length }})</h2>
      <a href="{{ url_for('findings', q=q) }}">Open in findings search →</a>
    </div>
    {% if finding_results %}
    <div class="table-scroll">
    <table class="data compact">
      <thead><tr><th>Severity</th><th>CVE</th><th>Template / name</th><th>Host</th><th>Programs</th><th>First seen</th></tr></thead>
      <tbody>
      {% for f in finding_results %}
        <tr>
          <td><span class="badge sev-{{ f.severity|sev_class }}">{{ f.severity }}</span></td>
          <td class="small">{% if f.cve_id %}{% for cve in f.cve_id.split(',') %}<a href="https://nvd.nist.gov/vuln/detail/{{ cve|trim }}" target="_blank" rel="noopener noreferrer">{{ cve|trim }}</a>{% if not loop.last %}<br>{% endif %}{% endfor %}{% else %}—{% endif %}</td>
          <td><code>{{ f.template_id }}</code><br><span class="small">{{ f.name }}</span></td>
          <td><a href="{{ url_for('asset_detail', aid=f.asset_id) }}">{{ f.host }}</a></td>
          <td class="small">{{ f.program_names or '—' }}</td>
          <td class="small nowrap">{{ f.first_seen }}</td>
        </tr>
      {% endfor %}
      </tbody>
    </table>
    </div>
    {% else %}<p class="muted">No findings matched.</p>{% endif %}
  </section>
{% else %}
  <section class="panel">
    <h2>What you can search</h2>
    <ul class="plain-list">
      <li><strong>CVE ID</strong> — e.g. <code>CVE-2024-3400</code>: finds nuclei findings with that CVE, then the host and its programs.</li>
      <li><strong>Subdomain</strong> — e.g. <code>api.example.com</code> or just <code>example</code>: finds assets, HTTP titles, tech and their programs.</li>
      <li><strong>Program</strong> — e.g. <code>acme</code> or <code>hackerone</code>: finds programs whose scope/assets/findings mention the term.</li>
      <li><strong>Technology</strong> — e.g. <code>wordpress</code>, <code>nginx</code>, <code>cloudflare</code>: matches stored httpx tech and server strings.</li>
    </ul>
  </section>
{% endif %}
{% endblock %}
```

#### `~/bbrecon/dashboard/templates/subdomains.html`

```html
{% extends "base.html" %}
{% block title %}Subdomains{% endblock %}
{% block content %}
<div class="page-head">
  <div>
    <h1>Subdomains / assets</h1>
    <p class="muted">Passively discovered hosts from CT monitor files, subfinder, and Cisco Umbrella Investigate, enriched with DNS and HTTP data.</p>
  </div>
</div>

<form class="filter-bar" method="get" action="{{ url_for('subdomains') }}">
  <input type="search" name="q" value="{{ q }}" placeholder="Host substring, e.g. api.example.com or dev">
  <select name="status" aria-label="Status">
    <option value="">Any status</option>
    {% for s in ['live', 'resolved', 'queued', 'dead', 'passive', 'new', 'ignored'] %}
      <option value="{{ s }}" {% if status == s %}selected{% endif %}>{{ s }}</option>
    {% endfor %}
  </select>
  <select name="program_id" aria-label="Program">
    <option value="">Any program</option>
    {% for p in programs %}
      <option value="{{ p.id }}" {% if program_id == p.id|string %}selected{% endif %}>{% if p.active %}● {% endif %}{{ p.name }} ({{ p.platform }})</option>
    {% endfor %}
  </select>
  <select name="source" aria-label="Source">
    <option value="">Any source</option>
    {% for s in sources %}<option value="{{ s }}" {% if source == s %}selected{% endif %}>{{ s }}</option>{% endfor %}
  </select>
  <button type="submit">Filter</button>
  {% if q or status or program_id or source %}<a class="button-link" href="{{ url_for('subdomains') }}">Reset</a>{% endif %}
</form>

{% if assets %}
<div class="table-scroll">
<table class="data compact">
  <thead><tr><th>Host</th><th>Status</th><th>HTTP</th><th>Title</th><th>Technology / server</th><th>Programs</th><th>Sources</th><th>Last seen</th></tr></thead>
  <tbody>
  {% for a in assets %}
    <tr>
      <td><a class="strong-link" href="{{ url_for('asset_detail', aid=a.id) }}">{{ a.host }}</a>
        {% if a.tls_issuer %}<br><span class="small muted">TLS: {{ a.tls_issuer }}</span>{% endif %}
      </td>
      <td><span class="badge status-{{ a.status|status_class }}">{{ a.status }}</span></td>
      <td class="num">{% if a.http_status %}{{ a.http_status }}{% else %}—{% endif %}</td>
      <td>{% if a.http_url %}<a href="{{ a.http_url }}" target="_blank" rel="noopener noreferrer">{{ a.http_title or a.http_url }}</a>{% else %}—{% endif %}</td>
      <td class="small">{% if a.http_tech %}{{ a.http_tech|json_list|join(' · ') }}{% endif %}{% if a.http_server %} <span class="muted">[{{ a.http_server }}]</span>{% endif %}</td>
      <td class="small">{{ a.program_names or '—' }}</td>
      <td class="small">{{ a.sources or '—' }}</td>
      <td class="small nowrap">{{ a.last_seen }}</td>
    </tr>
  {% endfor %}
  </tbody>
</table>
</div>
{% include "_pagination.html" %}
{% else %}
<p class="empty">No assets matched. Ingest CT output with <code>pipeline.py ingest-ct</code> after activating at least one program.</p>
{% endif %}
{% endblock %}
```

#### `~/bbrecon/dashboard/templates/findings.html`

```html
{% extends "base.html" %}
{% block title %}CVEs & findings{% endblock %}
{% block content %}
<div class="page-head">
  <div>
    <h1>CVEs &amp; findings</h1>
    <p class="muted">Nuclei findings for active-program assets. CVE IDs are extracted from template classification and linked to NVD. This is not a full CVE database — it only shows what was detected on your in-scope assets.</p>
  </div>
</div>

<form class="filter-bar" method="get" action="{{ url_for('findings') }}">
  <input type="search" name="q" value="{{ q }}" placeholder="CVE-2024-…, template ID, finding name, host">
  <select name="severity" aria-label="Severity">
    <option value="">Any severity</option>
    {% for s in severities %}<option value="{{ s }}" {% if severity == s %}selected{% endif %}>{{ s }}</option>{% endfor %}
  </select>
  <select name="program_id" aria-label="Program">
    <option value="">Any program</option>
    {% for p in programs %}
      <option value="{{ p.id }}" {% if program_id == p.id|string %}selected{% endif %}>{% if p.active %}● {% endif %}{{ p.name }} ({{ p.platform }})</option>
    {% endfor %}
  </select>
  <button type="submit">Filter</button>
  {% if q or severity or program_id %}<a class="button-link" href="{{ url_for('findings') }}">Reset</a>{% endif %}
</form>

{% if findings %}
<div class="table-scroll">
<table class="data compact">
  <thead><tr><th>Severity</th><th>CVE</th><th>Template / name</th><th>Host</th><th>Matched at</th><th>Programs</th><th>First / last seen</th></tr></thead>
  <tbody>
  {% for f in findings %}
    <tr>
      <td><span class="badge sev-{{ f.severity|sev_class }}">{{ f.severity }}</span></td>
      <td class="small nowrap">{% if f.cve_id %}{% for cve in f.cve_id.split(',') %}<a href="https://nvd.nist.gov/vuln/detail/{{ cve|trim }}" target="_blank" rel="noopener noreferrer">{{ cve|trim }}</a>{% if not loop.last %}<br>{% endif %}{% endfor %}{% else %}—{% endif %}</td>
      <td><code>{{ f.template_id }}</code><br><span class="small">{{ f.name }}</span>{% if f.extracted %}<br><span class="small muted">extracted: {{ f.extracted }}</span>{% endif %}</td>
      <td><a href="{{ url_for('asset_detail', aid=f.asset_id) }}">{{ f.host }}</a><br><span class="small muted">asset {{ f.asset_status }}</span></td>
      <td class="small wrap">{{ f.matched_at }}</td>
      <td class="small">{{ f.program_names or '—' }}</td>
      <td class="small nowrap">{{ f.first_seen }}<br>{{ f.last_seen }}</td>
    </tr>
  {% endfor %}
  </tbody>
</table>
</div>
{% include "_pagination.html" %}
{% else %}
<p class="empty">No findings matched. Run <code>pipeline.py nuclei</code> after enrichment has marked some hosts <code>live</code>.</p>
{% endif %}
{% endblock %}
```

#### `~/bbrecon/dashboard/templates/asset_detail.html`

```html
{% extends "base.html" %}
{% block title %}{{ asset.host }}{% endblock %}
{% block content %}
<p class="breadcrumb"><a href="{{ url_for('subdomains') }}">Subdomains</a> / {{ asset.host }}</p>
<div class="page-head">
  <div>
    <h1 class="mono">{{ asset.host }}
      <span class="badge status-{{ asset.status|status_class }}">{{ asset.status }}</span>
    </h1>
    <p class="muted">First seen {{ asset.first_seen }} · last seen {{ asset.last_seen }} · last checked {{ asset.last_checked or 'never' }}</p>
  </div>
  <div class="head-actions">
    {% if asset.http_url %}<a class="button-link" href="{{ asset.http_url }}" target="_blank" rel="noopener noreferrer">Open HTTP URL ↗</a>{% endif %}
  </div>
</div>

<div class="grid-2">
  <section class="panel">
    <h2>HTTP snapshot</h2>
    <dl class="kv">
      <dt>URL</dt><dd>{% if asset.http_url %}<a href="{{ asset.http_url }}" target="_blank" rel="noopener noreferrer">{{ asset.http_url }}</a>{% else %}—{% endif %}</dd>
      <dt>Status</dt><dd>{{ asset.http_status or '—' }}</dd>
      <dt>Title</dt><dd>{{ asset.http_title or '—' }}</dd>
      <dt>Server</dt><dd>{{ asset.http_server or '—' }}</dd>
      <dt>Content length</dt><dd>{{ asset.http_content_length if asset.http_content_length is not none else '—' }}</dd>
      <dt>Technology</dt><dd>{% if asset.http_tech %}<div class="pill-row">{% for t in asset.http_tech|json_list %}<span class="pill">{{ t }}</span>{% endfor %}</div>{% else %}—{% endif %}</dd>
      <dt>TLS issuer</dt><dd>{{ asset.tls_issuer or '—' }}</dd>
      <dt>TLS not after</dt><dd>{{ asset.tls_not_after or '—' }}</dd>
      <dt>CDN / WAF</dt><dd>{{ asset.cdn or '—' }} / {{ asset.waf or '—' }}</dd>
      <dt>Resolved IPs</dt><dd>{% if asset.resolved_ips %}{{ asset.resolved_ips|json_list|join(', ') }}{% else %}—{% endif %}</dd>
      <dt>Nuclei last run</dt><dd>{{ asset.last_nuclei_at or 'never' }}</dd>
    </dl>
  </section>

  <section class="panel">
    <h2>Scope &amp; discovery</h2>
    <h3>Programs</h3>
    {% if programs %}
      <ul class="plain-list">
      {% for p in programs %}
        <li><a href="{{ url_for('program_detail', pid=p.id) }}">{{ p.name }}</a> <span class="muted small">{{ p.platform }}{% if p.active %} · active{% endif %}</span></li>
      {% endfor %}
      </ul>
    {% else %}<p class="muted">No program mapping.</p>{% endif %}
    <h3>Sources</h3>
    {% if sources %}
      <div class="pill-row">
      {% for s in sources %}<span class="pill">{{ s.source }} <span class="muted small">{{ s.first_seen }} → {{ s.last_seen }}</span></span>{% endfor %}
      </div>
    {% else %}<p class="muted">No source metadata.</p>{% endif %}
    <h3>Cisco Umbrella Investigate</h3>
    {% if umbrella %}
      <dl class="kv">
        <dt>First seen (Umbrella)</dt><dd>{{ umbrella.first_seen_iso or '—' }}</dd>
        <dt>Security categories</dt><dd>{% if umbrella.security_categories %}<div class="pill-row">{% for c in umbrella.security_categories|json_list %}<span class="pill">{{ c }}</span>{% endfor %}</div>{% else %}none{% endif %}</dd>
        <dt>Fetched</dt><dd>{{ umbrella.fetched_at }}</dd>
      </dl>
    {% else %}<p class="muted">Not supplied by Umbrella (only populated for hosts returned from the Investigate API).</p>{% endif %}
    {% if asset.notes %}<h3>Notes</h3><p>{{ asset.notes }}</p>{% endif %}
  </section>
</div>

<section class="panel">
  <h2>DNS records</h2>
  {% if dns_records %}
  <div class="table-scroll">
  <table class="data compact">
    <thead><tr><th>Type</th><th>Value</th><th>Active</th><th>First seen</th><th>Last seen</th></tr></thead>
    <tbody>
    {% for r in dns_records %}
      <tr class="{{ '' if r.active else 'dim' }}">
        <td><span class="pill">{{ r.rtype }}</span></td>
        <td class="mono small wrap">{{ r.value }}</td>
        <td>{% if r.active %}yes{% else %}no{% endif %}</td>
        <td class="small nowrap">{{ r.first_seen }}</td>
        <td class="small nowrap">{{ r.last_seen }}</td>
      </tr>
    {% endfor %}
    </tbody>
  </table>
  </div>
  {% else %}<p class="muted">No DNS records stored yet. Run <code>pipeline.py enrich</code>.</p>{% endif %}
</section>

<section class="panel">
  <h2>Findings ({{ findings|length }})</h2>
  {% if findings %}
  <div class="table-scroll">
  <table class="data compact">
    <thead><tr><th>Severity</th><th>CVE</th><th>Template / name</th><th>Matched at</th><th>Extracted</th><th>First seen</th></tr></thead>
    <tbody>
    {% for f in findings %}
      <tr>
        <td><span class="badge sev-{{ f.severity|sev_class }}">{{ f.severity }}</span></td>
        <td class="small">{% if f.cve_id %}{% for cve in f.cve_id.split(',') %}<a href="https://nvd.nist.gov/vuln/detail/{{ cve|trim }}" target="_blank" rel="noopener noreferrer">{{ cve|trim }}</a>{% if not loop.last %}<br>{% endif %}{% endfor %}{% else %}—{% endif %}</td>
        <td><code>{{ f.template_id }}</code><br><span class="small">{{ f.name }}</span></td>
        <td class="small wrap">{{ f.matched_at }}</td>
        <td class="small wrap">{{ f.extracted or '—' }}</td>
        <td class="small nowrap">{{ f.first_seen }}</td>
      </tr>
    {% endfor %}
    </tbody>
  </table>
  </div>
  {% else %}<p class="muted">No findings on this host yet.</p>{% endif %}
</section>

{% if snapshots|length > 1 %}
<section class="panel">
  <h2>HTTP history ({{ snapshots|length }})</h2>
  <div class="table-scroll">
  <table class="data compact">
    <thead><tr><th>Checked (UTC)</th><th>Status</th><th>Title</th><th>Server</th><th>Tech</th><th>TLS issuer</th><th>CDN / WAF</th></tr></thead>
    <tbody>
    {% for s in snapshots %}
      <tr>
        <td class="small nowrap">{{ s.checked_at }}</td>
        <td class="num">{{ s.status_code or '—' }}</td>
        <td>{{ s.title or '—' }}</td>
        <td class="small">{{ s.server or '—' }}</td>
        <td class="small">{% if s.tech %}{{ s.tech|json_list|join(' · ') }}{% else %}—{% endif %}</td>
        <td class="small">{{ s.tls_issuer or '—' }}</td>
        <td class="small">{{ s.cdn or '—' }} / {{ s.waf or '—' }}</td>
      </tr>
    {% endfor %}
    </tbody>
  </table>
  </div>
</section>
{% endif %}

{% if ports %}
<section class="panel">
  <h2>Ports</h2>
  <div class="pill-row">{% for p in ports %}<span class="pill">{{ p.port }}{% if p.service %} · {{ p.service }}{% endif %}</span>{% endfor %}</div>
</section>
{% endif %}

<section class="panel">
  <h2>Events for this host</h2>
  {% include "_event_table.html" with context %}
</section>
{% endblock %}
```

#### `~/bbrecon/dashboard/templates/events.html`

```html
{% extends "base.html" %}
{% block title %}Events{% endblock %}
{% block content %}
<div class="page-head">
  <div>
    <h1>Events</h1>
    <p class="muted">New live/resolved hosts, DNS changes, host down/up transitions, HTTP changes, and nuclei findings. Discord/ntfy delivery is tracked in the last column.</p>
  </div>
</div>

<form class="filter-bar" method="get" action="{{ url_for('events') }}">
  <input type="search" name="q" value="{{ q }}" placeholder="Title, host, detail">
  <select name="severity" aria-label="Severity">
    <option value="">Any severity</option>
    {% for s in severities %}<option value="{{ s }}" {% if severity == s %}selected{% endif %}>{{ s }}</option>{% endfor %}
  </select>
  <select name="event_type" aria-label="Event type">
    <option value="">Any type</option>
    {% for t in event_types %}<option value="{{ t }}" {% if event_type == t %}selected{% endif %}>{{ t }}</option>{% endfor %}
  </select>
  <label class="check"><input type="checkbox" name="unnotified" value="1" {% if unnotified %}checked{% endif %}> Unnotified only</label>
  <button type="submit">Filter</button>
  {% if q or severity or event_type or unnotified %}<a class="button-link" href="{{ url_for('events') }}">Reset</a>{% endif %}
</form>

<div class="panel">
  {% include "_event_table.html" %}
</div>
{% include "_pagination.html" %}
{% endblock %}
```

#### `~/bbrecon/dashboard/templates/_event_table.html`

```html
{% if events %}
<div class="table-scroll">
<table class="data compact">
  <thead>
    <tr><th>When (UTC)</th><th>Severity</th><th>Type</th><th>Event</th><th>Host / Program</th><th>Alerted</th></tr>
  </thead>
  <tbody>
  {% for ev in events %}
    <tr>
      <td class="nowrap small">{{ ev.created_at }}</td>
      <td><span class="badge sev-{{ ev.severity|sev_class }}">{{ ev.severity }}</span></td>
      <td class="nowrap small"><code>{{ ev.event_type }}</code></td>
      <td>
        <strong>{{ ev.title }}</strong>
        {% if ev.detail %}<details><summary>detail</summary><pre>{{ ev.detail|pretty_json }}</pre></details>{% endif %}
      </td>
      <td>
        {% if ev.host %}<a href="{{ url_for('asset_detail', aid=ev.asset_id) }}">{{ ev.host }}</a><br>{% endif %}
        {% if ev.program_id %}<a class="small" href="{{ url_for('program_detail', pid=ev.program_id) }}">{{ ev.program_name }}</a>{% if ev.platform %} <span class="muted small">({{ ev.platform }})</span>{% endif %}{% endif %}
      </td>
      <td class="nowrap small">{% if ev.notified_at %}✓ {{ ev.notified_at }}{% else %}<span class="muted">—</span>{% endif %}</td>
    </tr>
  {% endfor %}
  </tbody>
</table>
</div>
{% else %}
<p class="empty">No events recorded yet.</p>
{% endif %}
```

#### `~/bbrecon/dashboard/templates/_pagination.html`

```html
{% if pagination.pages > 1 %}
<nav class="pagination" aria-label="Pagination">
  {% if pagination.has_prev %}<a href="{{ pagination.prev_url }}">← Previous</a>{% else %}<span class="disabled">← Previous</span>{% endif %}
  <span class="page-info">Page {{ pagination.page }} of {{ pagination.pages }} · {{ pagination.total }} total</span>
  {% if pagination.has_next %}<a href="{{ pagination.next_url }}">Next →</a>{% else %}<span class="disabled">Next →</span>{% endif %}
</nav>
{% elif pagination.total > 0 %}
<p class="muted small">{{ pagination.total }} result{% if pagination.total != 1 %}s{% endif %}</p>
{% endif %}
```

#### `~/bbrecon/dashboard/templates/error.html`

```html
{% extends "base.html" %}
{% block title %}Error {{ code }}{% endblock %}
{% block content %}
<section class="panel error-panel">
  <h1>{{ code }}</h1>
  <p>{{ message }}</p>
  <p><a href="{{ url_for('overview') }}">← Back to overview</a></p>
</section>
{% endblock %}
```

### A.2 Configuration templates

#### `~/bbrecon/config/env  (template from config/env.example)`

```ini
# BBRecon environment (chmod 600 this file after copying to config/env)

# --- Alerts: configure one or both, or leave blank to only show events in the dashboard ---
BBRECON_DISCORD_WEBHOOK=
NTFY_URL=
NOTIFY_DELAY=1.0

# --- Cisco Umbrella Investigate API (optional; without a token umbrella is skipped) ---
UMBRELLA_API_TOKEN=
UMBRELLA_DELAY=1.0
UMBRELLA_PAGE_LIMIT=100
UMBRELLA_MAX_PAGES=20
# Legacy Umbrella /search wildcard sweep (optional, heavy on quota; off by default)
UMBRELLA_SEARCH=0
UMBRELLA_SEARCH_MAX=2000

# --- Discovery / enrichment limits (safe defaults for a Pi 4) ---
ENRICH_BATCH=25
ENRICH_RECHECK_HOURS=24
HTTPX_THREADS=10
HTTPX_RATE_LIMIT=20
HTTPX_TIMEOUT=900
SUBFINDER_BIN=subfinder
HTTPX_BIN=httpx
NUCLEI_BIN=nuclei
# --- nuclei (curated by default; put NUCLEI_TAGS=all to use all low+ templates) ---
NUCLEI_BATCH=50
NUCLEI_RESCAN_DAYS=7
NUCLEI_RATE_LIMIT=15
NUCLEI_CONCURRENCY=5
NUCLEI_TIMEOUT=2400
NUCLEI_TAGS=cve,exposure,takeover,config
NUCLEI_EXCLUDE_TAGS=dos,fuzz,intrusive
# Optional extra explicit templates/directories (comma-separated), e.g. /home/pi/nuclei-templates/http/cves

# --- Dashboard HTTP Basic Auth (set BOTH to enable; strongly recommended on a LAN) ---
DASHBOARD_USER=
DASHBOARD_PASSWORD=
```

#### `~/bbrecon/config/excludes.txt  (seed from ct-monitor/deny_suffixes.txt first)`

```text
# Out-of-scope / noisy suffixes. One lowercase domain per line.
# A host is excluded when it equals a suffix or ends with ".<suffix>".
# Start by copying ~/bugbounty/ct-monitor/deny_suffixes.txt here, then add
# out-of-scope domains from each program's policy.
# Do NOT add multi-tenant suffixes like github.io or ddns.net unless every
# tenant is out of scope; scope apexes in programs.json are already tenant-level.
amazonaws.com
cloudfront.net
azurewebsites.net
windows.net
```

### A.3 Backup script

#### `~/bbrecon/scripts/backup.sh`

```bash
#!/usr/bin/env bash
# Online-consistent SQLite backup + retention cleanup for BBRecon.
set -euo pipefail

BASE="${BBRECON_HOME:-$HOME/bbrecon}"
DB="$BASE/data/recon.db"
DEST="$BASE/backups"
mkdir -p "$DEST" "$BASE/reports"

if [[ ! -f "$DB" ]]; then
    echo "backup: database not found: $DB" >&2
    exit 1
fi

stamp="$(date -u +%Y%m%d-%H%M%S)"
tmp="$DEST/.recon-$stamp.db"
sqlite3 "$DB" ".timeout 10000" ".backup '$tmp'"
gzip -9 "$tmp"
mv "$tmp.gz" "$DEST/recon-$stamp.db.gz"
echo "backup: wrote $DEST/recon-$stamp.db.gz"

# Retention: 14 days of DB backups, 90 days of digest reports,
# 30 days of screenshots (only if you later add screenshots).
find "$DEST" -maxdepth 1 -type f -name 'recon-*.db.gz' -mtime +14 -delete
find "$BASE/reports" -maxdepth 1 -type f -name 'digest-*.md' -mtime +90 -delete
if [[ -d "$BASE/screenshots" ]]; then
    find "$BASE/screenshots" -maxdepth 2 -type f -mtime +30 -delete
fi
```

### A.4 systemd user units
*Install by copying `~/bbrecon/systemd/recon-*` into `~/.config/systemd/user/` and running `systemctl --user daemon-reload`.*

#### `~/bbrecon/systemd/recon-backup.service`

```ini
[Unit]
Description=BBRecon: online SQLite backup + retention cleanup

[Service]
Type=oneshot
WorkingDirectory=%h/bbrecon
EnvironmentFile=-%h/bbrecon/config/env
Environment=PYTHONUNBUFFERED=1
Environment=PATH=%h/go/bin:/usr/local/go/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=/bin/bash %h/bbrecon/scripts/backup.sh
TimeoutStartSec=900
Nice=10
IOSchedulingClass=best-effort
IOSchedulingPriority=6
PrivateTmp=true
```

#### `~/bbrecon/systemd/recon-backup.timer`

```ini
[Unit]
Description=Timer for BBRecon: daily backup at 03:30

[Timer]
OnCalendar=*-*-* 03:30:00
Persistent=true
RandomizedDelaySec=10m
AccuracySec=1min
Unit=recon-backup.service

[Install]
WantedBy=timers.target
```

#### `~/bbrecon/systemd/recon-dashboard.service`

```ini
[Unit]
Description=BBRecon LAN dashboard (waitress)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=%h/bbrecon
EnvironmentFile=-%h/bbrecon/config/env
Environment=PYTHONUNBUFFERED=1
ExecStart=/usr/bin/python3 -m waitress --listen=0.0.0.0:8080 --threads=6 dashboard.app:app
Restart=on-failure
RestartSec=5
TimeoutStopSec=15
PrivateTmp=true
NoNewPrivileges=true

[Install]
WantedBy=default.target
```

#### `~/bbrecon/systemd/recon-digest.service`

```ini
[Unit]
Description=BBRecon: write and send the 24h markdown digest
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
WorkingDirectory=%h/bbrecon
EnvironmentFile=-%h/bbrecon/config/env
Environment=PYTHONUNBUFFERED=1
Environment=PATH=%h/go/bin:/usr/local/go/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=/usr/bin/python3 %h/bbrecon/bbrecon/pipeline.py digest --send
TimeoutStartSec=300
PrivateTmp=true
```

#### `~/bbrecon/systemd/recon-digest.timer`

```ini
[Unit]
Description=Timer for BBRecon: daily 24h digest

[Timer]
OnCalendar=*-*-* 08:00:00
Persistent=true
RandomizedDelaySec=5m
AccuracySec=1min
Unit=recon-digest.service

[Install]
WantedBy=timers.target
```

#### `~/bbrecon/systemd/recon-enrich.service`

```ini
[Unit]
Description=BBRecon: DNS resolve + HTTP probe queued/stale assets
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
WorkingDirectory=%h/bbrecon
EnvironmentFile=-%h/bbrecon/config/env
Environment=PYTHONUNBUFFERED=1
Environment=PATH=%h/go/bin:/usr/local/go/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=/usr/bin/python3 %h/bbrecon/bbrecon/pipeline.py enrich
TimeoutStartSec=3600
Nice=10
IOSchedulingClass=best-effort
IOSchedulingPriority=6
PrivateTmp=true
```

#### `~/bbrecon/systemd/recon-enrich.timer`

```ini
[Unit]
Description=Timer for BBRecon: enrich assets every 30 minutes

[Timer]
OnCalendar=*:0/30
Persistent=true
OnBootSec=4min
RandomizedDelaySec=60s
AccuracySec=1min
Unit=recon-enrich.service

[Install]
WantedBy=timers.target
```

#### `~/bbrecon/systemd/recon-ingest.service`

```ini
[Unit]
Description=BBRecon: ingest ct-monitor gungnir domain files into SQLite

[Service]
Type=oneshot
WorkingDirectory=%h/bbrecon
EnvironmentFile=-%h/bbrecon/config/env
Environment=PYTHONUNBUFFERED=1
Environment=PATH=%h/go/bin:/usr/local/go/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=/usr/bin/python3 %h/bbrecon/bbrecon/pipeline.py ingest-ct
TimeoutStartSec=900
Nice=10
IOSchedulingClass=best-effort
IOSchedulingPriority=6
PrivateTmp=true
```

#### `~/bbrecon/systemd/recon-ingest.timer`

```ini
[Unit]
Description=Timer for BBRecon: ingest CT output every 10 minutes

[Timer]
OnCalendar=*:0/10
Persistent=true
OnBootSec=90s
AccuracySec=30s
Unit=recon-ingest.service

[Install]
WantedBy=timers.target
```

#### `~/bbrecon/systemd/recon-notify.service`

```ini
[Unit]
Description=BBRecon: deliver un-notified events to Discord/ntfy
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
WorkingDirectory=%h/bbrecon
EnvironmentFile=-%h/bbrecon/config/env
Environment=PYTHONUNBUFFERED=1
Environment=PATH=%h/go/bin:/usr/local/go/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=/usr/bin/python3 %h/bbrecon/bbrecon/pipeline.py notify --min-severity low
TimeoutStartSec=600
PrivateTmp=true
```

#### `~/bbrecon/systemd/recon-notify.timer`

```ini
[Unit]
Description=Timer for BBRecon: deliver alerts every 5 minutes

[Timer]
OnCalendar=*:0/5
Persistent=true
OnBootSec=2min
AccuracySec=30s
Unit=recon-notify.service

[Install]
WantedBy=timers.target
```

#### `~/bbrecon/systemd/recon-nuclei.service`

```ini
[Unit]
Description=BBRecon: rate-limited curated nuclei scan on live assets
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
WorkingDirectory=%h/bbrecon
EnvironmentFile=-%h/bbrecon/config/env
Environment=PYTHONUNBUFFERED=1
Environment=PATH=%h/go/bin:/usr/local/go/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=/usr/bin/python3 %h/bbrecon/bbrecon/pipeline.py nuclei
TimeoutStartSec=5400
Nice=10
IOSchedulingClass=best-effort
IOSchedulingPriority=6
PrivateTmp=true
```

#### `~/bbrecon/systemd/recon-nuclei.timer`

```ini
[Unit]
Description=Timer for BBRecon: nuclei scans four times daily

[Timer]
OnCalendar=*-*-* 02,08,14,20:20:00
Persistent=true
RandomizedDelaySec=10m
AccuracySec=1min
Unit=recon-nuclei.service

[Install]
WantedBy=timers.target
```

#### `~/bbrecon/systemd/recon-passive.service`

```ini
[Unit]
Description=BBRecon: subfinder passive discovery for active programs
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
WorkingDirectory=%h/bbrecon
EnvironmentFile=-%h/bbrecon/config/env
Environment=PYTHONUNBUFFERED=1
Environment=PATH=%h/go/bin:/usr/local/go/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=/usr/bin/python3 %h/bbrecon/bbrecon/pipeline.py passive
TimeoutStartSec=3600
Nice=10
IOSchedulingClass=best-effort
IOSchedulingPriority=6
PrivateTmp=true
```

#### `~/bbrecon/systemd/recon-passive.timer`

```ini
[Unit]
Description=Timer for BBRecon: daily passive subdomain discovery

[Timer]
OnCalendar=*-*-* 05:15:00
Persistent=true
RandomizedDelaySec=20m
AccuracySec=1min
Unit=recon-passive.service

[Install]
WantedBy=timers.target
```

#### `~/bbrecon/systemd/recon-sync.service`

```ini
[Unit]
Description=BBRecon: sync programs/scopes from ct-monitor programs.json

[Service]
Type=oneshot
WorkingDirectory=%h/bbrecon
EnvironmentFile=-%h/bbrecon/config/env
Environment=PYTHONUNBUFFERED=1
Environment=PATH=%h/go/bin:/usr/local/go/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=/usr/bin/python3 %h/bbrecon/bbrecon/pipeline.py sync-programs
TimeoutStartSec=900
Nice=10
IOSchedulingClass=best-effort
IOSchedulingPriority=6
PrivateTmp=true
```

#### `~/bbrecon/systemd/recon-sync.timer`

```ini
[Unit]
Description=Timer for BBRecon: sync programs daily

[Timer]
OnCalendar=*-*-* 04:30:00
Persistent=true
RandomizedDelaySec=10m
AccuracySec=1min
Unit=recon-sync.service

[Install]
WantedBy=timers.target
```

#### `~/bbrecon/systemd/recon-umbrella.service`

```ini
[Unit]
Description=BBRecon: Cisco Umbrella Investigate subdomain fetch
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
WorkingDirectory=%h/bbrecon
EnvironmentFile=-%h/bbrecon/config/env
Environment=PYTHONUNBUFFERED=1
Environment=PATH=%h/go/bin:/usr/local/go/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=/usr/bin/python3 %h/bbrecon/bbrecon/pipeline.py umbrella
TimeoutStartSec=7200
Nice=10
IOSchedulingClass=best-effort
IOSchedulingPriority=6
PrivateTmp=true
```

#### `~/bbrecon/systemd/recon-umbrella.timer`

```ini
[Unit]
Description=Timer for BBRecon: daily Cisco Umbrella subdomain fetch

[Timer]
OnCalendar=*-*-* 05:45:00
Persistent=true
RandomizedDelaySec=20m
AccuracySec=1min
Unit=recon-umbrella.service

[Install]
WantedBy=timers.target
```


---

*Guide saved at `/home/drew/pi-bb-recon-pipeline-guide.md`; companion source tree at `/home/drew/pi-bb-recon-pipeline/`.*

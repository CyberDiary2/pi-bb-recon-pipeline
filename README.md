# BBRecon — Raspberry Pi 4 Bug-Bounty Recon Pipeline

Always-on CT-driven recon pipeline and LAN dashboard for a Raspberry Pi 4,
with passive/active enrichment, Cisco Umbrella subdomain support, Nuclei
findings, diff alerts, backups, and systemd timers.

- **[Full build guide](GUIDE.md)**
- **Interactive bootstrap:** `./bootstrap.sh --help` (or `./pi-bb-recon-bootstrap.sh --help`)

Quick start on Raspberry Pi OS Lite 64-bit or Kali ARM64:

```bash
chmod +x bootstrap.sh
./bootstrap.sh --dry-run
./bootstrap.sh

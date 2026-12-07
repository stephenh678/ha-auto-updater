# Home Assistant Auto Updater (HA Auto Updater)

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)
[![HACS Validation](https://github.com/stephenh678/ha-auto-updater/actions/workflows/hacs.yaml/badge.svg)](https://github.com/stephenh678/ha-auto-updater/actions/workflows/hacs.yaml)
[![Validate with hassfest](https://github.com/stephenh678/ha-auto-updater/actions/workflows/hassfest.yaml/badge.svg)](https://github.com/stephenh678/ha-auto-updater/actions/workflows/hassfest.yaml)
[![GitHub Release](https://img.shields.io/github/v/release/stephenh678/ha-auto-updater)](https://github.com/stephenh678/ha-auto-updater/releases)
[![License](https://img.shields.io/github/license/stephenh678/ha-auto-updater)](LICENSE)

A custom Home Assistant integration that automatically installs available updates on a schedule — with backup protection, pre-flight disk space guards, granular category switches, auto-quarantine, custom event hooks, and full dashboard control.

> **Version:** 2.0.0 | **Requires:** Home Assistant 2024.11 or newer (also supports the Marketplace that replaced HACS in 2026.11)

---

## Why?

Home Assistant surfaces updates but won't install them for you. **HA Auto Updater** does — safely and on your terms:

- **Pre-flight safety guards:** Verifies host disk space (`min_disk_space_gb`) and aborts if HA is in Safe Mode.
- **Granular category control:** Toggle updates independently for Apps, HACS / Marketplace integrations, device firmware (anything with `device_class: firmware`), and HA Core/OS.
- **Backup before update:** Takes a full backup *right before* installing (only when there's actually something to install — never on a wasteful schedule).
- **Auto-Quarantine:** Automatically snoozes components that fail 3 consecutive runs for 7 days to prevent repeated failure loops.
- **Verified system updates:** Core/OS/Supervisor installs are confirmed by version on a later scan, never assumed. If HA restarts mid-run, the partial run is reconstructed and the rest of the queue resumes automatically.
- **Release cooldown & blocking entities:** Hold back brand-new versions for a few days, and skip automatic runs while guest or vacation mode is on.
- **Major-version & Beta protection:** Skips major version bumps and beta/RC releases by default.
- **Per-update snooze:** Lets you snooze a specific update for a few days when a release looks risky.
- **Automations & Event hooks:** Fires rich events (`ha_auto_updater_start`, `_finished`, etc.) on `hass.bus` for Node-RED and custom automations.
- **Notifications & Digest:** Persistent notifications, optional mobile push, and weekly summaries.

---

## Features

- **Scheduled updates** — runs hourly, daily, or weekly; run time is editable right from the device page
- **Category update toggles** — dedicated switches for Apps, HACS / Marketplace, Device Firmware, and Core/OS
- **Storage & Safe Mode guards** — aborts runs if free disk space is below minimum threshold or if HA is in Safe Mode
- **Auto-Quarantine** — automatically snoozes items failing 3 consecutive runs for 7 days
- **Backup before update** — triggers a full HA backup before installing (only when updates are pending)
- **Backup auto-purge** — deletes pre-update backups *it* created once they pass a configurable age
- **Major-version protection** — uses `AwesomeVersion` for strict SemVer and CalVer version checks
- **Beta/RC skipping** — optionally skips pre-release versions
- **Floating-version guard** — never auto-installs a move to or from `latest`, `dev`, `beta` or `stable`
- **Per-update snooze** — temporarily skip a specific update for N days via service call
- **Event Bus hooks** — fires structured events on `hass.bus` for external automations
- **Auto restart** — optionally restarts HA after installing HACS / Marketplace updates, which only load on restart (app, firmware and system updates never trigger it)
- **Interrupted-run recovery** — a run cut short by a Core/OS restart is written to history on startup and the remaining updates run in a follow-up pass
- **Release cooldown** — hold back each new version until it has been available a set number of days
- **Blocking entities** — skip automatic runs while guest, vacation or party mode (or any on/off entity) is on
- **Preview next run** — a button and a `dry_run` service that show what would install and why anything is skipped
- **Notification buttons** — Install now, Skip this run or Snooze from the pre-update notification on your phone
- **Health check after update** — after an app or device update, checks the other entities on that device came back and warns you if not
- **Skip a version** — leave one bad release alone with `skip_version`; the next version installs as normal
- **Quiet hours** — no automatic runs between two times you choose, even across midnight
- **Repairs integration** — quarantined updates and repeatedly failing backups appear under Settings → System → Repairs
- **Rich sensors** — pending count, failed count, last-run status/duration/count, next run, history, and binary sensor
- **Says why it didn't run** — the last-run-status sensor carries the blockers in its attributes, so "why didn't it run at 02:00?" is answerable from a dashboard
- **Reacts to updates as they appear** — update entities are watched, not polled, so a new update reaches the sensor in seconds rather than up to half an hour
- **Settings in their own store** — changing a setting no longer rewrites the config entry, which removes the reload race it could cause

---

## Installation

### Via HACS (recommended)

1. In Home Assistant, open **HACS → Integrations**.
2. Click the **⋮** menu (top right) → **Custom repositories**.
3. Add this repository:
   - **Repository:** `https://github.com/stephenh678/ha-auto-updater`
   - **Category:** `Integration`
4. Find **HA Auto Updater** in HACS, click **Download**, and restart Home Assistant.
5. Go to **Settings → Devices & Services → Add Integration**, search for **HA Auto Updater**, and complete the setup.

### Manual

1. Copy the `custom_components/ha_auto_updater` folder into your HA `config/custom_components/` directory.
2. Restart Home Assistant.
3. Add the integration via **Settings → Devices & Services → Add Integration → HA Auto Updater**.

---

## Documentation

Full configuration options, every entity, service, event hook, and troubleshooting guide:

➡️ **[Detailed documentation](custom_components/ha_auto_updater/README.md)**

---

## Contributing

Issues and pull requests are welcome. Please use the [issue tracker](https://github.com/stephenh678/ha-auto-updater/issues) for bugs and feature requests.

## Contributors

- [@stephenh678](https://github.com/stephenh678) — Author & Lead Maintainer
- **Antigravity AI** — AI Coding Assistant & Co-Developer (Google DeepMind)

---

## License

Released under the [MIT License](LICENSE).

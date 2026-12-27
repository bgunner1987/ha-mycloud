# <img src="images/icon.png" alt="WD My Cloud App Icon" width="100"> ha-mycloud

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=bgunner1987&repository=ha-mycloud&category=Integration)

Home Assistant integration for Western Digital My Cloud NAS devices.

This integration is powered by the [wdnas-client](https://github.com/J-shw/wdnas_client) Python library, which handles all communication with the NAS.

---

## Features
- **System Status**: Monitor CPU and memory usage of your My Cloud device.
- **Device Information**: See key details like serial number, name, and firmware version.
- **Disk Information**: See key details about disks, including their health status.
- **Volume Information**: View all volumes size, encryption status and more.
- **Optional sleep-aware polling**: Check disk power state over SSH before calling the WD API, retaining the last successful sensor values while disks sleep.

---

## Installation

### HACS (Recommended)
1. Add [bgunner1987/ha-mycloud](https://github.com/bgunner1987/ha-mycloud) as a custom integration repository in HACS and install the latest release (version `1.4.0` or newer). Home Assistant 2026.8 or newer is required.
2. Search for "WD My Cloud" and install the integration.
3. Restart Home Assistant.

### Manual
1. Copy the `custom_components/mycloud` folder into your Home Assistant `custom_components` directory.
2. Restart Home Assistant.

---

## Configuration

> [!IMPORTANT]  
> The Admin account can only be active in one place at a time (either the NAS Web UI or this integration).

1.  Go to **Settings** > **Devices & Services**.
2.  Click **Add Integration** and search for "**WD My Cloud**".
3.  Fill in the form. The integration logs in once to check the details and reads the NAS serial number, so the same NAS cannot be added twice.

### Installation parameters

| Parameter | Description |
|---|---|
| **Host** | IP address or host name of the NAS, e.g. `192.168.1.10` or `wdmycloud`. Without `http://` or `https://`. |
| **Username** | An **admin** account of the NAS web interface. |
| **Password** | The password of that account. |
| **Version** | `2` for firmware 2.x (My Cloud OS 3) or `5` for firmware 5.x (My Cloud OS 5). |

The SSH fields of the same form belong to the optional sleep-aware polling described below. Leave them as they are unless you want to use it.

### Options

All settings except host and credentials can be changed later under **Configure**. Saving reloads the integration.

| Option | Default | Description |
|---|---|---|
| **Update interval** | 600 s (minimum 30 s) | How often the WD API is read. In sleep-aware mode, the minimum spacing between full snapshots. |
| **Enable sleep-aware polling** | off | Check over SSH whether the disks sleep before reading the WD API. |
| **Disk power probe method** | `hdparm` | `hdparm` or `smartctl (SAT)`; see below. |
| **Disk power probe interval** | 10 s (minimum 10 s) | How often the SSH probe runs while it succeeds. |
| **SSH port / username / password** | 22 / `root` / empty | SSH login for the probe. |
| **Drive devices** | `/dev/sda,/dev/sdc` | Whole-disk paths the probe checks. |

### Unavailable NAS and re-authentication

If the NAS cannot be read (network error, timeout, HTTP error, failed SSH probe), its entities become unavailable until the next successful read. The outage is logged once and the recovery once. Reading the WD API is limited to 60 seconds per update.

If the NAS rejects the stored credentials, Home Assistant shows a **Re-authenticate** notice. Enter the new username and password there; the integration checks them against the same NAS and reloads. You do not need to delete and re-add the integration.

### Removing the integration

1. Go to **Settings** > **Devices & Services** > **My Cloud**, open the menu of the entry and choose **Delete**. This also deletes the stored snapshot and the stored SSH host key of this NAS.
2. If you installed it through HACS, remove **WD My Cloud** in HACS as well and restart Home Assistant.

### Optional sleep-aware polling

Sleep-aware polling is disabled by default, so the integration only uses the WD API. It can be enabled during setup or later in the integration's **Configure** dialog; an installation where it was enabled before keeps it enabled until you switch it off there. Set:

- **Enable sleep-aware polling**: enabled
- **Disk power probe method**: `hdparm` (compatible default) or `smartctl (SAT)`
- **Disk power probe interval**: `10` seconds by default and minimum
- **SSH port**: `22` (default)
- **SSH username**: use the external login name which actually works in PuTTY
- **SSH password**: the corresponding SSH password
- **Drive devices**: comma-separated whole-disk paths, for example `/dev/sda,/dev/sdc`

#### Limits of the SSH probe

The probe never blocks Home Assistant, even with old NAS firmware:

- **Time limit:** connecting, logging in, running the command and closing each have a limit of 5 seconds. A probe that runs into it fails closed and is reported as `timeout`.
- **Pause after failures:** after a failed probe, the next one waits twice as long as the previous wait, starting from the probe interval and up to 15 minutes (10, 20, 40 … 900 seconds). The first successful probe returns to the normal interval. The current wait is shown as `next_power_probe_delay_seconds` in the diagnostics.
- **Key exchange:** the probe offers only Curve25519, ECDH and the fixed Diffie-Hellman groups 14, 16 and 18. It does not offer Diffie-Hellman group exchange (`diffie-hellman-group-exchange-*`). With group exchange the NAS sends a prime of its own choice, and checking that prime takes 0.2 seconds of CPU time per connection on a fast PC, several seconds on slower hardware or with large primes. During that check Python's global interpreter lock is held, so Home Assistant stalls even if the check runs in a worker thread. An SSH server that offers nothing but group exchange is reported as `algorithm_negotiation_failed`.
- **No local SSH files:** the probe reads no `~/.ssh` configuration, keys or certificates and uses no SSH agent or Kerberos.

#### How the probe works

The feature requires SSH to be enabled on the NAS and the SSH user to have permission to run the selected fixed probe. The compatible default uses `/usr/bin/hdparm -C`. The optional `smartctl (SAT)` method uses `smartctl -d sat -n standby,3` and recognizes `IDLE_A`, `IDLE_B`, and `IDLE_C` as awake states on devices where hdparm reports `unknown`. It requests CHECK POWER MODE only—no SMART attributes, device identification, or self-test—and requires smartctl 7.2 or newer. Device paths are restricted to whole SATA/SCSI disk names such as `/dev/sda`; shell fragments and partition paths are rejected.

Both setup and options forms show drive devices as a serializable text field. On submission, paths are trimmed, validated, and stored in canonical comma-separated form. Invalid input displays an error at the drive-devices field; no settings are saved. Validation applies even when sleep-aware polling is disabled, and the SSH client independently validates device paths before constructing any commands.

On the WD My Cloud EX2 Ultra, the external SSH login name can be `sshd` even though the shell opened after login displays `root`. Enter the same username which successfully authenticates in PuTTY; do not infer it from the shell prompt.

The EX2 Ultra can impose a very small session limit on this special `sshd` account. The short-lived SSH lifecycle prevents Home Assistant from permanently occupying a slot, so later PuTTY and WD web-interface logins are not blocked by an idle integration connection. A probe can still fail closed while all available SSH slots are temporarily occupied.

In sleep-aware mode, one internal lightweight loop runs on the separate `power_probe_interval` (default and minimum 10 seconds). Existing entries which stored the former 60-second default are migrated once to 10 seconds; other explicitly configured values are preserved. The `update_interval` (default 600 seconds) remains the legacy polling interval and becomes the minimum spacing for periodic full API snapshots in sleep-aware mode. Each power check opens one short-lived SSH connection and one exec channel; the limits above apply to it. The hdparm method runs `/usr/bin/hdparm -C` for all validated devices; the smartctl method runs one framed SAT power check per validated device within that same channel and records each exit status separately. Output is matched by its exact validated device header rather than by position. Missing, duplicate, unexpected, or ambiguous sections fail the complete probe closed. Connection, command, and cleanup waits are bounded, and no immediate connection retry is made. The connection is closed before returning—even for `unknown`, errors, or cancellation—and no connection remains open during the roughly 2- and 5-second follow-up waits. A lock prevents overlapping checks.

When no drive reports `standby` but at least one reports `unknown`, bounded follow-ups occur about 2 and 5 seconds after the initial check. They stop immediately on any `standby` result or once every drive is safely `active/idle`. The WD API is contacted only when **every** configured drive reports `active/idle`:

- At startup, one full poll is pending, whether or not a stored snapshot exists.
- The first all-active check performs that full poll (system info, system status, device info, and firmware version).
- Further all-active checks use the recent snapshot without contacting or logging in to the WD API until the API interval becomes due.
- Any observed `standby` blocks API access and arms one immediate poll for the next all-active state.
- `unknown`, a malformed response, timeout, SSH failure, or host-key mismatch always blocks API access but does **not** rearm the current wake phase. If a sleep phase produced only `unknown`, a later all-active check may refresh once the API interval is due.
- The wake-phase state is not persisted. After a Home Assistant restart, already-awake disks may be queried once again.

This avoids repeatedly resetting the NAS standby timer: continuous all-active operation can refresh only at the configured API interval, while a definitely observed standby-to-active wake phase may refresh immediately. An API failure consumes the attempt and the same interval gate prevents a rapid retry loop, including after another quick standby transition. A safe all-active poll handles one HTTP 403 by calling `login()` once and repeating the complete snapshot once on the same opened client; a second 403 stops immediately and starts re-authentication. Subsequent blocked checks retain cached values (or report no available cache). When selected, smartctl is used only for CHECK POWER MODE; the integration does not use `/tmp/standby`.

The shorter probe interval and bounded follow-ups catch transitions the old 60/600-second cadence missed. A complete standby/wake cycle between two checks can still be missed; the interval fallback ensures a later confirmed all-active state can eventually refresh even if only `unknown` was observed.

After a successful full refresh, the four WD API results are saved in Home Assistant storage. While the disks sleep, the entities keep those values with `data_stale: true` and an unchanged `last_successful_update`. While the SSH probe fails or the last WD API attempt failed, the NAS entities are unavailable. A confirmed all-active state with a recent successful snapshot remains `data_stale: false` even when no full poll is due. Sleeping entities show `standby` as on and `active/idle` as off. Each conclusive raw result updates that disk's runtime-only confirmed state immediately, even when another disk is unknown. A raw `unknown` retains the affected disk's last confirmed visible state while still blocking the WD API for that cycle; an SSH or command failure makes the NAS entities unavailable. A Sleeping entity is unavailable only until that disk has produced its first conclusive result since the integration started. Confirmed power states are not persisted across restarts. The next conclusive result immediately replaces the retained display state.

The 10-second loop does not publish a new coordinator snapshot for an unchanged successful result and does not rewrite the cache; it only refreshes the entity attributes. It publishes a snapshot for a relevant power/diagnostic transition, failure-count change, or full API snapshot. Home Assistant registers this permanent loop as a Config Entry background task, so it does not delay bootstrap and is automatically cancelled with the entry lifecycle. Every permitted complete sleep-aware snapshot uses a fresh, short-lived `wdnas-client` and closes its local `aiohttp` session immediately afterward. The client library exposes no documented OS 5 server-side logout operation, so the integration does not invent or call an undocumented endpoint; any server-side session lifetime remains NAS-controlled. Legacy mode retains its established client lifecycle. The owned loop and all SSH/HTTP resources are cancelled or closed on integration unload.

On the first setup there is no snapshot to retain. Setup then does no NAS I/O: only the **My Cloud Power Probe** sensor is created, and the NAS entities appear after the first full snapshot, which is read as soon as all configured disks are awake. The integration never wakes the disks by itself.

Physical disk entities in sleep-aware mode match API names exactly to the basename of validated device paths: `sda` to `/dev/sda`, `sdc` to `/dev/sdc`. API and configuration order do not matter. Unconfigured or orphan API rows such as `sdb` are skipped for all physical disk sensors. Existing registry entries for orphan disks may remain unavailable after upgrading; they are not automatically deleted. SSH commands use only the independently validated configured paths, never API names.

The first successful SSH connection uses trust on first use (TOFU): Home Assistant stores the server's SHA-256 host-key fingerprint and requires the same key on later connections. If the NAS host key legitimately changes, verify the new key independently and re-create the integration to establish a new trust record.

AsyncSSH receives an explicit empty known-hosts object, not empty bytes or `None`. This prevents fallback to ambient `~/.ssh/known_hosts` while keeping the integration's TOFU/pin-verification callback mandatory.

### Diagnosing unavailable entities

If the NAS entities stay unavailable, inspect the **My Cloud Power Probe** sensor in **Developer Tools > States**. Sleep-aware mode creates this diagnostic sensor even before the first API snapshot, and it stays available while the NAS entities are unavailable. Its identity is scoped to the config entry. The integration's **Download diagnostics** command exports the same safe runtime fields without passwords, account names, host addresses, keys, or raw SSH output. The [troubleshooting guide written for version 1.3.12](docs/sleep-aware-v1.3.12.md) describes option reload verification, the complete command protocol, and a standalone real-SSH diagnostic.

Its attributes include `integration_version`, `next_power_probe_delay_seconds`, `configured_power_probe_method`, `effective_power_probe_method`, `checked_devices`, `device_probe_results` (state and individual exit status), `ssh_command_exit_status`, `probe_loop_status`, `probe_loop_running`, `api_poll_decision`, `polling_block_reason`, `api_stage`, `api_interval_remaining_seconds`, and `next_periodic_api_poll_at`. Probe failures distinguish `device_missing` and `program_missing` from transport, command, and format failures.

- `last_power_check`: timestamp of the latest power probe, even on failure.
- `last_successful_power_check`: timestamp of the latest successfully executed and parsed SSH command, including a result containing `unknown`.
- `last_conclusive_power_check`: timestamp of the latest probe in which every configured disk returned `active/idle` or `standby`.
- `consecutive_probe_failures`: consecutive SSH probe exceptions since the last parsed result.
- `consecutive_command_timeouts`: consecutive command-stage timeouts, reset by any successful probe.
- `raw_power_states`: current per-drive SSH probe result used by the API safety gate.
- `power_states`: backward-compatible alias of `raw_power_states`.
- `last_confirmed_power_states`: latest runtime-only conclusive state retained independently for each disk and used only by Sleeping entities.
- `power_state_stale`: true when the current raw probe is missing, failed, or contains `unknown`.
- `power_probe_status`: `pending`, `disabled`, `ok` (a readable probe, including standby/mixed), `unknown` (the selected probe explicitly reports unknown), or `error`.
- `power_probe_type`: `hdparm_power_state` or `smartctl_sat_power_state`.
- `power_probe_error_type`: current failure category, or null after a successful probe.
- `power_probe_error_stage` and `power_probe_error_duration_seconds`: safe operation stage and bounded runtime diagnostics.
- `last_power_probe_error`: safe description of the current error, cleared on recovery.
- `api_poll_allowed`: true only when every configured disk is explicitly `active/idle` in the same current raw probe.
- `api_block_reason`: `not_checked`, `probe_error`, `unknown`, `standby`, or `mixed`; null when the raw probe allows API access.

Failure categories are `authentication_failed`, `host_key_mismatch`, `algorithm_negotiation_failed`, `connection_failed`, `command_failed`, `timeout`, and `parse_failed`. Nonzero command exits and malformed hdparm/smartctl responses produce explicit diagnostics; a valid explicit `unknown` response is not a parser error. Partial results on a failed probe are discarded and every configured drive is reported unknown.

The first two consecutive command-stage timeouts are logged at debug level; the third is promoted to one warning and identical later repetitions are suppressed. Other failures and each changed safe cause emit one concise warning containing only allowlisted diagnostics, without an exception traceback. Recovery is logged once, and a later failure begins a new phase. Authentication and host-key failures remain distinguishable. Raw exception messages, server output/algorithm lists, usernames, passwords, host-key contents, fingerprints, and original traceback frames/locals are **not** sent to logging handlers. Changing only sensitive free text does not cause another log entry.

These diagnostics are runtime-only and are not saved in the persistent NAS cache. They are also recorded and logged if no cache exists. No legacy SSH algorithms are enabled. An SSH/probe failure always blocks WD API access; unlike an observed standby state, a transient error or `unknown` does not immediately rearm the current wake phase.

The same attributes expose the complete-snapshot lifecycle:

- `last_api_attempt`: timestamp of the latest actual complete WD API attempt, or null before the first attempt.
- `last_api_attempt_status`: `never`, `success`, or `error`.
- `last_api_error_type`: safe category such as `authentication_failed`, `timeout`, `connection_failed`, `invalid_response`, or `api_error`.
- `last_api_error`: fixed-vocabulary safe summary, cleared after the next successful snapshot.

The first API failure and each changed safe cause produces one warning. Identical consecutive causes are deduplicated. Raw response bodies, passwords, tokens, cookies, headers, and original exception messages are neither placed in attributes nor passed to log handlers.

### Disks rarely sleep

WD My Cloud devices put their disks to sleep after about 10 minutes without disk access. `tools/nas_sleep_check.sh` shows what interrupts these quiet periods: this integration, another device on the network, or a service on the NAS itself. Log in to the NAS over SSH and run:

```sh
curl -fsSL https://raw.githubusercontent.com/bgunner1987/ha-mycloud/main/tools/nas_sleep_check.sh -o /tmp/check.sh
sh /tmp/check.sh 60
```

The number is the observation time in minutes; Ctrl+C ends it early and still prints the report (in German). For every quiet period of a minute or more that ended, the report names the programs that were active, whether a sleeping disk was woken, and whether the disk was needed for swap space.

To measure a whole night without keeping the window open, add `hintergrund` (background) and read the report the next day:

```sh
sh /tmp/check.sh 480 hintergrund
cat /tmp/mycloud_sleep_report.txt
```

If the report shows accesses without naming a program, run `tools/nas_who_wakes.sh` the same way (as root). It runs for 65 minutes in the background, uses the kernel's own access log and names the program and the changed file for every access. For that time it switches on `vm.block_dump` and then restores the old value. This report can contain file names.

`nas_sleep_check.sh` only reads, changes no setting and keeps its notes in RAM. The report contains no passwords, file names or public IP addresses, but it does list local IP addresses, running programs and scheduled jobs.

> [!WARNING]
> SSH credentials grant powerful access, especially when using `root`. Home Assistant stores the configured password, and backups may contain it. Use a dedicated/restricted SSH account where the NAS supports one, protect Home Assistant and its backups, and never reuse this password elsewhere.

---

## Supported Devices & Contributing

### Tests

There are two test suites, both for Python 3.14:

- `tests/` covers the coordinator, the SSH probe and the sensors with Home Assistant stubbed out. It includes real AsyncSSH handshakes against local servers, among them one with the key exchange set of an old OpenSSH 5 server.
- `tests_ha/` runs setup, unload, reauth, config and options flows, diagnostics and the sleep-aware loop in a real Home Assistant through `pytest-homeassistant-custom-component`.

```bash
pip install -r requirements-test.txt
python -m pytest -p no:homeassistant tests --cov=custom_components.mycloud
python -m pytest tests_ha --cov=custom_components.mycloud --cov-append --cov-fail-under=95
python -m ruff check .
```

GitHub Actions runs both suites, Ruff, HACS validation and Hassfest.

Wake-phase regressions exercise the real coordinator on a deterministic virtual timeline using its configured interval; NAS API responses and the Home Assistant scheduler interface are isolated. Platform tests execute the actual setup and sensor classes with reordered/orphan disks. Local loopback AsyncSSH server tests perform real handshakes with ephemeral keys to verify TOFU, pinned reconnects, and rejection of mismatches even when an ambient known-hosts file trusts the presented key.

### Devices

This integration currently supports V2 and V5 firmware. You can see a list of tested models in the client library's documentation:

* **[View Known Supported Models](https://github.com/J-shw/wdnas_client/blob/dev/docs/SUPPORTED_MODELS.md)**

**Want to add your device?**

If your model isn't on the list, or if you have a different firmware version, I'd love to add support for it. Please **[open a GitHub Issue](https://github.com/bgunner1987/ha-mycloud/issues/new?template=new_device_request.md)** and we can work together to get it added.

---

## Example
<img alt="Screenshot of integration use in Home Assistant" src="https://github.com/user-attachments/assets/0b93e3d9-71ba-4386-93f2-75c210a65656" />

---

## Entities

This integration provides the following entities. Entity IDs start with the name of the NAS (here `wd_my_cloud`); `[disk_name]` and `[volume_name]` are replaced by the names found on your device. The on/off entities are in the `sensor` domain.

### Sensors
* **CPU Usage**: `sensor.wd_my_cloud_cpu_usage`
* **Memory Usage**: `sensor.wd_my_cloud_memory_usage`
* **Total Storage**: `sensor.wd_my_cloud_total_storage`
* **Used Storage**: `sensor.wd_my_cloud_used_storage`
* **Unused Storage**: `sensor.wd_my_cloud_unused_storage`
* **Disk Temperature**: `sensor.wd_my_cloud_disk_[disk_name]_temperature`
* **Disk Size**: `sensor.wd_my_cloud_disk_[disk_name]_size`
* **Volume Size**: `sensor.wd_my_cloud_volume_[volume_name]_size`

### On/off sensors
* **Disk Healthy**: `sensor.wd_my_cloud_disk_[disk_name]_healthy`
* **Disk Sleeping**: `sensor.wd_my_cloud_disk_[disk_name]_sleeping`
* **Disk Failed**: `sensor.wd_my_cloud_disk_[disk_name]_failed`
* **Disk Over Temperature**: `sensor.wd_my_cloud_disk_[disk_name]_over_temperature`
* **Volume Mounted**: `sensor.wd_my_cloud_volume_[volume_name]_mounted`
* **Volume Unlocked**: `sensor.wd_my_cloud_volume_[volume_name]_unlocked`
* **Volume Encrypted**: `sensor.wd_my_cloud_volume_[volume_name]_encrypted`

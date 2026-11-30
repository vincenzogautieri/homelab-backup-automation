# Homelab Backup Automation

🇮🇹 [Leggi in italiano](README.it.md)

> Bash and Python automation for a Proxmox homelab: on-demand backup-server power management, backup orchestration, integrity verification, local attestation, retention, garbage collection and outcome reporting.

This repository contains the standalone backup automation extracted from [`homelab-selfhosted`](https://github.com/vincenzogautieri/homelab-selfhosted). The main Proxmox VE (PVE) host coordinates the daily backup lifecycle of a separate Proxmox Backup Server (PBS), normally powered off outside the backup window.

The objective is to reduce repetitive work, coordinate dependencies, validate backup coverage and report exceptions while limiting unnecessary hardware uptime. The project is personal and was developed with AI-assisted learning; the backup itself uses deterministic Bash/Python logic, not AI decisions.


## What it does

The orchestrator follows six operational stages, with additional local validation between native verification and maintenance:

1. **Wake** — send a Wake-on-LAN packet to PBS.
2. **Wait** — poll reachability and allow a post-boot grace period.
3. **Backup** — run `vzdump` in snapshot mode.
4. **Verify** — run native PBS integrity verification, then collect and validate local evidence with Python.
5. **Prune & garbage collection** — apply PBS retention and reclaim eligible unused chunks.
6. **Shutdown** — request PBS shutdown over SSH and report the outcome.

A nonblocking lock prevents overlapping executions of this orchestrator. The documented environment covers seven unprivileged LXC containers. Although `vzdump --all 1` can select VMs as well, the local verifier is specifically designed for LXC, not VM attestation.

## Architecture

```mermaid
flowchart TD
    T[Cron] --> O[backup-orchestrator.sh]
    O -->|Wake and coordinate| B[PBS 4.2 - ZFS datastore]
    O --> P[PVE 9.2.4 - seven LXC]
    P -->|Backup data| B
    O -->|After native verify| C[pbs-backup-collect.py]
    C -->|Two calls| V[pbs-backup-verify.py]
    P -->|Task log and config| C
    P -->|Task log and config| V
    O -->|Cycle log| V
    C -->|Validated evidence| J[Local JSON attestation]
    C -->|Exit status| O
    O -->|Exit status| K[Uptime Kuma Push]
```

The diagram shows functional relationships rather than network topology. PBS verification output is recorded in the orchestrator log. The collector reads historical volume configurations from PBS through PVE. Telegram is a separate Proxmox notification integration, not a direct call from these scripts.

| File | Responsibility |
| --- | --- |
| [`backup-orchestrator.sh`](backup-orchestrator.sh) | Lifecycle, concurrency, error handling and reporting |
| [`pbs-backup-collect.py`](pbs-backup-collect.py) | Evidence collection, historical/current volume comparison and atomic JSON publication |
| [`pbs-backup-verify.py`](pbs-backup-verify.py) | Validation of task identity, log evidence, coverage, integrity and freshness |
| [`crontab.example`](crontab.example) | Commented scheduling examples |

## Backup workflow

### 1. Wake the backup server

Before waking PBS, the Bash script acquires a nonblocking `flock` on its local lock file. A concurrent invocation exits with code `1` before the notification trap is installed. This lock does not prevent independent PVE backup jobs.

The script sends the magic packet through the configured bridge using `/usr/sbin/etherwake -i "$INTERFACE" "$MAC_PBS"`. The Wake-on-LAN command itself has no explicit exit-status check in the supplied implementation.

### 2. Wait for PBS availability

The script polls PBS with `ping`, with up to 36 attempts, five-second intervals and a 15-second grace period after reachability. Ping duration also counts toward elapsed time: this is not a strict three-minute wall-clock timeout or an authenticated service-readiness check. If PBS remains unreachable, the cycle exits with an error.

### 3. Run Proxmox backups

The public source retains the following backup options (excerpt, not an instruction to run):

```bash
vzdump --all 1 \
  --exclude-path "/var/lib/docker/volumes/ollama_ollama_data/_data/models/*" \
  --storage example-pbs-storage --mode snapshot --remove 0 --quiet 1
```

The exclusion is intended to avoid copying re-downloadable Ollama model files; its effectiveness and restore implications need separate verification. The PVE storage identifier above is illustrative. Snapshot mode does not guarantee application-consistent database recovery. Retention is handled by PBS rather than `vzdump`. A backup failure stops the cycle and leaves PBS running for investigation.

### 4. Verify backup integrity and collect evidence

Native verification invokes `proxmox-backup-manager verify-job run $VERIFY_JOB_ID` over SSH. A failed command stops the cycle. After successful native verification, the Bash orchestrator invokes the collector, which calls the verifier twice with `--pre-shutdown`.

The verifier checks:

- Ordered, unique cycle markers, a final native `TASK OK` and task time boundaries.
- Coverage of every configured LXC and its root filesystem and eligible storage-backed mounts (`backup=1`). Unsupported raw LXC mounts are rejected.
- Unique snapshot, completion and verification records; all newly created CT snapshots must appear among verified snapshots.
- Required integrity markers (`pct.conf.blob`, `root.pxar.didx`, `catalog.pcat1.didx` and two zero-error results per new snapshot), skipped new snapshots and a maximum snapshot age of 36 hours.

The collector removes the previous attestation when collection starts, after root and destination checks. It confirms the verified task ID, extracts historical snapshot configurations and compares them with current volume definitions. Before publishing, it rechecks the task, verifier result, container inventory and volumes.

The resulting local JSON includes the version, UTC creation time, backup task, PVE storage and per-container snapshot/volume records. It is written using a temporary file with mode `0600`, `fsync` and `os.replace`.

An attestation is local evidence from **before** maintenance and shutdown; it is not signed proof of recovery or authorization to update software. Its presence alone does not establish a successful cycle: an earlier file can remain if the collector is never reached, and a later maintenance failure can occur after publication. The verifier itself writes no JSON. Its default mode checks final cycle markers; `--pre-shutdown` checks the earlier stages.

On November 26, 2026, the validation rule was corrected: PBS verification can include historical snapshots as well as newly created ones. The verifier therefore requires all new snapshots to belong to the verified set (`set(created).issubset(set(verified))`), while retaining coverage, uniqueness and integrity checks. The documented offline check found 7 new snapshots, 14 verified (7 additional historical snapshots), none missing and no integrity errors among the new snapshots.

### 5. Apply retention and reclaim storage

Retention is applied by the PBS prune job, separately from backup creation. The documented policy per backup group is:

| Rule | Value |
| --- | ---: |
| Keep Last | 3 |
| Keep Daily | 7 |
| Keep Weekly | 4 |
| Keep Monthly | 6 |
| Keep Yearly | 1 |

Prune removes snapshots no longer retained; garbage collection reclaims eligible unreferenced chunks. Protected snapshots are excluded from pruning but are not necessarily immutable. Pending removals do not necessarily indicate an error.

Collector, prune or garbage-collection failures are recorded without skipping the remaining maintenance and shutdown attempts. This design keeps the server lifecycle manageable even when local attestation fails; it is not a policy that blocks pruning on attestation failure.

### 6. Shutdown and report the outcome

PBS receives a remote `shutdown -h now` request. Command acceptance is logged separately from actual physical shutdown, which is not independently checked by the script.

| Condition | Behavior |
| --- | --- |
| Backup or native verification failure | Stop; leave PBS on for diagnosis |
| Collector, prune, GC or shutdown-command failure | Record warning; attempt remaining stages; return `1` |
| Successful documented workflow | Return `0` |
| Kuma notification failure | Log a warning; preserve previous exit code |

The `EXIT` trap reports the outcome to Uptime Kuma Push (`up` for `0`, `down` otherwise). Its URL is read from a local protected file, not embedded in source. A report attempt is not evidence that a notification was received. Kuma runs on the main host, so it is not an independent always-on observer.

## Power management strategy

### Main Proxmox host

The main node has a separate nightly shutdown and RTC wake-up strategy, with an approximately seven-hour off window. It is not part of the backup workflow and must be scheduled to avoid backup or maintenance overlap.

### Backup server

PBS normally remains off and is woken on demand for the daily cycle. This design aims to reduce unnecessary idle runtime; no wattage, energy savings or financial savings were measured.

## Scheduling and configuration

[`crontab.example`](crontab.example) uses commented placeholders rather than live schedules. Review timing and permissions before enabling any job.

<details>
<summary>Requirements and configuration boundaries</summary>

- Compatible PVE/PBS hosts, configured PBS datastore, prune and verify jobs, Wake-on-LAN support and authenticated SSH access.
- Bash, `flock`, `etherwake`, `ping`, `ssh`, `curl`, `vzdump`, `pvesh`, `pvenode`, `pct`, `pvesm`; Python 3.9+ with standard-library `zoneinfo` and timezone data.
- Executable helpers at the paths expected by the scripts; an existing protected attestation directory; a compatible cron `PATH` and timezone matching Bash log timestamps.
- `DATASTORE` is the PBS-side datastore; the PVE storage identifier in the Bash backup command and collector's `STORAGE` must agree. The public examples are `example-datastore` and `example-pbs-storage` respectively.
- Local IP/MAC addresses, job IDs, SSH key and Kuma URL must be configured privately. The public copies retain the deployed root SSH and `StrictHostKeyChecking=accept-new` approach; prefer independently verified host identity and restricted privileges in a new implementation.

The public scripts retain Italian log markers because the verifier parses them. Do not translate these strings independently. The placeholders and operational commands must be reviewed in an isolated environment before use; these files are not installation instructions.

</details>

## Operational results

| Stage on November 26 (post-fix manual cycle) | Cumulative elapsed time |
| --- | ---: |
| Backup completed | 6 min 21 s |
| Native verification OK | 13 min 40 s |
| Attestation collected | 14 min 23 s |
| Shutdown request accepted | 25 min 30 s |

Prune and GC completed, GC reported `TASK OK`, and the cycle exited `0`. Physical shutdown and notification receipt were not independently verified.

| Datastore metric (same date) | Observation |
| --- | ---: |
| Logical data | 634.691 GiB |
| On-disk data | 68.836 GiB |
| Deduplication factor | 9.22× |
| On-disk/logical ratio | 10.85% |
| Garbage removed | 229.459 MiB (185 chunks) |
| Pending removals | 228.573 MiB (184 chunks) |

These are point-in-time datastore metrics, not single-backup sizes or savings guaranteed by the automation.

## Security note

These three scripts are transcribed, redacted copies of the supplied operational sources, with identifiers and formatting adapted for publication; they are not byte-for-byte server copies. Their logic and known limitations are retained. Review the local configuration, log format, permissions and destructive operations before adaptation.

Keep actual credentials, keys, webhook URLs, network identifiers, raw logs and real attestations outside the public repository. `.gitignore` is an additional safeguard, not a way to remove tracked files or secrets from Git history.

Integrity verification and local attestation do not replace restore tests. The public source copies have not undergone a new end-to-end test.

## Relationship to the main homelab

[`homelab-selfhosted`](https://github.com/vincenzogautieri/homelab-selfhosted) documents the wider infrastructure: Proxmox, LXC, Docker, private networking, DNS, Nextcloud, n8n, local AI and monitoring. This repository focuses on backup orchestration, validation, exception handling and operational reliability — practical skills relevant to process automation and systems integration.

References: [Proxmox VE documentation](https://pve.proxmox.com/pve-docs/) · [Proxmox Backup Server documentation](https://pbs.proxmox.com/docs/)

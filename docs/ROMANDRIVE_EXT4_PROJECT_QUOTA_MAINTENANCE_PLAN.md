# RomanDrive ext4 project quota maintenance plan

**Status: BLOCKED — owner approval and pre-maintenance evidence are required.**

This is a proposed offline maintenance plan only. No filesystem command in this document has been run against `roman-server`. It does not authorize a maintenance window or a change to `/srv/data`.

## Current evidence

- **VERIFIED, live point sample at 2026-12-22 15:41 UTC:** `/srv/data` is `/dev/sdd1`, ext4 UUID `dd635258-6475-4588-b5c5-5de99eeed185`, mounted `rw,relatime` without `prjquota` or `pquota`. The filesystem was reported clean, with 983,349,346,304 bytes total and 971,500,175,360 bytes available.
- **VERIFIED, live point sample at 2026-12-22 15:41 UTC:** ext4 `project` and `quota` features were absent. `lsattr -pd /srv/data` returned project ID 0 without the inheritance flag. The storage provisioner and deployment controller therefore remain opt-in and the broker is not active.
- **VERIFIED, live point sample at 2026-12-22 15:41 UTC:** `/srv/data/romandrive` did not exist. The filesystem had 1,830,363,136 bytes in use. Existing top-level HDD data includes the PgBackRest repository on the same HDD. This does not identify all future writers or reserve their growth.
- **NOT VERIFIED:** A restorable independent off-host backup of the current HDD data is not configured. The owner has not selected an off-host destination.
- **OWNER REVIEW REQUIRED:** At the 2026-12-22 15:41 UTC sample, both root SSD and HDD overall SMART self-assessments reported `PASSED`. Root SSD raw attributes 5/197/198/199 were 1/1/2/6. HDD values were 0/0/0/1 at 37°C. Review the complete device-health report and maintenance risk before proceeding. No SMART self-test was started. No storage device should be identified by a transient `/dev/sdX` name; validate the UUID before every operation.

The e2fsprogs `tune2fs(8)` documentation describes `project` as the project-quota tracking feature and `-Q prjquota` as the project quota inode setting. The host reported e2fsprogs 1.47.2 during the audit. Review the manual installed on the server against the proposed commands before execution: [Ubuntu tune2fs(8) manual](https://manpages.ubuntu.com/manpages/resolute/man8/tune2fs.8.html), [Debian e2fsprogs tune2fs(8) manual](https://manpages.debian.org/bookworm/e2fsprogs/tune2fs.8.en.html).

## Required owner decisions before scheduling

1. Select and verify a separate off-host backup destination for all existing `/srv/data` content. Complete a representative restore before maintenance. Same-HDD PgBackRest is not a recovery copy for this change.
2. Review the full SMART report for each affected disk, including the root SSD values above, and decide whether any hardware condition requires repair or replacement first.
3. Identify every current and scheduled writer on `/srv/data`, including Docker mounts, backup jobs, restore validation, application snapshots, and any manually managed processes. Agree on a quiesce and resume sequence.
4. Approve the maintenance window, expected outage, filesystem UUID, proposed e2fsprogs commands, and the no-automatic-repair rule below.
5. Confirm there is enough independent backup capacity and that the rollback owner and recovery operator are available during the window.

## Pre-maintenance checks

Run read-only checks first and stop if any identity or health result differs from the evidence above:

```sh
findmnt --json --target /srv/data --output TARGET,SOURCE,UUID,FSTYPE,OPTIONS
blkid -s UUID -o value /dev/disk/by-uuid/dd635258-6475-4588-b5c5-5de99eeed185
tune2fs -l /dev/disk/by-uuid/dd635258-6475-4588-b5c5-5de99eeed185
df -B1 /srv/data
du -x -B1 --max-depth=1 /srv/data
```

Verify the canonical UUID path resolves to the filesystem mounted exactly at `/srv/data`, and that it is ext4. Save sanitized before-state outputs, including free bytes, features, mount options, and the identified writer inventory. Do not print credentials or file contents. Do not continue if the device, UUID, mountpoint, filesystem, SMART health, free capacity, or writer set is unexpected.

## Offline activation sequence

1. Enter the approved maintenance window. Quiesce only the owner-approved `/srv/data` writers using their documented controls. Verify no active writer remains. Do not force-kill processes and do not stop unrelated services outside the approved sequence.
2. Unmount `/srv/data`. If the unmount reports busy, stop and investigate; do not use lazy or forced unmount.
3. Run the non-modifying precheck:

   ```sh
   e2fsck -f -n /dev/disk/by-uuid/dd635258-6475-4588-b5c5-5de99eeed185
   ```

   Stop if it reports an error, an unclear result, or any proposed repair. No repair option or `-y` is allowed in this plan.

4. After a second UUID and device identity check, enable ext4 project tracking and the project quota inode using the installed e2fsprogs version:

   ```sh
   tune2fs -O project -Q prjquota /dev/disk/by-uuid/dd635258-6475-4588-b5c5-5de99eeed185
   ```

   This changes filesystem metadata. The command is not to be run until the owner approves the maintenance window and confirms the backup and hardware gates.

5. Run the filesystem check without automatic repair:

   ```sh
   e2fsck -f /dev/disk/by-uuid/dd635258-6475-4588-b5c5-5de99eeed185
   ```

   If it requests any repair or exits other than cleanly, stop. Keep the filesystem unmounted and hand the exact output to the owner/recovery operator. Do not add `-y` or improvise repairs.

6. In the UUID-based `/etc/fstab` record for `/srv/data`, add `prjquota` to the existing mount options without changing the UUID, mountpoint, filesystem type, dump field, or fsck field. The current observed options are `defaults,nofail,x-systemd.device-timeout=10s`; preserve them and append `prjquota` once. Validate the full line before writing it.
7. Mount `/srv/data` using the approved fstab entry. Verify the mounted UUID, ext4 type, and `prjquota`/`pquota` in effective mount options. Verify the `project` and `quota` filesystem features with `tune2fs -l` and verify project quota operation through the approved kernel quota interface.
8. Run the RomanDrive storage provisioner only after mount identity and active quota are confirmed. It creates only `/srv/data/romandrive`, `data`, and `work`, assigns project ID 42042 plus project inheritance, and uses root ownership with the dedicated GID 42045 and mode 2770. It refuses symlinks, other entries, non-empty directories missing quota identity, a different filesystem, or a mismatched UUID. It never recursively changes, deletes, or moves user files.
9. Keep the broker policy fail-closed until every shared-HDD growth reservation and all RomanDrive write paths are covered. Set the initial 300,000,000,000-byte limit only after capacity calculations are backed by live measurements; retain the 100,000,000,000-byte protected headroom and an approved operational margin.
10. Validate persistence by checking features, mount options, project IDs, and kernel quota status after an approved service/host restart test in staging. Never fill the live shared filesystem to exercise quota exhaustion.
11. Resume only the previously quiesced writers after identity, quota, and application-health checks pass. Confirm unrelated application health and record after-state evidence.

## Rollback and recovery

- If unmounting fails or a precheck is not clean, do not change filesystem metadata.
- If `tune2fs` fails or the post-change `e2fsck` requests repair, leave `/srv/data` unmounted until the owner/recovery operator decides the next step. Restore from the independently verified backup if filesystem integrity cannot be established.
- If the filesystem mounts but project accounting is missing or inconsistent, keep RomanDrive disabled and writes closed. Do not start the broker or remove project features as an improvised rollback.
- Once project quota metadata is enabled, do not automatically clear it. Removing the feature is another filesystem metadata operation and requires a separate reviewed recovery plan.
- If existing applications fail after the maintenance window, follow their existing service-specific recovery runbooks. Do not delete or relocate their data to make RomanDrive fit.

## RomanDrive-only activation after the filesystem gate

The repository activation task is separately opt-in and verifies the exact UUID, ext4 type, and active project-quota mount option. It checks GID 42045 is unused or already named `romandrive-storage`, installs a checksum-verified fixed-path provisioner, and verifies project ID 42042 and inheritance on the root, `data`, and `work` directories. It does not activate if ext4 quota support is absent. Application containers receive only supplementary GID 42045 for those paths; the host Nginx process and other applications receive no access.

The initialization task is not permission to activate ext4 features. Keep both `install_romandrive_quota_broker` and `activate_romandrive_quota_broker` false until the maintenance gate, owner decision, and remaining capacity/security gates are satisfied.

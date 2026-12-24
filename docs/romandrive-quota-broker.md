# RomanDrive host quota broker provisioning

The stateful-web controller expects a fixed local AF_UNIX broker at `/run/roman-platform/romandrive-quota/broker.sock`. The Nextcloud app runs as UID 33 and joins GID 42042 for the quota socket, GID 42043 for its secret files, and the RomanDrive-only storage GID 42045 for its project directories. The cron container receives GID 42045. The Nginx sidecar receives GID 42045 only for its quota-backed request-body directory. Host Nginx and other applications do not receive the storage GID. The broker accepts status, bounded numeric quota updates, and fixed-scope `reserve_write`, `reserve_all_write`, `renew_write`, and `release_write` requests from the app identity. Host-root callers can request status only. It exposes no shell, Docker, arbitrary path, mount, or project-selection operation.

The pinned broker source is under `deploy/romandrive-quota/`. Its package files are checked by `SHA256SUMS`; `SOURCE_REVISION` records the RomanDrive source commit mirrored by this infrastructure snapshot. Broker tests run from the mirrored package during CI.

## Provisioning gates

The Ansible defaults leave both `install_romandrive_quota_broker` and `activate_romandrive_quota_broker` false. Installation and activation must be selected explicitly. Activation requires the broker package and fixed systemd units, then verifies:

- `/srv/data` is mounted from UUID `dd635258-6475-4588-b5c5-5de99eeed185` as ext4 with `prjquota` or `pquota` active.
- GID 42045 is unused or already assigned to `romandrive-storage`.
- The helper install path is an existing root-owned real directory.
- The checksum-verified, no-argument provisioner can initialize only `/srv/data/romandrive`, `data`, and `work`.
- Each directory is on the registered HDD, is owned by `root:42045` with mode 2770, and carries project ID 42042 with inheritance enabled.
- The broker policy is a root-owned regular file with mode `0600`.

No task in this integration enables project quotas, edits `/etc/fstab`, unmounts the HDD, or changes filesystem features. The provisioner never accepts a path, project ID, command, or group from its caller. It refuses unexpected entries and non-empty directories that lack project identity. It does not recursively change or delete data. The production HDD failed the activation preflight during the M0 audit. Use the [ext4 project quota maintenance plan](ROMANDRIVE_EXT4_PROJECT_QUOTA_MAINTENANCE_PLAN.md) before enabling ext4 project accounting.

The example policy is copied only when no policy file exists. It records the 100,000,000,000-byte protected floor while leaving external reservations and reservation coverage unverified. In this state, all capacity-increasing writes remain blocked. Existing data remains readable. Do not change the policy to verified until the shared-filesystem writers, Nextcloud temporary paths, upload reservations, copies, previews, trash, versions, and caches have passed the M5 audit and stress tests.

The pinned Nextcloud 35 app wraps storage APIs for local data under its fixed data-directory ID, blocks local-file fast paths, reserves known write sizes exactly, and starts unknown streams with an 8 MiB reservation that grows atomically as needed. Successfully written bytes are idempotently consumed from each reservation. The root-owned broker serializes admission under a cross-process `flock` and admits as many leases as fit the remaining logical quota, physical capacity, and protected HDD headroom. The ext4 project hard quota remains the final boundary. The legacy `reserve_all_write` operation remains for rollback compatibility with older app images and reserves the full remaining safe capacity, preserving their former behavior. PHP and Nginx upload buffers are created before Nextcloud reaches this wrapper, so they remain protected by the ext4 project limit and must be separately demonstrated in staging before the policy can be marked verified.

## Disposable ext4 integration test

Infrastructure CI run [50638135989](https://github.com/RomanYsrael-cmd/roman-infrastructure/actions/runs/50638135989) at source `f94c6b6eee4c786fb02e2f3853d480f659688002` passed `deploy/tests/run_romandrive_ext4_project_quota_integration.sh` on an isolated GitHub Actions runner. The test creates a small loopback ext4 image under `RUNNER_TEMP`, initializes the `prjquota` type and project/quota features on that disposable image, verifies project inheritance, exercises the broker's real `quotactl` adapter, and performs writes as a non-root CI identity to match the Nextcloud runtime rather than a privileged fixture setup process. The test confirmed that an over-limit write receives `EDQUOT`, lowered the limit below existing use without deleting the fixture file, and remounted to verify quota/data persistence. The script refuses to run outside GitHub Actions and removes only its temporary mount, loop-device alias, and test image. This proves the kernel adapter against a disposable filesystem; it does not activate or validate quotas on `/srv/data`, verify shared-writer reservations, or test Nextcloud upload race coverage.

## Runtime and recovery

Systemd socket activation creates the exact socket with mode `0660` and group `romandrive-broker`. The broker is root-owned, read-only against `/srv/data`, limited to AF_UNIX, and bounded by systemd. It requires `CAP_SYS_ADMIN` for ext4 project-quota ioctls; that capability remains broad and requires explicit security review. The five-second quota-guard service also applies the fixed RomanDrive upload qdisc after reconciling an oversized kernel limit downward. That service uses `CAP_NET_ADMIN` for the fixed network operation, has no Docker socket access, and remains bounded by its existing 24 MiB, 2% CPU, and four-task cgroup. It cannot reserve capacity from unrelated filesystem writers or guarantee a global free-space floor by itself.

Before enabling service units, verify the filesystem/project checks above and the app-scoped release/controller identity. After activation, require a successful root status operation and verify the broker reports the exact UUID, project ID, inherited project directory, active quota, matching kernel ceiling, and fail-closed capacity state before allowing a RomanDrive container to start. Never use a broker outage as a reason to remove the socket mount or weaken app checks.

Rollback must first stop RomanDrive writes through its managed route/controller maintenance procedure, then disable and stop the guard timer and socket. Preserve all user data, the quota policy, and the last-known quota evidence. Do not clear the project ID or deactivate filesystem quota features during application rollback.

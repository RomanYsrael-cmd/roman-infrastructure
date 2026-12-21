# RomanDrive host quota broker provisioning

The stateful-web controller expects a fixed local AF_UNIX broker at `/run/roman-platform/romandrive-quota/broker.sock`. The Nextcloud app runs as UID 33 and joins only GID 42042 to access that socket. The broker accepts status and bounded numeric quota requests from that identity; host-root callers can request status only. It exposes no shell, Docker, arbitrary path, mount, or project-selection operation.

The pinned broker source is under `deploy/romandrive-quota/`. Its package files are checked by `SHA256SUMS`; `SOURCE_REVISION` records the RomanDrive source commit mirrored by this infrastructure snapshot. Broker tests run from the mirrored package during CI.

## Provisioning gates

The Ansible defaults leave both `install_romandrive_quota_broker` and `activate_romandrive_quota_broker` false. Installation and activation must be selected explicitly. Activation also requires installation and read-only checks confirming:

- `/srv/data` is mounted from UUID `dd635258-6475-4588-b5c5-5de99eeed185` as ext4 with `prjquota` or `pquota` active.
- `/srv/data/romandrive` is a root-owned directory with project ID 42042 and the ext4 project-inheritance flag.
- The broker policy is a root-owned regular file with mode `0600`.

No task in this integration enables project quotas, edits `/etc/fstab`, unmounts the HDD, changes its filesystem features, or alters the project directory ID. The production HDD failed these activation checks during the M0 audit. Its activation needs a separate, reviewed maintenance plan and owner authorization.

The example policy is copied only when no policy file exists. It records the 100,000,000,000-byte protected floor while leaving external reservations and reservation coverage unverified. In this state, all capacity-increasing writes remain blocked. Existing data remains readable. Do not change the policy to verified until the shared-filesystem writers, Nextcloud temporary paths, upload reservations, copies, previews, trash, versions, and caches have passed the M5 audit and stress tests.

## Disposable ext4 integration test

Infrastructure CI run [50638135989](https://github.com/RomanYsrael-cmd/roman-infrastructure/actions/runs/50638135989) at source `f94c6b6eee4c786fb02e2f3853d480f659688002` passed `deploy/tests/run_romandrive_ext4_project_quota_integration.sh` on an isolated GitHub Actions runner. The test creates a small loopback ext4 image under `RUNNER_TEMP`, initializes the `prjquota` type and project/quota features on that disposable image, verifies project inheritance, exercises the broker's real `quotactl` adapter, and performs writes as a non-root CI identity to match the Nextcloud runtime rather than a privileged fixture setup process. The test confirmed that an over-limit write receives `EDQUOT`, lowered the limit below existing use without deleting the fixture file, and remounted to verify quota/data persistence. The script refuses to run outside GitHub Actions and removes only its temporary mount, loop-device alias, and test image. This proves the kernel adapter against a disposable filesystem; it does not activate or validate quotas on `/srv/data`, verify shared-writer reservations, or test Nextcloud upload race coverage.

## Runtime and recovery

Systemd socket activation creates the exact socket with mode `0660` and group `romandrive-broker`. The broker is root-owned, read-only against `/srv/data`, limited to AF_UNIX, and bounded by systemd. It requires `CAP_SYS_ADMIN` for ext4 project-quota ioctls; that capability remains broad and requires explicit security review. The five-second quota-guard service also applies the fixed RomanDrive upload qdisc after reconciling an oversized kernel limit downward. That service uses `CAP_NET_ADMIN` for the fixed network operation, has no Docker socket access, and remains bounded by its existing 24 MiB, 2% CPU, and four-task cgroup. It cannot reserve capacity from unrelated filesystem writers or guarantee a global free-space floor by itself.

Before enabling service units, verify the filesystem/project checks above and the app-scoped release/controller identity. After activation, require a successful root status operation and verify the broker reports the exact UUID, project ID, inherited project directory, active quota, matching kernel ceiling, and fail-closed capacity state before allowing a RomanDrive container to start. Never use a broker outage as a reason to remove the socket mount or weaken app checks.

Rollback must first stop RomanDrive writes through its managed route/controller maintenance procedure, then disable and stop the guard timer and socket. Preserve all user data, the quota policy, and the last-known quota evidence. Do not clear the project ID or deactivate filesystem quota features during application rollback.

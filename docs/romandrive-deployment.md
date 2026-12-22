# RomanDrive deployment integration

RomanDrive is registered on the draft infrastructure branch behind the existing
release authorization path. The candidate `stateful-web` profile adds one
application-specific private route, private application and database networks,
UUID-bound project storage, non-root app containers, resource limits, health
checks, and compatible single-instance rollback. It does not grant the app host
network access, Docker socket, arbitrary host paths, or other applications'
secrets. No production registry or service was changed.

## Independent backup adapter

`deploy/romandrive-backup/adapter.py` is a root-owned fixed-scope adapter. Its
only command arguments are the operation name and a validated 40-character
release SHA for deployment snapshots. The production executable uses fixed
paths, the fixed PostgreSQL container and backup role, the registered data and
configuration paths, and a pinned Restic binary. Its external repository
configuration and credentials are deliberately absent.

The release controller calls `preflight` before a stateful-web deployment. A
missing destination fails closed. It calls `snapshot` only after the existing
RomanDrive release is quiesced. The adapter verifies that old app/web container
names are absent, writes a custom-format database dump to private SSD staging,
creates a Restic snapshot containing data, config, database dump and a release
manifest, then confirms the snapshot metadata is present and hashes it for the
controller audit record.

An optional daily systemd timer is installed disabled by default. Its service
acquires the shared RomanDrive deployment lock, verifies the active release,
pauses only the RomanDrive background-job timer, enables Nextcloud maintenance,
stops only RomanDrive app/web containers, captures a matched data/config/database
set, applies a 30-day Restic retention policy scoped to the `romandrive` tag,
and restores the prior maintenance and job-timer state. The app and web
containers are restarted during recovery even if backup capture fails. No other
application is stopped.

Every Restic operation is capped at configured upload and download rates no
greater than 3,900 KiB/s each. The initial full-backup duration and RomanDrive maintenance-window
length have not been measured. Timer activation remains gated until a staging
transfer establishes the required window and the owner accepts it. Timeout and
termination handling attempt to restore RomanDrive containers, maintenance
state, and the background-job timer. The service is limited to 20% CPU, 256 MiB
memory and eight tasks. It uses low CPU/I/O weights and single-file Restic read
concurrency. These are initial isolation ceilings, not measured throughput.

The supported remote schemes are encrypted Restic object-store backends and
HTTPS Restic servers. Local paths, `file:`, plaintext HTTP, embedded URL
credentials, and loopback or private-IP endpoints are rejected. A root-owned
`off_host` setting is an owner attestation and must only be set after selecting
an independent destination. The adapter's preflight proves remote repository
access and encryption readiness. It does not prove provider immutability or
monthly restore capability.

To install the adapter without scheduling backups, use the explicit Ansible
variable `install_romandrive_backup_adapter=true`. Timer activation additionally
requires `activate_romandrive_backup_timer=true` and a successful `preflight`.
No command in this repository creates billable infrastructure or selects a
provider. The current owner decision is still outstanding, so the production
backup gate remains closed.

CI validates the package checksum, configuration rejection cases, local-change
scope, Ansible syntax, and an encrypted Restic backup/restore round trip using a
checksum-verified Restic 0.20.0 Linux binary and synthetic files. That isolated
test does not count as an off-host production backup or monthly recovery drill.

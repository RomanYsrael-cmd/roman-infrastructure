# RomanDrive encrypted backup adapter

The root-owned adapter uses a fixed RomanDrive data directory, Nextcloud
configuration directory, PostgreSQL database container, and application lock.
It has no path, container, shell-command, or repository override on its command
line. It rejects local or plaintext repository endpoints. Restic encrypts all
stored content using a separate root-owned password file.

Production configuration is intentionally not installed by this package.
Before enabling the daily timer, an owner must select an independent destination,
provision a new RomanDrive-only repository, create root-owned mode-0600
`backup.json`, `backup-credentials.json`, and `restic-password` files, then pass
the adapter preflight. No destination is currently approved.

The deployment controller calls `snapshot --commit-sha` only after putting the
route into maintenance, pausing the Nextcloud job timer, and stopping the old
application and web containers. The daily timer uses the shared RomanDrive
deployment lock, drains the scheduled Nextcloud worker, enables maintenance,
stops the two RomanDrive containers, captures data, configuration, and a custom
format database dump, then restores the containers, maintenance state, and job
timer. Other services are never stopped.

The encrypted repository has a 30-day daily retention policy. Retention targets
only snapshots tagged `romandrive`. Backups include the data tree, which retains
Nextcloud trash and versions as stored by Nextcloud, plus the matching database
and configuration. Recovery procedures must restore database and file data as a
matched set. Monthly restore validation remains an operational task after a
destination is selected.

Restic upload and download traffic is capped by the root-owned configuration,
with a maximum of 3,900 KiB/s in each direction. The initial full-backup duration and the impact on RomanDrive
availability remain unmeasured. Timer activation stays blocked until staging
measures the transfer window and the owner accepts it. A systemd timeout or
service signal triggers recovery of container, maintenance, and cron state.
The service is also limited to 20% CPU, 256 MiB memory and eight tasks, and it
uses low CPU and I/O scheduling weights with single-file Restic read concurrency.

Commands are limited to `preflight`, `snapshot --commit-sha <full-lowercase-sha>`,
`scheduled-snapshot`, `check`, and `retention`. Output is sanitized JSON. Errors
never forward Restic, Docker, or provider stderr because it could contain private
details.

CI exercises a disposable local Restic repository using the pinned upstream
Restic 0.20.0 release. The production repository validator rejects `file:` URLs.

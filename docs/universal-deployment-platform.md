# Universal deployment platform

The universal controller and its root-owned registry are installed on `roman-server`. RomanLMS completed a production release with the generic migrator and a subsequent read-only verification on 2026-11-21. The release observed Flyway V133 with no pending migrations. The backup taken for controller acceptance was verified and restored in isolation. See the [production acceptance record](status.md) for exact revisions, checks, and run links.

The main branch remains unprotected. Existing direct pushes to `main`, RomanLMS SHORT CI authorization, and RomanLMS pull-request LONG CI authorization remain supported.

## Architecture

`platform/applications.json` is the root-owned registry used by CI, the release workflow, and the server controller. Each registered application has a unique ID and GitHub repository, production branch, workflow identity, approved reusable-workflow revision, CI policy, confirmation phrases, resource budget, network and port policy, health checks, route include, secret references, persistence policy, and rollout strategy. The registry validator rejects malformed registrations, duplicate host ports, overlapping route domains or paths, overlapping Docker subnets, shared application networks, unsafe mounts, resource overcommit, and unsupported adapters.

The controller accepts a bounded JSON request through the forced-command SSH interface. It does not accept caller-provided shell commands, Compose files, arbitrary Docker flags, or host paths. Root-owned registry policy selects the deployment adapter. Deployment histories, release state, metrics, and storage are scoped by application ID.

The reusable container workflow checks the exact caller repository, branch, source commit, CI run, actor, current workflow run, and full reusable-workflow SHA. It checks out the helper code at that authorized workflow SHA and the application registry from a separately pinned registry snapshot. This separates the workflow version from the registry version and avoids a self-referential commit pin. GitHub Actions builds immutable GHCR images from the registered build specification. The server verifies image digests, labels, package/source identity, build specification hash, and a signed GitHub OIDC token whose audience binds the requested images and source commit. Package-write permission is limited to the build job; the server handoff receives package-read and short-lived GitHub API credentials only.

Build-only projects use `build-application.yml`. That workflow has no SSH key, production token, package-write permission, or server job. It runs one of the root-registered Gradle Android, Gradle JVM, Maven wrapper, npm lockfile, or Python package presets, runs that preset's tests, and uploads a source-bound archive with a SHA-256 manifest.

## Supported profiles

| Profile | Current controller behavior | Rollout and persistence |
| --- | --- | --- |
| `static-web` | Single HTTP container behind an app-specific Nginx include | Blue/green, readiness-checked route switch |
| `backend-api` | Single HTTP API with bounded health checks and resource limits | Blue/green, rolling, or recreate according to registered policy |
| `full-stack` | Named components, isolated network, per-component readiness, coordinated route file | Blue/green or maintenance; components switch together |
| `multi-container` | Named service set with explicit ports, health paths, and resource budget | Blue/green, rolling, recreate, or maintenance |
| `worker` | Private, non-root container with Docker health; duplicate processing must be declared safe for rolling | Rolling or recreate |
| `scheduled-job` | Non-root image invoked by a root-managed systemd timer using a validated UTC calendar | Scheduled image replacement; each run is bounded and isolated |
| `stateful-service` | Non-root container, app-owned persistent directory, isolated network and verified volume archive | Recreate or maintenance, with application-specific backup/restore policy |
| `stateful-web` | RomanDrive-only persistent HDD project mount, managed loopback HTTP route, fixed quota broker, isolated database and resource bounds | Single-instance maintenance; schema rollback stays blocked until an exact compatible recovery adapter is verified |
| `game-server` | Stateful service with explicit TCP/UDP bindings, persistent data, health check, and resource caps | Recreate or maintenance; never assumes HTTP routing |
| `build-only` | Build and test artifact; no server deployment operation is authorized | Immutable Actions artifact plus checksums; signing remains a project-specific release step |

The installed database adapter currently supports PostgreSQL with Flyway and either verified `pgBackRest` or verified dump backups. Other engines and migration tools are not enabled yet; adding one requires an adapter implementation and integration tests, not a per-version controller exception.

Examples for all profiles are in [application-profiles.json](../examples/application-profiles.json). The checked-in applications registry contains the current smoke and RomanLMS registrations; candidate repositories are not automatically deployed when added to GitHub.

The RomanDrive host quota broker is an opt-in infrastructure dependency. Its package, fixed systemd units, fail-closed default policy, filesystem-identity preflight, and installation tests are documented in the [quota broker provisioning guide](romandrive-quota-broker.md). Ansible does not install or activate it unless both RomanDrive-specific flags are selected; activation cannot change filesystem features and fails unless project quotas are already active on the exact registered HDD.

The RomanDrive resource revision at infrastructure commit `311f1c8` stays within its registered aggregate cap of 512 MiB, 0.50 CPU core, and 112 PIDs. Its memory allocation is 256 MiB FPM, 48 MiB Nginx, 64 MiB PostgreSQL, 64 MiB cron, 32 MiB quota broker, 24 MiB guard, and 24 MiB metrics collector. The change responds to exact-source app run `50746111207`, where request streaming kept Nginx below 48 MiB but a 10 GB upload OOM-killed an FPM worker under its 200 MiB cap. Exact-source infrastructure CI [50749765597](https://github.com/RomanYsrael-cmd/roman-infrastructure/actions/runs/50749765597) passed. This validates controller and registry tests, not actual RomanDrive runtime capacity; production load and non-degradation measurements remain required.

The current RomanDrive candidate also pins Docker block-I/O ceilings to the registered HDD UUID: 20 MB/s reads and 10 MB/s writes for the web container, and 10/5 MB/s for its singleton cron container. These are independent per-container cgroup limits, not a host-wide or multi-container aggregate reservation; when both run, their configured ceilings can add. The managed Nginx candidate allows request bodies up to 12 GiB, disables request buffering for streamed uploads, applies a shared 30 requests/second rate with a burst of 60, permits at most four active requests and one active PUT/POST request, and caps each response at 4 MiB/s after the first MiB. The one PUT/POST limit serializes upload-style methods across all RomanDrive clients, and `limit_rate` is per response, not a global bandwidth ceiling. These values are conservative staging candidates, not measured production settings. They must pass generated-site `nginx -t`, large/resumed transfer, concurrency, client interoperability, and existing-service impact checks before production use.

## Migration lifecycle

For a database-backed release, the controller validates the exact immutable migrator image, obtains Flyway `info` and `validate` output, and constructs a plan from the observed schema version, applied history, pending migration filenames, and checksums. It rejects failed or unknown history, modified applied migrations, duplicate or out-of-order versions, unrelated pending changes, and a plan whose database/schema identity does not match the registered application. The target is the last version in that release's validated pending list; no V133 target is encoded in controller logic.

The migration-history fingerprint covers the source/target versions, applied history, pending names/checksums, and Flyway identity. A second release-binding fingerprint includes the app, source and platform commits, migrator digest, database identity/schema, migration login and role, and exact workflow run/attempt. A no-migration plan skips backup, writer quiescence, and migration execution. When migrations are pending, the registered backup adapter must produce and verify a fresh recoverable backup before the controller quiesces configured writers, re-reads the plan, and compares both fingerprints. The controller then invokes the migrator image using dedicated migration credentials and the registered execution role. Postflight must show the exact target and planned checksums before a candidate application may become active.

Migration execution is forward-only. The controller never runs `repair`, changes Flyway history, or blindly rolls back SQL. A known unchanged source plan can restore the old app; a verified new target can continue only when the candidate passes health. An unknown migration outcome leaves the affected writer stopped and traffic on the last verified route until an operator follows the backup recovery procedure. App rollback is allowed only when the retained app's recorded schema matches the live observed schema.

`max_pending` is an application policy between 1 and 100 (RomanLMS currently sets 32). It bounds an operational batch; it does not require one migration per release. Clean application releases and databases with no pending migrations do not incur a full database backup.

See [the migration lifecycle and recovery guide](database-migration-lifecycle.md) for the preflight, backup, audit, failure and restoration details.

## CI and release authorization

`deploy-application.yml` is the common container deployment entry point. Each caller pins the reusable workflow commit in `uses:` and passes that same SHA as `platform_ref`; the root-owned `allowed_platform_shas` list must include it. At authorization start, the workflow resolves root `main` once and records that exact registry commit. Authorization and image building both use that recorded registry snapshot. A registration selects automatic release behavior explicitly; otherwise the owner dispatches a workflow with a root-registered confirmation phrase. Pull requests do not receive deployment secrets or a server release path.

Release submission runner selection is also root-registered. An application may define `release_runner_policy` with `preferred` set to `github-hosted` or `self-hosted` and zero or one explicit fallback in `fallbacks`. Registrations without the field retain the self-hosted default. Manual callers may select `registered` or one of the registered fallback runners; automatic releases must use the registered preference. Runner-capacity failures do not trigger a second submission automatically. Before retrying with a fallback, an operator must verify that the first controller request was not accepted. The per-application GitHub concurrency group and controller release lock remain in force.

The GitHub-hosted submit job uses the pinned Tailscale GitHub Action and a GitHub OIDC federated identity to create an ephemeral node tagged `tag:roman-platform-release`. Its tailnet policy must match the TESDA caller repository, production branch, caller workflow, and the exact pinned reusable workflow, grant only the `auth_keys` scope for this tag, and allow this tag to reach only the production host's TCP 22. A dedicated SSH key for the hosted path is separate from the laptop fallback key; both use the restricted `roman-deploy` forced command and the same pinned production host key. The job stores the SSH key and signed release request in a private temporary directory, removes them on exit, and uses strict host-key checking. The Tailscale action logs out and expires the ephemeral node after the job. See [the TESDA hosted-runner setup](tesda-hosted-runner.md) for the exact tailnet and repository settings.

RomanLMS keeps the existing release gate: direct owner pushes to `main` use exact-commit SHORT CI, while a merged pull request requires the successful LONG CI evidence for the merged tree. Automatic production release also requires the root and GitHub freeze switches, exact successful SHORT run, owner identity, and a positive production-change classification. Manual verify, deploy, rollback, and runtime refresh remain explicit owner-dispatched operations. No branch protection is added.

New application builds execute on GitHub-hosted runners. The final restricted SSH handoff runs on the application's root-registered preferred runner, with only an explicitly selected and root-registered fallback. The server remains the authority for application allowlisting, the current main commit, workflow SHA, image provenance, capacity, health, migration state, audit logging, and route switching.

## Onboarding

Use the steps in [Application onboarding](application-onboarding.md). A new project is a registry entry plus its own CI caller, secret files, ports, storage, routes, resource limits, and rollout decision. Normal app releases and new sequential SQL migrations do not require controller-source edits. A new runtime type, database engine, migration executor, or backup adapter does.

The registry is intentionally an allowlist. Candidate repositories such as `schedulease-server`, `roman-search`, `battle-of-bluffs`, `mailforge`, and `minecraft-server` require individual stack, data, network, and production-use assessment before registration. Their existence is not approval to replace an existing deployment.

## Monitoring and operations

The controller writes app-ID-labelled deployment metrics to the existing Node Exporter textfile collector, and writes bounded deployment events to each app's root-owned audit file. The existing Prometheus, Grafana, and Telegram alert path remains in use. Per-app health and release state are visible in the dashboard and in the `roman_platform_*` metrics. The monitoring guide is in [the deployment runbook](universal-deployment-runbook.md).

The production controller and registry are installed and have been exercised through both the isolated static smoke registration and RomanLMS production. The RomanLMS release activated source commit `fad2cdf3e7b5313f8729da2c07fdb62e9b5da495` with immutable backend, frontend, and generic migrator images. Its migration preflight observed schema 133 with no pending migrations; it did not take a database backup or run SQL. The subsequent read-only `verify-stack` run passed, Flyway history remained at version 133/checksum 850684505 with zero failed rows, the backend readiness endpoint reported `UP`, and Nginx validation passed. The preceding release remains retained for application rollback. The full production evidence, including backup restore validation and workflow links, is in [platform status](status.md).

The production `verify-stack` operation validates the active release and current database state but does not build candidate images or run migrations. Keep controller and caller revisions compatible; the server's pinned-workflow allowlist and release authorization checks reject unapproved combinations before deployment.

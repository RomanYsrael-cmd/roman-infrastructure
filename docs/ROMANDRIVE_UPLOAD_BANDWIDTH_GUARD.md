# RomanDrive upload bandwidth guard

## Status

**Implemented and tested in this infrastructure branch; installation remains opt-in and no host state has changed.** No RomanDrive network, application, route, quota, firewall rule, helper, or service has been installed or changed on `roman-server`.

## Data path and limit

The managed host Nginx route and RomanDrive Nginx sidecar disable request buffering, so upload bodies stream to FPM. The controller creates RomanDrive's internal bridge with the fixed name `br-romandrive` and pins the FPM container to MAC `02:42:ac:1e:4c:03`. The guard resolves that MAC through the Linux bridge forwarding table, verifies the matching host-side veth belongs to the fixed bridge, and applies a root TBF qdisc there. That egress path carries the streamed request body toward FPM. The qdisc does not shape unrelated Docker networks or FPM-to-host download responses; the host Nginx response limit remains responsible for downloads.

The fixed upload limit is **32 Mbit/s (4,000,000 bytes/s)**, with a 64 KiB burst and a 512 KiB maximum queued-byte budget. This is a per-instance RomanDrive FPM limit, not a server-wide limit.

## Host guard and privilege boundary

The helper accepts only `--check` or its fixed apply mode. It does not access the Docker socket, call the Docker API, accept arbitrary paths, IDs, interface names, or qdisc values, or invoke a shell. It verifies the fixed bridge, fixed MAC mapping, kernel bridge membership, veth name, and current root qdisc. It replaces only the default `noqueue` qdisc; an unknown qdisc fails closed. Existing exact TBF state is idempotent.

The helper runs as `ExecStartPost` of the existing RomanDrive quota-guard service. This reuses that service's existing 24 MiB, 2% CPU, and 4-task cgroup ceiling; the serial post-check does not add another capped component to the 512 MiB / 0.50 CPU / 128 PID RomanDrive envelope. The combined service has `CAP_SYS_ADMIN` for the quota ioctl and `CAP_NET_ADMIN` for `tc`, allows only the required Unix and netlink address families, and masks `/run/docker.sock`. Review both helper sources and the unit before host activation because the combined root service has both narrowly used capabilities. The timer checks every five seconds; a container restart can therefore leave a short interval before the replacement veth receives the qdisc. Deployment also applies and verifies the qdisc immediately after FPM health and before starting the web sidecar or enabling the route.

The metrics collector invokes only the fixed root-owned `--check` operation. Grafana receives a privacy-safe active/inactive metric and alerts if RomanDrive is healthy while the guard is absent. No filenames, media metadata, tokens, or device identities enter these metrics.

## Verification evidence

- **VERIFIED:** The host's unversioned local Docker API container-list endpoint was previously observed to return HTTP 200, but the final helper does not use it. This historical observation is not required by the final design.
- **VERIFIED:** Host `bridge -j link show` reports bridge membership as `ifname`/`master`; `bridge -j fdb show` reports endpoint interfaces as `ifname`. Both read-only commands were observed to work for the SSH account.
- **VERIFIED:** Host `tc`/iproute2 supports the fixed TBF command. It was exercised in a disposable isolated network namespace; actual JSON reported `rate: 4000000`, `burst: "64Kb/1"`, and `lat: 114688`. The isolated namespace ended with the test process; no host qdisc was changed.
- **VERIFIED:** Unit tests cover fixed bridge/MAC mapping, bridge membership, qdisc parsing, idempotence, refusal to replace unknown qdiscs, root-owned opt-in installation, Docker-socket exclusion, controller order, and resource-cap reuse.
- **NOT VERIFIED:** There is no RomanDrive container or `br-romandrive` on production. Staging must verify Docker's created bridge name, fixed MAC appearance in the FDB, actual veth mapping, streamed upload throughput, restart reapplication, and performance impact.

## Activation

`install_romandrive_network_guard` defaults to `false`. RomanDrive quota-guard activation requires both the quota broker and the upload guard to be explicitly selected for installation. Activating the quota broker starts the shared five-second safety-guard timer. No production activation has occurred.

## Operational limitation

Docker recreates a container veth after some restart paths. The fixed MAC is resolved again by the five-second timer, while the controller applies it immediately during deployment. The short restart gap and end-to-end upload behavior require isolated staging acceptance. If helper verification fails, deployment and the monitoring signal fail closed; no unrelated service, interface, or route is changed.

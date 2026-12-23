# RomanDrive host quota broker

The root-owned host adapter in this directory is synchronized from `RomanYsrael-cmd/roman-drive@5647d5270777d3eed239e4b6327dfd7b73b8ef60`. `SHA256SUMS` pins every installed Python source file. The same broker unit tests are included here so infrastructure CI verifies the installed copy.

Update the source revision, package files, checksum manifest, and mirrored broker tests together. CI must pass for both repositories before this package is eligible for host installation.

The Ansible playbook leaves both installation and activation disabled by default. Activation is a separate choice and first checks the exact HDD UUID, ext4 project-quota mount option, root-owned project directory, fixed project ID, and project-inheritance flag. The policy starts with reservation coverage unverified, so it blocks all capacity-increasing writes until the separate storage and upload-path audit is complete. Do not enable the service before the approved filesystem maintenance has activated and verified ext4 project quotas.

The app can renew a live write lease while an active storage stream writes; the lease otherwise expires after two hours without activity. Only the app UID can reserve, renew, or release leases. Renewal requests accept only an opaque lease ID and do not change quota limits or filesystem state.

Reservation state is limited to 128 records. The broker removes expired records before enforcing the single-live-writer limit, and rejects state containing multiple live leases.

The service uses `CAP_SYS_ADMIN` only because the Linux project-quota ioctl requires it. Although systemd restricts capabilities and system calls, `CAP_SYS_ADMIN` remains a broad kernel capability; review the broker source, installed file permissions, units, and failure behavior before activation.

For RomanDrive's fully preallocated ext4 image, `statvfs` at the project root reflects the project's current hard quota. Capacity checks therefore use live free space on the backing HDD and separately cap project allocation at 500 GB inside the fixed 510 GB image. This prevents the quota guard from feeding the current hard limit back into its next capacity calculation.

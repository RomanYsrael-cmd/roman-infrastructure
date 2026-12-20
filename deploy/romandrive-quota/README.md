# RomanDrive host quota broker

The root-owned host adapter in this directory is synchronized from `RomanYsrael-cmd/roman-drive@e3fb98bad2790799cc07245aff1c986c4e37030b`. `SHA256SUMS` pins every installed Python source file. The same broker unit tests are included here so infrastructure CI verifies the installed copy.

Update the source revision, package files, checksum manifest, and mirrored broker tests together. CI must pass for both repositories before this package is eligible for host installation.

The Ansible playbook leaves both installation and activation disabled by default. Activation is a separate choice and first checks the exact HDD UUID, ext4 project-quota mount option, root-owned project directory, fixed project ID, and project-inheritance flag. The policy starts with reservation coverage unverified, so it blocks all capacity-increasing writes until the separate storage and upload-path audit is complete. Do not enable the service before the approved filesystem maintenance has activated and verified ext4 project quotas.

The service uses `CAP_SYS_ADMIN` only because the Linux project-quota ioctl requires it. Although systemd restricts capabilities and system calls, `CAP_SYS_ADMIN` remains a broad kernel capability; review the broker source, installed file permissions, units, and failure behavior before activation.

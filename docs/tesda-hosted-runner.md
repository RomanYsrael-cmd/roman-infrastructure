# TESDA GitHub-hosted release runner

TESDA Tools can submit a registered release from a GitHub-hosted Linux runner over an ephemeral Tailscale node. The existing restricted deployment controller remains the only production entry point. The existing laptop runner is retained as an explicit fallback.

## GitHub settings

The `n8n_tesda_tools` repository needs a separate `ROMAN_PLATFORM_HOSTED_SSH_PRIVATE_KEY` Actions secret. Keep `ROMAN_PLATFORM_SSH_PRIVATE_KEY` for the existing laptop fallback. The pinned `ROMAN_PLATFORM_SSH_KNOWN_HOSTS` value is shared because it contains only the production host's public SSH host key.

Set these repository Actions variables after the tailnet federated identity is created:

- `ROMAN_TAILSCALE_OIDC_CLIENT_ID`: the federated identity's public client ID.
- `ROMAN_TAILSCALE_OIDC_AUDIENCE`: the audience displayed by Tailscale for that identity.

Do not add a Tailscale auth key or OAuth client secret to GitHub. The reusable workflow requests a job-scoped GitHub OIDC token, and Tailscale issues a short-lived exchange credential.

## Tailscale federated identity and network policy

In the RomanLMS tailnet, add a federated OIDC identity for GitHub Actions with issuer `https://token.actions.githubusercontent.com`. Restrict the identity to all of these claims:

- `repository`: `RomanYsrael-cmd/n8n_tesda_tools`
- `ref`: `refs/heads/main`
- `event_name`: `workflow_dispatch`
- `workflow_ref`: `RomanYsrael-cmd/n8n_tesda_tools/.github/workflows/deploy-production.yml@refs/heads/main`
- `job_workflow_ref`: `RomanYsrael-cmd/roman-infrastructure/.github/workflows/deploy-application.yml@add23333109352466aa882afa641bd7626e3fb6c`

Use the Tailscale-generated audience, grant only the `auth_keys` write scope, and allow only `tag:roman-platform-release`. The GitHub workflow pins the Tailscale action to a full commit SHA and pins the Tailscale CLI version.

Add `tag:roman-platform-release` to the tailnet's tag ownership policy for administrators. Add a narrow network rule allowing that tag to connect to `100.67.102.11:22` only. Review the complete existing ACL/grants policy before adding the rule: broader existing allow rules are additive and would still apply to this source tag. Preserve existing service access while ensuring this tag has no path to any other destination. Do not expose SSH publicly or broaden other RomanLMS routes.

The action registers an ephemeral, pre-approved runner node for the job and logs it out at job completion. The host SSH key remains restricted to the forced `roman-deploy` controller command and is installed as a separate authorized key. Do not loosen the existing laptop key's source restriction.

## Release operation and fallback

TESDA's root registry prefers `github-hosted` and lists `self-hosted` as its explicit fallback. The manual release workflow keeps the exact operation confirmation phrases and offers `registered`, `github-hosted`, and `self-hosted` runner selection. `registered` is the normal production path. A fallback is an explicit new operator selection after checking the first run's result; do not retry a submission that may already have reached the controller until its controller status is known. Workflow and controller concurrency protections remain active.

For any future change to the pinned reusable workflow, update the `job_workflow_ref` claim match to that exact SHA and follow the platform pin sequence: publish the reusable workflow commit, update and validate the caller pin, then add the approved SHA to the root registry.

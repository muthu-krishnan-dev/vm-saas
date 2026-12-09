# Security

## Secrets
- Never commit `secrets/`, private keys, vault pass, API keys, tokens.
- Use Ansible Vault for inventory secrets; keep vault pass outside git.
- SSH keys: 0600; known_hosts managed.

## SSH
- No automatic sshd/firewall changes.
- Use key/cert auth; BatchMode for automation.
- `IdentitiesOnly=yes`, host key checking enabled.

## Runtime
- No Docker TCP API exposure.
- No automatic docker group membership changes.
- No privileged workload defaults.

## Access
- Least-privilege InstaBox API keys (read for inventory; write only for approved lifecycle ops).
- Separate per-VM keys possible; store in `secrets/instabox/` (ignored).
- Audit job execution (job_id, commit, actor, runner, result).

## Change control
- `--check --diff` before mutations.
- Canary then `serial: 1`.
- No reboot/delete/restart without explicit approval and impact check.

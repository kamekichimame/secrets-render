# Contributing

## This repository is public

Nothing in this repository may identify or describe a specific deployment. This applies to code, docs, tests, examples, commit messages, branch names, issues and pull requests.

**Never commit:**
- host names, IP addresses, domain names, or SSH details of real hosts
- names, paths or URLs of real stacks, secrets repositories or other private repositories
- real manifests, config files, SOPS files, or age keys (public keys included: they identify a deployment)
- logs, error output or file listings copied from a real host
- secret values, even ones that look like placeholders

**Where that information lives instead:** in the provisioning that installs this tool (for example a private Ansible repository), which writes `/etc/secrets-render/config.yaml` on the host. This repository ships only the code, the systemd unit, tests and examples.

**Use placeholders only:** host `host-a`, stack `example-stack`, domain `example.com`, addresses from `192.0.2.0/24`, and uids that container images use by default (`0`, `70`, `1000`, `65532`). Tests generate their own age keys and throw them away.

**If something host-specific is pushed,** removing it in a later commit is not enough: the history is public. Rotate the exposed value first, then clean up.

Before opening a pull request, check the diff for anything that names a real host, domain, repository or person.

## Code rules

- Never print, log or put a secret value in an exception message. Name the secret instead. This includes YAML parser errors on decrypted data, which can quote the input.
- Fail closed: when in doubt, fail the stack and leave its existing files alone.
- Keep the dependencies to the Python standard library and PyYAML, and keep Python 3.9 compatible.
- `secrets-render` is a single file, so provisioning can install it with one copy.
- The config and manifest formats are an interface with other repositories. A change to either is a major version (see README: Versioning). Update the README and `examples/` with it.

## Tests

| Test | Command | Covers |
|---|---|---|
| unit | `python3 -m unittest discover -s tests` | validation, fail-closed rules, rendering, `--pull`, `--check`. Runs as any user; `tests/fake_sops.py` stands in for sops |
| integration | `docker run --rm --privileged -v "$PWD":/src:ro alpine:3.21 /src/tests/integration.sh` | as root with the real sops and age: ownership for other uids, exact content, reading through a bind mount, decryption failures, the tmpfs check. Remove the `alpine` image afterwards if you pulled it only for this |

CI runs both on every push and pull request.

`SECRETS_RENDER_SOPS` overrides the sops command. The unit tests use it to point at the fake.

The systemd unit is not covered by CI. After changing `systemd/secrets-render.service`, check it on a systemd host or container: start, restart, stop (files must stay), a failing render (unit fails, files kept), and a reboot (renders at boot without network). The unit's only capability is `CAP_CHOWN`; it reads only root-owned files.

## Releases

The version lives only in Git tags and GitHub Releases. Do not add a version number to the code.

1. Choose the next version with semantic versioning. A change to the config or manifest format, or to how files are written, is a major version.
2. Create the tag and the release in one step, with notes generated from the merged pull requests:
   ```sh
   gh release create vX.Y.Z --target main --generate-notes
   ```
3. Consumers move their pinned version to `vX.Y.Z`.

Consumers pin versions, not commits, so a published version must never change. Two repository settings enforce that and must stay on:

- **Immutable releases** (Settings → General → Releases): a published release, its tag and its assets cannot be changed.
- **Tag ruleset** for `v*` (Settings → Rules → Rulesets): block updates and deletions of matching tags.

A mistake in a release is fixed with a new version, never by moving a tag.

# secrets-render

Decrypts SOPS-encrypted secrets on a host and writes them as one file per secret under `/run/secrets/<stack>/` (tmpfs), so that Docker Compose stacks can mount them with `secrets: { file: ... }`.

It is a generic tool. Which secrets a stack needs, and with which owner and mode, is declared in a manifest that sits next to the stack's encrypted values in the secrets repository. Adding or removing a secret changes the manifest and the encrypted values, not this tool, and not the host's config.

Contributing: see [CONTRIBUTING.md](CONTRIBUTING.md).

## How it fits together

| Piece | Owns |
|---|---|
| secrets-render | the code and the systemd unit |
| provisioning (e.g. an Ansible role) | installing sops and a pinned release of secrets-render, the age key, the read-only deploy key for the secrets repository, and `/etc/secrets-render/config.yaml` |
| secrets repository (private) | per host and stack: the manifest `hosts/<host>/<stack>.manifest.yaml` (which files, owner, group, mode) and the encrypted values `hosts/<host>/<stack>.sops.yaml` |
| each stack repository | the compose files that mount `/run/secrets/<stack>/<name>` |

```mermaid
flowchart LR
  S[("secrets repository<br/>hosts/host/stack.manifest.yaml<br/>hosts/host/stack.sops.yaml")] -->|"git pull --ff-only<br/>(only with --pull)"| C["local clone"]
  K["/etc/sops/age/keys.txt"] --> R
  C --> R["secrets-render"]
  R -->|"one file per secret<br/>owner / group / mode"| O["/run/secrets/stack/"]
  O -->|"compose secrets: file:"| D["containers"]
```

The host's config names no stacks and no paths in stack repositories: every `hosts/<host>/*.manifest.yaml` in the secrets repository is one stack. Where a stack repository is checked out on the host does not matter.

- At boot, the systemd unit runs before `docker.service` and renders from the local clone. It has no network access.
- At deploy time, `sudo secrets-render --pull` updates the local clone first, then renders.
- Decrypted values are held in memory and written only to the tmpfs. They are never written to persistent disk or to logs. Log lines name secrets, never show their values.

## Requirements

- Linux with systemd, rootful Docker and Docker Compose
- `python3` (3.9 or later) with PyYAML (`python3-yaml` on Debian and Ubuntu)
- `sops`
- `git` (for `--pull`)
- `age-keygen` once, to create the host key

## Installing

Done by provisioning, not by hand:

1. Install the requirements.
2. From a pinned release (tag `vX.Y.Z`) of this repository, install `secrets-render` to `/usr/local/bin/secrets-render` (mode `0755`) and `systemd/secrets-render.service` to `/etc/systemd/system/`.
3. Create the host's age key at `/etc/sops/age/keys.txt` (root, `0600`) and print its public key, so it can be added to the secrets repository's `.sops.yaml`.
4. Clone the secrets repository to `secrets_repo` as root, with a read-only deploy key.
5. Write `/etc/secrets-render/config.yaml` (root, `0600`) and enable the unit: `systemctl enable --now secrets-render.service`.

Pin a release version, not a branch, for example `secrets_render_version: v2.0.0` in provisioning. secrets-render runs as root and reads every secret on the host, so an update should arrive only through a reviewed change to that version. The installed version is the one provisioning pins; the tool itself has no `--version`.

## Usage

```sh
sudo secrets-render            # render every stack of this host from the local clone
sudo secrets-render --pull     # git pull --ff-only the secrets repository, then render
sudo secrets-render --check    # validate and decrypt, but write nothing
secrets-render --config PATH   # use another config file (default /etc/secrets-render/config.yaml)
```

Exit status: `0` when every stack rendered, `1` when a stack failed or `git pull` failed, `2` for a usage or config error.

If `--pull` fails, nothing is rendered. Stacks are found after the pull, so a manifest added in the same push is rendered in the same run.

After changing secrets, recreate the containers that read them (`docker compose up -d --force-recreate <service>`). Running containers keep the files they mounted, and most applications read secrets only at start.

### Adding a secret

1. In the secrets repository, add the value to `hosts/<host>/<stack>.sops.yaml` (`sops edit ...`) and an entry to `hosts/<host>/<stack>.manifest.yaml`, then push.
2. Add the matching `secrets:` entry to the stack's compose files.
3. On the host: `sudo secrets-render --pull`, then recreate the containers that use it.

A new stack is a new pair of files, `hosts/<host>/<stack>.manifest.yaml` and `hosts/<host>/<stack>.sops.yaml`. The host's config does not change.

## Config: `/etc/secrets-render/config.yaml`

```yaml
version: 2
host: host-a                                    # reads hosts/host-a/ in secrets_repo; must match `host` in every manifest
age_key_file: /etc/sops/age/keys.txt
secrets_repo: /var/lib/secrets-render/secrets   # local clone of the secrets repository
output_root: /run/secrets                       # must be on a tmpfs
```

Version 1 configs listed `stacks` with a path to each manifest. They are rejected with a message: move each manifest to `hosts/<host>/<stack>.manifest.yaml` in the secrets repository, remove `stacks`, and set `version: 2`. The manifest format is unchanged.

| In `secrets_repo/hosts/<host>/` | Result |
|---|---|
| `<stack>.manifest.yaml` with `<stack>.sops.yaml` | the stack is rendered |
| `<stack>.manifest.yaml` without `<stack>.sops.yaml` | the stack fails |
| `<stack>.sops.yaml` without a manifest | warning, not rendered |
| no manifests, or no such directory | warning, nothing rendered, exit `0` |
| `secrets_repo` missing | config error, exit `2` |

The secrets repository clone, like the config and the age key, must be owned by root: the unit keeps no capability to read other users' files.

A stack whose manifest is removed is no longer rendered, but its directory under `output_root` stays until the next boot.

The systemd unit creates and keeps `/run/secrets` (`RuntimeDirectory=secrets`) and can only write there. If `output_root` is something else, override `RuntimeDirectory` with a drop-in.

## Manifest: `hosts/<host>/<stack>.manifest.yaml` (in the secrets repository)

Plain YAML, not encrypted: it holds names, owners and modes, never values.

```yaml
version: 1
host: host-a                            # must equal the directory name and the config's host
stack: example-stack                    # must equal the file name without .manifest.yaml
directory: /run/secrets/example-stack   # must equal <output_root>/<stack>

files:
  - name: app_db_password    # key in the SOPS file, file name, and compose secret name
    owner: 1000              # numeric uid of the process that reads it inside the container
    group: 1000              # numeric gid
    mode: "0400"             # octal string
```

- The stack name follows the same rule as `name` below.
- `name` uses only letters, digits, `_`, `.` and `-`, and starts with a letter, digit or `_`. Names are unique within a manifest.
- `owner` and `group` are numbers. Container uids do not correspond to host user names. Compose `secrets:` cannot set them outside swarm, so the file's owner on the host is what the container sees.
- `mode` grants nothing to others and has no special bits (`0400`, `0440`, `0600`, ...).
- Unknown keys are rejected, to catch typos. Comments are free-form; use them to say which process reads a file and which other system holds the matching value.

See [examples/](examples/) for a config and a secrets repository layout with a manifest.

## SOPS file: `hosts/<host>/<stack>.sops.yaml` (in the secrets repository)

A flat YAML mapping from secret name to string value, encrypted with SOPS for the admin key and the host's age key.

```yaml
app_db_password: "..."
tls_key: |
  -----BEGIN PRIVATE KEY-----
  ...
```

Values are written byte for byte. No trailing newline is added (a `|` block keeps its own). Non-string values (numbers, booleans, dates, maps) are rejected, so YAML cannot silently change a value such as `0123`: quote them.

## Behavior (fail closed)

For each stack:

| Condition | Result |
|---|---|
| manifest invalid, or its `host`/`stack`/`directory` do not match the config and its file name | stack fails |
| a manifest name is missing from the SOPS file | stack fails |
| a value is empty or not a string | stack fails |
| the SOPS file cannot be decrypted with the host key | stack fails |
| a key in the SOPS file is not in the manifest | warning (name only), stack still renders |

- **A failed stack leaves its existing directory untouched.** At boot the tmpfs is empty, so a failed stack has no files and its containers refuse to start (`bind source path does not exist`). Other stacks still render.
- **A successful stack is swapped in whole.** It is written to a new temporary directory under `output_root`, then swapped into place. A stack directory never mixes old and new files, and files removed from the manifest disappear.
- **Directories are `0700 root:root`.** Containers do not need access to them: Docker bind-mounts each file, and the process inside the container is checked only against the file's own owner, group and mode.
- **Docker does not depend on the unit.** The unit is ordered `Before=docker.service`, but if rendering fails, Docker still starts and only the containers whose secret files are missing stay down. Check with `systemctl status secrets-render` and `journalctl -u secrets-render`.

## Versioning

Versions exist only as Git tags `vX.Y.Z` with a GitHub Release each; see [Releases](../../releases) for the changes in each version. The code carries no version number.

A change to the config or manifest format, or to how files are written, bumps the major version.

The `version:` field in the config and in each manifest is the format version, not the release version. Since v2.0.0 the config is format `2` and manifests are format `1`.

Published releases are immutable and `v*` tags cannot be moved or deleted (see CONTRIBUTING.md: Releases), so a pinned version always refers to the same code.

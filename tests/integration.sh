#!/bin/sh
# Integration test with the real sops and age, run as root on Linux.
#
#   docker run --rm --privileged -v "$PWD":/src:ro alpine:3.21 /src/tests/integration.sh
#
# --privileged is needed for `mount --bind`, which stands in for the bind mount
# Docker makes for each secret file.
set -eu

apk add --no-cache --quiet python3 py3-yaml sops age git su-exec >/dev/null

fail() { echo "FAIL: $*" >&2; exit 1; }
pass() { echo "ok: $*"; }

RENDER=/src/secrets-render
mkdir -p /run/secrets && mount -t tmpfs -o mode=0700 tmpfs /run/secrets

# Keys: the host key and an admin key, both recipients.
mkdir -p /etc/sops/age
age-keygen -o /etc/sops/age/keys.txt 2>/dev/null
age-keygen -o /root/admin.txt 2>/dev/null
HOST_PUB=$(age-keygen -y /etc/sops/age/keys.txt)
ADMIN_PUB=$(age-keygen -y /root/admin.txt)

REPO=/var/lib/secrets-render/secrets
mkdir -p "$REPO/hosts/host-a"
cat > "$REPO/.sops.yaml" <<EOF
creation_rules:
  - path_regex: ^hosts/host-a/
    age: $HOST_PUB,$ADMIN_PUB
  - path_regex: ^hosts/host-b/
    age: $ADMIN_PUB
EOF

cat > "$REPO/hosts/host-a/example-stack.sops.yaml" <<'EOF'
app_db_password: "p@ss w0rd'\"$x"
db_password: "db-secret-value"
tls_key: |
  -----BEGIN PRIVATE KEY-----
  MIIBVQIBADANBgkqhkiG9w0BAQEFAASCAT8wggE7AgEAAkEA
  -----END PRIVATE KEY-----
unused_key: "left-over"
EOF
(cd "$REPO" && SOPS_AGE_KEY_FILE=/root/admin.txt sops --encrypt --in-place hosts/host-a/example-stack.sops.yaml)
grep -q 'db-secret-value' "$REPO/hosts/host-a/example-stack.sops.yaml" && fail "value stored in clear"
pass "encrypted for host and admin"

MANIFEST="$REPO/hosts/host-a/example-stack.manifest.yaml"
cat > "$MANIFEST" <<'EOF'
version: 1
host: host-a
stack: example-stack
directory: /run/secrets/example-stack
files:
  - name: app_db_password
    owner: 1000
    group: 1000
    mode: "0400"
  - name: db_password
    owner: 70
    group: 1000
    mode: "0440"
  - name: tls_key
    owner: 65532
    group: 65532
    mode: "0400"
EOF

mkdir -p /etc/secrets-render
cat > /etc/secrets-render/config.yaml <<EOF
version: 2
host: host-a
age_key_file: /etc/sops/age/keys.txt
secrets_repo: $REPO
output_root: /run/secrets
EOF

# --check decrypts with the host key and writes nothing.
python3 "$RENDER" --check 2>/tmp/log || { cat /tmp/log; fail "--check"; }
[ -e /run/secrets/example-stack ] && fail "--check wrote files"
pass "--check"

python3 "$RENDER" 2>/tmp/log || { cat /tmp/log; fail "render"; }
grep -q 'not in the manifest: unused_key' /tmp/log || fail "no warning for unused_key"
grep -q -e 'db-secret-value' -e 'left-over' -e 'p@ss' /tmp/log && fail "value in log"
pass "render (warning for unused_key, no values in log)"

D=/run/secrets/example-stack
check_file() { # name owner:group mode
  got=$(stat -c '%u:%g %a' "$D/$1")
  [ "$got" = "$2 $3" ] || fail "$1 is $got, want $2 $3"
}
check_file app_db_password 1000:1000 400
check_file db_password 70:1000 440
check_file tls_key 65532:65532 400
[ "$(stat -c '%u:%g %a' "$D")" = "0:0 700" ] || fail "stack directory is $(stat -c '%u:%g %a' "$D")"
printf '%s' "p@ss w0rd'\"\$x" | cmp -s - "$D/app_db_password" || fail "app_db_password content"
printf '%s' "db-secret-value" | cmp -s - "$D/db_password" || fail "db_password content"
printf -- '-----BEGIN PRIVATE KEY-----\nMIIBVQIBADANBgkqhkiG9w0BAQEFAASCAT8wggE7AgEAAkEA\n-----END PRIVATE KEY-----\n' \
  | cmp -s - "$D/tls_key" || fail "tls_key content"
pass "owner, group, mode and exact content"

# Through a bind mount (what Docker does), the reader needs only the file's own
# permissions: the 0700 root directory on the host is not in its path.
mkdir -p /ctr && mount -t tmpfs tmpfs /ctr
for f in app_db_password db_password tls_key; do touch "/ctr/$f"; mount --bind "$D/$f" "/ctr/$f"; done
su-exec 1000:1000 cat /ctr/app_db_password >/dev/null || fail "uid 1000 cannot read its file through the bind mount"
su-exec 1000:1000 cat /ctr/db_password >/dev/null || fail "gid 1000 cannot read db_password"
su-exec 70:70 cat /ctr/db_password >/dev/null || fail "uid 70 cannot read db_password"
su-exec 65532:65532 cat /ctr/tls_key >/dev/null || fail "uid 65532 cannot read tls_key"
su-exec 1001:1001 cat /ctr/app_db_password >/dev/null 2>&1 && fail "uid 1001 can read app_db_password"
su-exec 1000:1000 cat "$D/app_db_password" >/dev/null 2>&1 && fail "the host path is readable by uid 1000"
pass "bind-mounted files readable by their owner only; host path closed"
for f in app_db_password db_password tls_key; do umount "/ctr/$f"; done

# A manifest entry with no value fails the stack and leaves the files in place.
cp "$MANIFEST" /root/manifest.bak
cat >> "$MANIFEST" <<'EOF'
  - name: missing_one
    owner: 0
    group: 0
    mode: "0400"
EOF
if python3 "$RENDER" 2>/tmp/log; then fail "missing value did not fail"; fi
grep -q 'missing_one is missing from the SOPS file' /tmp/log || { cat /tmp/log; fail "message"; }
check_file app_db_password 1000:1000 400
pass "missing value fails closed, previous files kept"

# A SOPS file the host key cannot decrypt fails that stack.
mkdir -p "$REPO/hosts/host-b"
printf 'a: "b"\n' > "$REPO/hosts/host-b/example-stack.sops.yaml"
(cd "$REPO" && SOPS_AGE_KEY_FILE=/root/admin.txt sops --encrypt --in-place hosts/host-b/example-stack.sops.yaml)
cp /root/manifest.bak "$MANIFEST"
cp "$REPO/hosts/host-a/example-stack.sops.yaml" /root/sops.bak
cp "$REPO/hosts/host-b/example-stack.sops.yaml" "$REPO/hosts/host-a/example-stack.sops.yaml"
if python3 "$RENDER" 2>/tmp/log; then fail "foreign SOPS file did not fail"; fi
grep -q 'sops could not decrypt' /tmp/log || { cat /tmp/log; fail "message"; }
check_file app_db_password 1000:1000 400
pass "file not encrypted for this host fails, previous files kept"
cp /root/sops.bak "$REPO/hosts/host-a/example-stack.sops.yaml"

# Not on a tmpfs: refuse to start.
sed -i 's#output_root: /run/secrets#output_root: /var/tmp/secrets#' /etc/secrets-render/config.yaml
set +e; python3 "$RENDER" 2>/tmp/log; code=$?; set -e
[ "$code" = 2 ] || fail "exit $code for non-tmpfs output_root"
grep -q 'not on a tmpfs' /tmp/log || fail "message"
pass "non-tmpfs output_root refused"

echo "all integration checks passed"

"""Tests for secrets-render.

Run with: python3 -m unittest discover -s tests

sops is replaced by tests/fake_sops.py, which prints the "encrypted" file as is.
Files are owned by the current user, so the tests do not need root. Changing
ownership to other uids is covered by tests/integration.sh, which runs as root
in a container with the real sops and age.
"""

import contextlib
import importlib.machinery
import importlib.util
import io
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(HERE), "secrets-render")
FAKE_SOPS = os.path.join(HERE, "fake_sops.py")


def load_module():
    loader = importlib.machinery.SourceFileLoader("secrets_render", SCRIPT)
    spec = importlib.util.spec_from_loader("secrets_render", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


sr = load_module()

UID = os.getuid()
GID = os.getgid()
PEM = "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n"


class Env:
    """A temporary host layout: config, secrets repo (manifests and values), output root."""

    def __init__(self, base):
        self.base = base
        self.repo = os.path.join(base, "repo")
        self.host_dir = os.path.join(self.repo, "hosts", "host-a")
        self.out = os.path.join(base, "run-secrets")
        self.config_path = os.path.join(base, "config.yaml")
        os.makedirs(self.host_dir)

    def add_stack(self, name, files, values, manifest_overrides=None):
        manifest = {
            "version": 1,
            "host": "host-a",
            "stack": name,
            "directory": os.path.join(self.out, name),
            "files": files,
        }
        manifest.update(manifest_overrides or {})
        with open(os.path.join(self.host_dir, name + ".manifest.yaml"), "w") as handle:
            yaml.safe_dump(manifest, handle)
        self.write_values(name, values)

    def write_values(self, name, values):
        path = os.path.join(self.host_dir, name + ".sops.yaml")
        with open(path, "w") as handle:
            if isinstance(values, str):
                handle.write(values)
            else:
                yaml.safe_dump(values, handle, default_style='"')

    def write_config(self, **overrides):
        config = {
            "version": 2,
            "host": "host-a",
            "age_key_file": os.path.join(self.base, "keys.txt"),
            "secrets_repo": self.repo,
            "output_root": self.out,
        }
        config.update(overrides)
        with open(self.config_path, "w") as handle:
            yaml.safe_dump(config, handle)


def entry(name, mode="0400", owner=UID, group=GID):
    return {"name": name, "owner": owner, "group": group, "mode": mode}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.env = Env(self.tmp)
        patches = [
            mock.patch.object(sr, "mount_fs_type", return_value="tmpfs"),
            mock.patch.dict(os.environ, {"SECRETS_RENDER_SOPS": FAKE_SOPS}),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_main(self, *args):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = sr.main(["--config", self.env.config_path] + list(args))
        self.stderr = stderr.getvalue()
        return code

    def read(self, stack, name):
        with open(os.path.join(self.env.out, stack, name), "rb") as handle:
            return handle.read()

    def listing(self, stack):
        return sorted(os.listdir(os.path.join(self.env.out, stack)))

    def assert_no_values_in_log(self, *values):
        for value in values:
            self.assertNotIn(value, self.stderr)


class RenderTest(Base):
    def test_renders_files_with_exact_content_mode_and_owner(self):
        self.env.add_stack(
            "app",
            [entry("token"), entry("tls_key", mode="0440")],
            {"token": "s3cr3t-value", "tls_key": PEM},
        )
        self.env.write_config()
        self.assertEqual(self.run_main(), 0, self.stderr)

        self.assertEqual(self.read("app", "token"), b"s3cr3t-value")  # no newline added
        self.assertEqual(self.read("app", "tls_key"), PEM.encode())
        token = os.stat(os.path.join(self.env.out, "app", "token"))
        self.assertEqual(stat.S_IMODE(token.st_mode), 0o400)
        self.assertEqual((token.st_uid, token.st_gid), (UID, GID))
        self.assertEqual(
            stat.S_IMODE(os.stat(os.path.join(self.env.out, "app", "tls_key")).st_mode), 0o440
        )
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.env.out, "app")).st_mode), 0o700)
        self.assertIn("app: rendered 2 files", self.stderr)
        self.assert_no_values_in_log("s3cr3t-value", "AAAA")

    def test_rerender_replaces_directory_and_drops_removed_files(self):
        self.env.add_stack("app", [entry("a"), entry("b")], {"a": "1", "b": "2"})
        self.env.write_config()
        self.assertEqual(self.run_main(), 0, self.stderr)

        self.env.add_stack("app", [entry("a")], {"a": "new"})
        self.env.write_config()
        self.assertEqual(self.run_main(), 0, self.stderr)
        self.assertEqual(self.listing("app"), ["a"])
        self.assertEqual(self.read("app", "a"), b"new")
        self.assertEqual(os.listdir(self.env.out), ["app"])  # no .tmp- or .old- left

    def test_extra_key_warns_but_renders(self):
        self.env.add_stack("app", [entry("a")], {"a": "1", "unused": "zzz-hidden"})
        self.env.write_config()
        self.assertEqual(self.run_main(), 0, self.stderr)
        self.assertIn("not in the manifest: unused", self.stderr)
        self.assert_no_values_in_log("zzz-hidden")

    def test_check_writes_nothing(self):
        self.env.add_stack("app", [entry("a")], {"a": "1"})
        self.env.write_config()
        self.assertEqual(self.run_main("--check"), 0, self.stderr)
        self.assertFalse(os.path.exists(self.env.out))
        self.assertIn("nothing written", self.stderr)

    def test_leftovers_from_an_interrupted_run_are_removed(self):
        os.makedirs(os.path.join(self.env.out, ".app.tmp-abc"))
        os.makedirs(os.path.join(self.env.out, ".app.old-def"))
        os.makedirs(os.path.join(self.env.out, ".other.tmp-abc"))
        self.env.add_stack("app", [entry("a")], {"a": "1"})
        self.env.write_config()
        self.assertEqual(self.run_main(), 0, self.stderr)
        self.assertEqual(sorted(os.listdir(self.env.out)), [".other.tmp-abc", "app"])

    def test_stacks_are_found_from_manifests_of_this_host_only(self):
        self.env.add_stack("one", [entry("a")], {"a": "1"})
        self.env.add_stack("two", [entry("b")], {"b": "2"})
        other = os.path.join(self.env.repo, "hosts", "host-b")
        os.makedirs(other)
        for name in ("three.manifest.yaml", "three.sops.yaml"):
            shutil.copy(os.path.join(self.env.host_dir, "one." + name.split(".", 1)[1]), os.path.join(other, name))
        self.env.write_config()
        self.assertEqual(self.run_main(), 0, self.stderr)
        self.assertEqual(sorted(os.listdir(self.env.out)), ["one", "two"])

    def test_sops_file_without_manifest_warns(self):
        self.env.add_stack("app", [entry("a")], {"a": "1"})
        self.env.write_values("orphan", {"x": "zzz-orphan"})
        self.env.write_config()
        self.assertEqual(self.run_main(), 0, self.stderr)
        self.assertIn("orphan.sops.yaml has no manifest", self.stderr)
        self.assertEqual(os.listdir(self.env.out), ["app"])
        self.assert_no_values_in_log("zzz-orphan")

    def test_no_manifests_warns_and_renders_nothing(self):
        self.env.write_config()
        self.assertEqual(self.run_main(), 0, self.stderr)
        self.assertIn("no manifests in", self.stderr)
        self.assertFalse(os.path.exists(self.env.out))

    def test_no_host_directory_warns_and_renders_nothing(self):
        os.rmdir(self.env.host_dir)
        self.env.write_config()
        self.assertEqual(self.run_main(), 0, self.stderr)
        self.assertIn("no manifests in", self.stderr)


class FailClosedTest(Base):
    def render_ok_first(self):
        self.env.add_stack("app", [entry("a")], {"a": "old"})
        self.env.write_config()
        self.assertEqual(self.run_main(), 0, self.stderr)

    def assert_failed_and_untouched(self, code, message):
        self.assertEqual(code, 1, self.stderr)
        self.assertIn(message, self.stderr)
        self.assertEqual(self.listing("app"), ["a"])
        self.assertEqual(self.read("app", "a"), b"old")

    def test_missing_key_fails_and_keeps_previous_files(self):
        self.render_ok_first()
        self.env.add_stack("app", [entry("a"), entry("b")], {"a": "new-value-x"})
        self.env.write_config()
        self.assert_failed_and_untouched(self.run_main(), "b is missing from the SOPS file")
        self.assert_no_values_in_log("new-value-x")

    def test_empty_value_fails(self):
        self.render_ok_first()
        self.env.add_stack("app", [entry("a")], {"a": ""})
        self.env.write_config()
        self.assert_failed_and_untouched(self.run_main(), "a is empty")

    def test_non_string_value_fails(self):
        self.render_ok_first()
        self.env.add_stack("app", [entry("a")], "a: 0123\n")
        self.env.write_config()
        self.assert_failed_and_untouched(self.run_main(), "a is not a string")
        self.assert_no_values_in_log("0123", "83")

    def test_sops_failure_fails_only_that_stack(self):
        self.env.add_stack("broken", [entry("a")], {"a": "1"})
        self.env.add_stack("good", [entry("a")], {"a": "2"})
        self.env.write_values("broken", "FAKE_SOPS_FAIL\n")
        self.env.write_config()
        self.assertEqual(self.run_main(), 1, self.stderr)
        self.assertIn("broken: sops could not decrypt", self.stderr)
        self.assertEqual(os.listdir(self.env.out), ["good"])

    def test_invalid_decrypted_yaml_is_not_quoted(self):
        self.env.add_stack("app", [entry("a")], "a: [unclosed-secret-zz\n")
        self.env.write_config()
        self.assertEqual(self.run_main(), 1, self.stderr)
        self.assertIn("is not valid YAML", self.stderr)
        self.assert_no_values_in_log("unclosed-secret-zz")

    def test_missing_sops_file_fails(self):
        self.env.add_stack("app", [entry("a")], {"a": "1"})
        os.remove(os.path.join(self.env.host_dir, "app.sops.yaml"))
        self.env.write_config()
        self.assertEqual(self.run_main(), 1, self.stderr)
        self.assertIn("SOPS file not found", self.stderr)

    def test_symlink_in_place_of_the_stack_directory_fails(self):
        os.makedirs(self.env.out)
        os.symlink(self.tmp, os.path.join(self.env.out, "app"))
        self.env.add_stack("app", [entry("a")], {"a": "1"})
        self.env.write_config()
        self.assertEqual(self.run_main(), 1, self.stderr)
        self.assertIn("is not a directory", self.stderr)
        self.assertTrue(os.path.islink(os.path.join(self.env.out, "app")))

    def test_invalid_stack_file_name_fails_only_that_stack(self):
        self.env.add_stack("good", [entry("a")], {"a": "1"})
        with open(os.path.join(self.env.host_dir, ".manifest.yaml"), "w") as handle:
            handle.write("version: 1\n")
        self.env.write_config()
        self.assertEqual(self.run_main(), 1, self.stderr)
        self.assertIn("stack name '' is not a valid name", self.stderr)
        self.assertEqual(os.listdir(self.env.out), ["good"])


class ManifestValidationTest(Base):
    def expect_stack_error(self, message, files=None, values=None, **overrides):
        self.env.add_stack(
            "app",
            files if files is not None else [entry("a")],
            values if values is not None else {"a": "1"},
            overrides,
        )
        self.env.write_config()
        self.assertEqual(self.run_main(), 1, self.stderr)
        self.assertIn(message, self.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.env.out, "app")))

    def test_host_mismatch(self):
        self.expect_stack_error("does not match the config", host="host-b")

    def test_stack_mismatch(self):
        self.expect_stack_error("does not match the file name", stack="other")

    def test_directory_mismatch(self):
        self.expect_stack_error("directory must be", directory="/run/secrets/elsewhere")

    def test_version_mismatch(self):
        self.expect_stack_error("version must be 1", version=2)

    def test_mode_for_others_is_rejected(self):
        self.expect_stack_error("grants access to others", files=[entry("a", mode="0404")])

    def test_mode_must_be_a_string(self):
        self.expect_stack_error("mode must be an octal string", files=[entry("a", mode=256)])

    def test_special_mode_bits_are_rejected(self):
        self.expect_stack_error("mode must be an octal string", files=[entry("a", mode="4400")])

    def test_owner_must_be_numeric(self):
        self.expect_stack_error("owner must be a non-negative number", files=[entry("a", owner="root")])

    def test_bool_owner_is_rejected(self):
        self.expect_stack_error("owner must be a non-negative number", files=[entry("a", owner=True)])

    def test_unknown_key_is_rejected(self):
        bad = entry("a")
        bad["consumer"] = "x"
        self.expect_stack_error("unknown keys: consumer", files=[bad])

    def test_duplicate_name(self):
        self.expect_stack_error("duplicate name a", files=[entry("a"), entry("a")])

    def test_path_like_name_is_rejected(self):
        self.expect_stack_error("is not a valid name", files=[entry("../a")])

    def test_dot_name_is_rejected(self):
        self.expect_stack_error("is not a valid name", files=[entry(".hidden")])

    def test_empty_files(self):
        self.expect_stack_error("files must be a non-empty list", files=[])

    def test_files_entry_must_be_a_mapping(self):
        self.expect_stack_error("files[0] must be a mapping", files=[None])


class ConfigValidationTest(Base):
    def expect_config_error(self, message, **overrides):
        self.env.add_stack("app", [entry("a")], {"a": "1"})
        self.env.write_config(**overrides)
        self.assertEqual(self.run_main(), 2, self.stderr)
        self.assertIn(message, self.stderr)
        self.assertFalse(os.path.exists(self.env.out))

    def test_missing_config_file(self):
        self.assertEqual(self.run_main(), 2)
        self.assertIn("cannot read", self.stderr)

    def test_version(self):
        self.expect_config_error("version must be 2", version=3)

    def test_version_1_config_is_rejected_with_a_hint(self):
        self.expect_config_error(
            "version 1 configs are no longer supported",
            version=1,
            stacks=[{"name": "app", "manifest": "/srv/app/secrets-manifest.yaml"}],
        )

    def test_stacks_key_is_rejected(self):
        self.expect_config_error("unknown keys: stacks", stacks=[])

    def test_relative_output_root(self):
        self.expect_config_error("output_root must be an absolute path", output_root="run/secrets")

    def test_missing_secrets_repo(self):
        self.expect_config_error("is not a directory", secrets_repo=os.path.join(self.tmp, "missing"))

    def test_output_root_not_on_tmpfs(self):
        self.env.add_stack("app", [entry("a")], {"a": "1"})
        self.env.write_config()
        with mock.patch.object(sr, "mount_fs_type", return_value="ext4"):
            self.assertEqual(self.run_main(), 2)
        self.assertIn("not on a tmpfs", self.stderr)


class MountTypeTest(unittest.TestCase):
    def test_longest_mount_point_wins(self):
        mounts = textwrap.dedent(
            """\
            /dev/sda1 / ext4 rw 0 0
            tmpfs /run tmpfs rw 0 0
            tmpfs /run/user/1000 tmpfs rw 0 0
            /dev/sdb1 /run/secretsx ext4 rw 0 0
            """
        )
        with mock.patch("builtins.open", mock.mock_open(read_data=mounts)), mock.patch.object(
            sr.os.path, "realpath", side_effect=lambda p: p
        ):
            self.assertEqual(sr.mount_fs_type("/run/secrets/app"), "tmpfs")
            self.assertEqual(sr.mount_fs_type("/run/secretsx/app"), "ext4")
            self.assertEqual(sr.mount_fs_type("/srv/app"), "ext4")


@unittest.skipIf(shutil.which("git") is None, "git is not installed")
class PullTest(Base):
    def git(self, cwd, *args):
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "init.defaultBranch=main"]
            + list(args),
            cwd=cwd,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def setUp(self):
        super().setUp()
        self.upstream = os.path.join(self.tmp, "upstream")
        self.work = os.path.join(self.tmp, "work")
        os.makedirs(os.path.join(self.work, "hosts", "host-a"))
        self.git(self.tmp, "init", "--bare", self.upstream)
        self.git(self.tmp, "init", self.work)
        self.set_upstream_value("v1")
        self.git(self.work, "remote", "add", "origin", self.upstream)
        self.git(self.work, "push", "origin", "HEAD:main")
        shutil.rmtree(self.env.repo)
        self.git(self.tmp, "clone", "--branch", "main", self.upstream, self.env.repo)
        self.env.add_stack("app", [entry("a")], {"a": "unused"})
        # add_stack wrote into the clone; restore it to the committed state
        self.git(self.env.repo, "checkout", "--", ".")
        self.env.write_config()

    def set_upstream_value(self, value):
        with open(os.path.join(self.work, "hosts", "host-a", "app.sops.yaml"), "w") as handle:
            handle.write('a: "%s"\n' % value)
        self.git(self.work, "add", "-A")
        self.git(self.work, "commit", "-m", value)

    def test_pull_then_render(self):
        self.set_upstream_value("v2")
        self.git(self.work, "push", "origin", "HEAD:main")
        self.assertEqual(self.run_main(), 0, self.stderr)
        self.assertEqual(self.read("app", "a"), b"v1")  # without --pull: local clone
        self.assertEqual(self.run_main("--pull"), 0, self.stderr)
        self.assertEqual(self.read("app", "a"), b"v2")

    def test_pulled_manifest_is_rendered_in_the_same_run(self):
        with open(os.path.join(self.work, "hosts", "host-a", "new.manifest.yaml"), "w") as handle:
            yaml.safe_dump(
                {
                    "version": 1,
                    "host": "host-a",
                    "stack": "new",
                    "directory": os.path.join(self.env.out, "new"),
                    "files": [entry("n")],
                },
                handle,
            )
        with open(os.path.join(self.work, "hosts", "host-a", "new.sops.yaml"), "w") as handle:
            handle.write('n: "pulled"\n')
        self.git(self.work, "add", "-A")
        self.git(self.work, "commit", "-m", "new")
        self.git(self.work, "push", "origin", "HEAD:main")
        self.assertEqual(self.run_main("--pull"), 0, self.stderr)
        self.assertEqual(self.read("new", "n"), b"pulled")

    def test_failed_pull_renders_nothing(self):
        self.git(self.env.repo, "remote", "set-url", "origin", os.path.join(self.tmp, "missing"))
        self.assertEqual(self.run_main("--pull"), 1, self.stderr)
        self.assertIn("git pull failed", self.stderr)
        self.assertFalse(os.path.exists(self.env.out))


class CliTest(unittest.TestCase):
    def test_help_runs_as_a_script(self):
        out = subprocess.run([sys.executable, SCRIPT, "--help"], stdout=subprocess.PIPE, check=True)
        self.assertIn(b"secrets-render", out.stdout)

    def test_examples_are_valid(self):
        examples = os.path.join(os.path.dirname(HERE), "examples")
        config = sr.parse_config(os.path.join(examples, "config.yaml"))
        config["secrets_repo"] = os.path.join(examples, "secrets-repo")
        stacks = sr.discover_stacks(config)
        self.assertEqual([stack["name"] for stack in stacks], ["example-stack"])
        entries = sr.parse_manifest(config, stacks[0])
        self.assertEqual([e["name"] for e in entries], ["app_db_password", "db_password"])


if __name__ == "__main__":
    unittest.main()

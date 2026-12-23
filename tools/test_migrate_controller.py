"""Offline checks for the local controller migration. No real inventory is used."""

import contextlib
import io
import os
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import migrate_controller as controller
import yaml


class ControllerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "ansible"
        self.src = self.root / "keycloak-technical"
        self.dst = self.root / "keycloak"
        self.legacy = self.root / "files/keycloak"
        self.config = self.root / "vars/keycloak.yml"
        sample = Path(__file__).resolve().parents[1]
        for base in (self.root, self.src):
            (base / "vars").mkdir(parents=True)
            (base / "files/keycloak").mkdir(parents=True)
        for name in (".gitignore", "files/keycloak/keycloak.yaml.j2"):
            (self.src / name).write_bytes((sample / name).read_bytes())
        cfg = yaml.safe_load((sample / "vars/keycloak.example.yml").read_text())
        cfg.pop("kc_version", None)
        cfg.update(kc_ca_cert="custom.pem", kc_keytab="server.keytab")
        self.config.write_text(yaml.safe_dump(cfg))
        for name in ("keycloak.env", "custom.pem", "server.keytab"):
            (self.legacy / name).write_text("private-test-value")
        (self.src / ".technical-login-state.json").write_text("saved-state")
        (self.root / "hosts").touch()
        for args in (
            ["init", "-q", "-b", "main"],
            ["add", "."],
            ["-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "base"],
            ["update-ref", "refs/remotes/origin/main", "HEAD"],
        ):
            subprocess.run(["git", *args], cwd=self.src, check=True)
        # Simulate the controller's syntax check and ensure the script only requests --syntax-check.
        self.check = self.root / "ansible-playbook"
        self.check.write_text('#!/bin/sh\ntest "$4" = "--syntax-check"\n')
        self.check.chmod(0o700)
        env = patch.dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"])
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(os.umask, os.umask(0o077))

    def run_tool(self, *extra):
        argv = [
            "migrate_controller.py",
            "--root",
            str(self.root),
            "--current-version",
            "26.8.4",
            "--backup-dir",
            str(self.root.parent / "backups"),
            *extra,
        ]
        output = io.StringIO()
        with patch("sys.argv", argv), contextlib.redirect_stdout(output):
            controller.main()
        self.assertNotIn("private-test-value", output.getvalue())

    def test_preview_and_migration(self):
        self.run_tool()
        self.assertFalse((self.src / "vars/keycloak.yml").exists())
        self.assertFalse((self.root.parent / "backups").exists())
        self.run_tool("--apply")
        self.assertFalse(self.src.exists())
        self.assertEqual(controller.git(self.dst, "status", "--porcelain"), b"")
        self.assertEqual((self.dst / ".technical-login-state.json").read_text(), "saved-state")
        cfg = yaml.safe_load((self.dst / "vars/keycloak.yml").read_text())
        self.assertEqual(cfg["kc_version"], "latest")
        self.assertIs(cfg["kc_technical_login"], True)
        for f in self.legacy.iterdir():
            dest = self.dst / "files/keycloak" / f.name
            self.assertEqual(f.read_bytes(), dest.read_bytes())
            self.assertEqual(dest.stat().st_mode & 0o777, 0o600)
        archive = next((self.root.parent / "backups").glob("*/before.tar.gz"))
        self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
        with tarfile.open(archive) as tar:
            self.assertEqual(tar.extractfile("vars/keycloak.yml").read(), self.config.read_bytes())
        with self.assertRaisesRegex(SystemExit, "уже существует"):
            self.run_tool("--apply")

    def test_refuse_conflict_and_missing_keytab(self):
        env = self.src / "files/keycloak/keycloak.env"
        env.write_text("other")
        with self.assertRaisesRegex(SystemExit, "Разные версии"):
            self.run_tool("--apply")
        self.assertEqual(env.read_text(), "other")
        env.unlink()
        (self.legacy / "server.keytab").unlink()
        with self.assertRaisesRegex(SystemExit, "Нет файла"):
            self.run_tool("--apply")
        self.assertFalse(self.dst.exists())

    def test_failed_syntax_check_restores_files(self):
        self.check.write_text("#!/bin/sh\nexit 1\n")
        original = self.src / "vars/keycloak.yml"
        original.write_bytes(self.config.read_bytes())
        with self.assertRaisesRegex(SystemExit, "syntax-check"):
            self.run_tool("--apply")
        self.assertEqual(original.read_bytes(), self.config.read_bytes())
        self.assertFalse((self.src / "files/keycloak/keycloak.env").exists())
        self.assertFalse(self.dst.exists())

    def test_keep_explicit_tag_and_avoid_duplicate_keys(self):
        for tag in ("latest", "26.8.4"):
            with self.subTest(tag=tag):
                raw = self.config.read_bytes() + f'kc_version: "{tag}"\n'.encode()
                cfg, updated = controller.settings(raw, "26.8.4")
                self.assertEqual(cfg["kc_version"], tag)
                self.assertEqual(updated.count(b"kc_version:"), 1)
                self.assertEqual(controller.settings(updated, "26.8.4")[1], updated)

    def test_refuse_wrong_version_and_dirty_checkout(self):
        self.config.write_text(self.config.read_text() + 'kc_version: "26.8.3"\n')
        with self.assertRaisesRegex(SystemExit, "kc_version"):
            self.run_tool()
        (self.src / "untracked.txt").touch()
        with self.assertRaisesRegex(SystemExit, "локальные правки"):
            self.run_tool("--apply")

    def old_layout(self):
        self.config.unlink()
        (self.legacy / "keycloak.env").unlink()
        values = {
            "kc_nodes": ["192.0.2.1", "192.0.2.2"],
            "kc_proxies": ["192.0.2.3"],
            "kc_monitoring": ["192.0.2.4"],
            "kc_http_port": 28080,
        }
        (self.root / "install_keycloak.yaml").write_text(
            yaml.safe_dump([{"hosts": "docker", "vars": values}])
        )
        service = {
            "dns": ["192.0.2.5"],
            "volumes": ["./custom.pem:/opt/keycloak/custom.pem", "./server.keytab:/etc/krb5.keytab:ro"],
            "environment": {
                "KC_HOSTNAME": "https://sso.example.test",
                "KC_DB": "mariadb",
                "KC_DB_URL": "jdbc:mariadb://db.example.test:3306/keycloak",
                "KC_DB_USERNAME": "test-db",
                "KC_DB_PASSWORD": "private-test-value #1 $$text",
                "KC_BOOTSTRAP_ADMIN_USERNAME": "test-admin",
                "KC_BOOTSTRAP_ADMIN_PASSWORD": "private-test-value",
                "KC_PROXY_TRUSTED_ADDRESSES": "192.0.2.3,172.16.0.0/12",
                "TZ": "Europe/Moscow",
                "KC_TRUSTSTORE_PATHS": "/opt/keycloak/custom.pem",
                "KC_HTTP_PORT": 28080,
                "JAVA_OPTS_APPEND": "-Djgroups.bind.address={{ nodeip }}",
            },
        }
        template = self.legacy / "keycloak.yaml.j2"
        template.write_text(yaml.safe_dump({"services": {"keycloak": service}}))
        return template

    def test_from_legacy_preserves_sources_and_separates_credentials(self):
        self.old_layout()
        for name in ("keycloak1.yaml", "keycloak2.yaml", "ca.jks", "cache-ispn-jdbc-ping.xml"):
            (self.legacy / name).write_bytes(b"archived-only")
        original = {f.name: f.read_bytes() for f in self.legacy.iterdir()}
        with self.assertRaisesRegex(SystemExit, "from-legacy"):
            self.run_tool("--apply")
        self.run_tool("--from-legacy")
        self.assertFalse((self.root.parent / "backups").exists())
        self.assertFalse((self.src / "vars/keycloak.yml").exists())
        self.assertFalse((self.src / "files/keycloak/keycloak.env").exists())
        self.run_tool("--from-legacy", "--apply")
        cfg_path = self.dst / "vars/keycloak.yml"
        cfg = yaml.safe_load(cfg_path.read_bytes())
        self.assertEqual(cfg["kc_version"], "latest")
        self.assertIs(cfg["kc_technical_login"], True)
        self.assertEqual(cfg["kc_nodes"], ["192.0.2.1", "192.0.2.2"])
        self.assertEqual(cfg["kc_proxies"], ["192.0.2.3"])
        self.assertEqual(cfg["kc_ca_cert"], "custom.pem")
        self.assertEqual(cfg["kc_keytab"], "server.keytab")
        self.assertEqual(cfg["dns_server"], "192.0.2.5")
        self.assertNotIn("private-test-value", cfg_path.read_text())
        env = self.dst / "files/keycloak/keycloak.env"
        self.assertIn("KC_DB_PASSWORD='private-test-value #1 $text'\n", env.read_text())
        self.assertEqual(env.stat().st_mode & 0o777, 0o600)
        self.assertEqual(cfg_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(controller.git(self.dst, "status", "--porcelain"), b"")
        archive = next((self.root.parent / "backups").glob("*/before.tar.gz"))
        with tarfile.open(archive) as tar:
            for name, data in original.items():
                self.assertEqual(tar.extractfile("files/keycloak/" + name).read(), data)
                self.assertEqual((self.legacy / name).read_bytes(), data)
                if data == b"archived-only":
                    self.assertFalse((env.parent / name).exists())

    def test_legacy_reject_conflicts_and_unresolved_parameters(self):
        template = self.old_layout()
        original = template.read_text()
        env = self.legacy / "keycloak.env"
        env.write_text("different")
        with self.assertRaisesRegex(SystemExit, "keycloak.env"):
            self.run_tool("--from-legacy", "--apply")
        env.unlink()
        for field, value in (
            ("KC_DB_PASSWORD", "$DB_PASSWORD"),
            ("KC_DB_PASSWORD", "{{ secret }}"),
            ("KC_PROXY_TRUSTED_ADDRESSES", "192.0.2.99,172.16.0.0/12"),
            ("KC_TRUSTSTORE_PATHS", "/opt/keycloak/ca.jks"),
        ):
            data = yaml.safe_load(original)
            data["services"]["keycloak"]["environment"][field] = value
            template.write_text(yaml.safe_dump(data))
            with self.assertRaises(SystemExit) as exc:
                self.run_tool("--from-legacy", "--apply")
            self.assertNotIn("private-test-value", str(exc.exception))
        self.assertFalse(self.dst.exists())
        self.assertFalse((self.root.parent / "backups").exists())

    def test_legacy_rejects_duplicate_or_invalid_yaml_without_source_lines(self):
        template = self.old_layout()
        for value in ("x: private-test-value\nx: other", "x: [private-test-value"):
            template.write_text(value)
            with self.assertRaisesRegex(SystemExit, "Проверьте YAML") as exc:
                self.run_tool("--from-legacy", "--apply")
            self.assertNotIn("private-test-value", str(exc.exception))

    def test_legacy_rollback_after_bad_syntax(self):
        template = self.old_layout()
        original = template.read_bytes()
        self.check.write_text("#!/bin/sh\nexit 1\n")
        with self.assertRaisesRegex(SystemExit, "syntax-check"):
            self.run_tool("--from-legacy", "--apply")
        self.assertEqual(template.read_bytes(), original)
        self.assertFalse((self.src / "vars/keycloak.yml").exists())
        self.assertFalse((self.src / "files/keycloak/keycloak.env").exists())
        self.assertFalse(self.dst.exists())

import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import configure  # noqa: E402


def mapping(source, target, read_only=False):
    return {
        "providerId": "user-attribute-ldap-mapper",
        "config": {
            "user.model.attribute": [source],
            "ldap.attribute": [target],
            "read.only": [str(read_only).lower()],
        },
    }


def full_name(read_only=False):
    return {
        "providerId": "full-name-ldap-mapper",
        "config": {"ldap.full.name.attribute": ["CN"], "read.only": [str(read_only).lower()]},
    }


class MapperChecks(unittest.TestCase):
    def setUp(self):
        self.sam = mapping("username", "sAMAccountName")
        self.mail = mapping("email", "mail")
        self.cn = mapping("username", "cn")
        self.output = io.StringIO()

    def check(self, *mappers):
        with redirect_stdout(self.output):
            configure.check_mappers([self.sam, self.mail, *mappers])

    def test_creation_modes(self):
        self.check(self.cn)
        self.check(mapping("username", "CN", read_only=True))
        self.check(full_name())
        self.assertIn("переименовать", self.output.getvalue())

    def test_missing_conflicting_or_unsafe_cn(self):
        for case in ([], [self.cn, full_name()], [full_name(read_only=True)], [mapping("email", "cn")]):
            with self.subTest(case=case), self.assertRaisesRegex(SystemExit, "cn"):
                self.check(*case)

    def test_other_attributes_still_require_write_access(self):
        for mapper in (self.sam, self.mail):
            with self.subTest(mapper=mapper), self.assertRaisesRegex(SystemExit, "для записи"):
                mapper["config"]["read.only"] = ["true"]
                self.check(full_name())
            mapper["config"]["read.only"] = ["false"]

    def test_full_name_needs_early_creation(self):
        first = mapping("firstName", "givenName")
        first["config"]["is.mandatory.in.ldap"] = ["true"]
        self.check(full_name(), first)
        first["config"]["attribute.force.default"] = ["false"]
        with self.assertRaisesRegex(SystemExit, "givenName"):
            self.check(full_name(), first)
        self.check(self.cn, first)

    def test_diagnostics_do_not_print_values(self):
        fixed = {
            "providerId": "hardcoded-ldap-attribute-mapper",
            "config": {"ldap.attribute.name": ["cn"], "ldap.attribute.value": ["private-value"]},
        }
        with self.assertRaisesRegex(SystemExit, "Несколько") as error:
            self.check(self.cn, fixed)
        self.assertNotIn("private-value", self.output.getvalue() + str(error.exception))

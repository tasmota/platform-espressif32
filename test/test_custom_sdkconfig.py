import ast
import contextlib
import hashlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    from esp_kconfiglib import Kconfig
except ImportError:
    Kconfig = None


BUILDER_FILE = Path(__file__).resolve().parents[1] / "builder" / "frameworks" / "espidf.py"


class ArduinoEnvironment:
    def subst(self, value):
        return "arduino"


class CustomSdkconfigTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tree = ast.parse(BUILDER_FILE.read_text(encoding="utf-8"))
        cls.functions = {
            node.name: node for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef)
            and node.name in ("extract_flag_name", "write_sdkconfig_file")
        }

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.template_dir = self.directory / "template"
        self.template_dir.mkdir()
        self.template = self.template_dir / "sdkconfig"
        self.output = self.directory / "sdkconfig.defaults"
        self.namespace = {
            "env": ArduinoEnvironment(),
            "Path": Path,
            "os": os,
            "sys": sys,
            "arduino_mem_var": self.template_dir,
            "PROJECT_DIR": str(self.directory),
            "mcu": "esp32s3",
            "board": {},
            "board_memory_fingerprint": lambda env, board: "board",
            "get_MD5_hash": lambda value: hashlib.md5(value.encode()).hexdigest()[:16],
        }
        for name in ("extract_flag_name", "write_sdkconfig_file"):
            module = ast.Module(body=[self.functions[name]], type_ignores=[])
            exec(compile(module, str(BUILDER_FILE), "exec"), self.namespace)

    def merge(self, template, flags):
        self.template.write_text(template, encoding="utf-8")
        original_flags = list(flags)
        with contextlib.redirect_stdout(io.StringIO()):
            self.namespace["write_sdkconfig_file"](flags, "checksum input")
        self.assertEqual(flags, original_flags)
        self.assertEqual(self.template.read_text(encoding="utf-8"), template)
        return self.output.read_text(encoding="utf-8")

    def test_removes_all_matching_template_assignments_and_their_markers(self):
        result = self.merge(
            "# default:\n# CONFIG_FEATURE is not set\n"
            "# default:\n# comment\nCONFIG_FEATURE=n\n"
            "# default:\nCONFIG_UNRELATED=y\n",
            ["CONFIG_FEATURE=y"],
        )
        self.assertEqual(result.count("CONFIG_FEATURE"), 1)
        self.assertIn("# comment\n# default:\nCONFIG_UNRELATED=y\n", result)
        self.assertTrue(result.endswith("CONFIG_FEATURE=y\n"))

    def test_overrides_are_after_deprecated_block_and_keep_order(self):
        result = self.merge(
            "# CONFIG_NEW is not set\n"
            "# Deprecated options for backward compatibility\n"
            "# CONFIG_OLD is not set\n"
            "# End of deprecated options\n",
            ["CONFIG_NEW=n", "CONFIG_OLD=y", "CONFIG_NEW=y"],
        )
        self.assertTrue(result.endswith(
            "# End of deprecated options\n"
            "CONFIG_OLD=y\nCONFIG_NEW=y\n"
        ))

    def test_only_last_exact_assignment_is_retained_in_order(self):
        result = self.merge(
            "# CONFIG_NEW is not set\n",
            ["CONFIG_NEW=y", "# comment", "CONFIG_OLD=y", "# CONFIG_NEW is not set",
             "CONFIG_OTHER=1", "CONFIG_OLD=n", "CONFIG_OTHER=2"],
        )
        self.assertTrue(result.endswith(
            "# comment\n# CONFIG_NEW is not set\nCONFIG_OLD=n\nCONFIG_OTHER=2\n"
        ))
        self.assertNotIn("CONFIG_NEW=y", result)
        self.assertNotIn("CONFIG_OLD=y", result)
        self.assertNotIn("CONFIG_OTHER=1", result)

    def test_custom_comments_are_preserved_but_default_markers_are_removed(self):
        result = self.merge(
            "CONFIG_OTHER=y\n# default:\n",
            ["# user comment", "# default:", "CONFIG_NEW='value'"],
        )
        self.assertTrue(result.endswith("CONFIG_OTHER=y\n# user comment\nCONFIG_NEW=value\n"))

    def test_missing_final_newline_is_added(self):
        result = self.merge("CONFIG_OTHER=y", ["CONFIG_NEW=y"])
        self.assertTrue(result.endswith("CONFIG_OTHER=y\nCONFIG_NEW=y\n"))

    def test_unrelated_trailing_marker_is_preserved_without_custom_flags(self):
        result = self.merge("CONFIG_OTHER=y\n# default:\n", ["# comment"])
        self.assertIn("CONFIG_OTHER=y\n# default:\n# comment\n", result)

    @unittest.skipIf(Kconfig is None, "esp-idf-kconfig is not installed")
    def check_kconfig(self, template, flags, expected, policy="sdkconfig"):
        self.merge(template, flags)
        kconfig_file = self.directory / "Kconfig"
        kconfig_file.write_text(
            'mainmenu "Test"\n'
            'config NEW\n    bool "Feature"\n    default n\n',
            encoding="utf-8",
        )
        renames = self.directory / "sdkconfig.rename"
        renames.write_text("CONFIG_OLD CONFIG_NEW\nCONFIG_INVERTED !CONFIG_NEW\n", encoding="utf-8")
        with patch.dict(os.environ, {"KCONFIG_DEFAULTS_POLICY": policy}):
            config = Kconfig(str(kconfig_file), warn=False)
            config.load_rename_files([str(renames)])
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                config.load_config(str(self.output), replace=False)
            self.assertEqual(config.syms["NEW"].str_value, expected)

    def test_kconfig_identical_duplicates(self):
        self.check_kconfig("# CONFIG_NEW is not set\n# CONFIG_NEW is not set\n", ["CONFIG_NEW=y"], "y")

    def test_kconfig_legacy_override_in_deprecated_block(self):
        self.check_kconfig(
            "# CONFIG_NEW is not set\n# Deprecated options for backward compatibility\n"
            "# CONFIG_OLD is not set\n# End of deprecated options\n",
            ["CONFIG_OLD=y"], "y",
        )

    def test_kconfig_new_override_after_legacy_assignment(self):
        self.check_kconfig("# CONFIG_OLD is not set\n", ["CONFIG_NEW=y"], "y")

    def test_kconfig_alias_override_precedence(self):
        self.check_kconfig("", ["CONFIG_OLD=y", "# CONFIG_NEW is not set"], "n")
        self.check_kconfig("", ["# CONFIG_NEW is not set", "CONFIG_OLD=y"], "y")
        self.check_kconfig("", ["CONFIG_NEW=y", "CONFIG_OLD=y", "# CONFIG_NEW is not set"], "n")
        self.check_kconfig("", ["CONFIG_OLD=y", "# CONFIG_NEW is not set", "CONFIG_OLD=y"], "y")

    def test_kconfig_inverted_alias(self):
        self.check_kconfig("CONFIG_NEW=y\n", ["CONFIG_INVERTED=y"], "n")
        self.check_kconfig("# CONFIG_NEW is not set\n", ["# CONFIG_INVERTED is not set"], "y")

    def test_kconfig_custom_value_is_not_a_default(self):
        self.check_kconfig("# default:\n# CONFIG_NEW is not set\n", ["CONFIG_NEW=y"], "y", policy="kconfig")

    @unittest.skipIf(Kconfig is None, "esp-idf-kconfig is not installed")
    def test_kconfgen_generates_config_with_legacy_override(self):
        self.merge(
            "# default:\n# CONFIG_NEW is not set\n"
            "# Deprecated options for backward compatibility\n"
            "# CONFIG_OLD is not set\n# End of deprecated options\n",
            ["CONFIG_OLD=y"],
        )
        kconfig_file = self.directory / "Kconfig"
        kconfig_file.write_text(
            'mainmenu "Test"\nconfig NEW\n    bool "Feature"\n    default n\n',
            encoding="utf-8",
        )
        renames = self.directory / "sdkconfig.rename"
        renames.write_text("CONFIG_OLD CONFIG_NEW\n", encoding="utf-8")
        generated = self.directory / "sdkconfig.generated"
        environment = dict(os.environ, KCONFIG_DEFAULTS_POLICY="kconfig", KCONFIG_REPORT_VERBOSITY="quiet")
        result = subprocess.run(
            [sys.executable, "-m", "kconfgen", "--kconfig", str(kconfig_file),
             "--sdkconfig-rename", str(renames), "--defaults", str(self.output),
             "--output", "config", str(generated)],
            env=environment, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("CONFIG_NEW=y\n", generated.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()

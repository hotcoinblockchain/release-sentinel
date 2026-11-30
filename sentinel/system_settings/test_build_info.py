import json
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import SimpleTestCase

from sentinel import build_info


class BuildInformationTests(SimpleTestCase):
    commit = "a" * 40

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.package = self.root / "sentinel"
        self.package.mkdir()
        patcher = patch.object(build_info, "__file__", str(self.package / "build_info.py"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_installed_artifact_uses_embedded_values_without_querying_git(self):
        moment = datetime(2026, 11, 25, 15, 54, tzinfo=UTC)
        (self.package / build_info.BUILD_INFO_FILENAME).write_text(json.dumps({
            "version": "1.2.3", "commit": self.commit, "built_at": moment.isoformat(), "dirty": True,
        }))
        with patch.object(build_info, "checkout_revision") as git:
            self.assertEqual(build_info.get_build_info(), build_info.BuildInfo("1.2.3", self.commit, moment, True, True))
        git.assert_not_called()

    def test_source_checkout_uses_project_version_and_leaves_build_time_empty(self):
        (self.root / "pyproject.toml").write_text('[project]\nname = "release-sentinel"\nversion = "1.2.3"\n')
        with patch.object(build_info, "checkout_revision", return_value=(self.commit, False)) as git:
            self.assertEqual(build_info.get_build_info(), build_info.BuildInfo("1.2.3", self.commit, dirty=False))
        git.assert_called_once_with(self.root)

    def test_older_installed_distribution_exposes_available_version(self):
        with patch.object(build_info, "version", return_value="0.0.1"):
            self.assertEqual(build_info.get_build_info(), build_info.BuildInfo("0.0.1", packaged=True))

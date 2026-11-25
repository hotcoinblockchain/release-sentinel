import io
import tarfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.check_dist import ValidationError, main, validate_dist


class DistributionValidationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.dist = root / "dist"
        self.dist.mkdir()
        self.project_file = root / "pyproject.toml"
        self.project_file.write_text('[project]\nname = "release-sentinel"\n', encoding="utf-8")
        self.wheel = self.dist / "release_sentinel-1.2.3-py3-none-any.whl"
        self.sdist = self.dist / "release_sentinel-1.2.3.tar.gz"

    def write_distributions(self, version, *, sdist_version=None, wheel_name="release_sentinel", extra_member=None):
        def metadata(name, current_version):
            return f"Metadata-Version: 2.4\nName: {name}\nVersion: {current_version}\n".encode()

        with zipfile.ZipFile(self.wheel, "w") as wheel:
            wheel.writestr("release_sentinel-1.2.3.dist-info/METADATA", metadata(wheel_name, version))
        with tarfile.open(self.sdist, "w:gz") as sdist:
            members = {
                "release_sentinel-1.2.3/PKG-INFO": metadata("Release-Sentinel", sdist_version or version),
                "release_sentinel-1.2.3/release_sentinel.egg-info/PKG-INFO": b"ignored nested metadata",
            }
            if extra_member:
                members[f"release_sentinel-1.2.3/{extra_member}"] = b"sample"
            for path, content in members.items():
                info = tarfile.TarInfo(path)
                info.size = len(content)
                sdist.addfile(info, io.BytesIO(content))

    def validate(self, event="push", ref_type="tag", ref_name="v1.2.3"):
        return validate_dist(self.dist, self.project_file, event, ref_type, ref_name)

    def test_valid_release_tag_and_job_outputs(self):
        self.write_distributions("1.2.3")
        github_output = self.project_file.with_name("github_output")
        with redirect_stdout(io.StringIO()):
            result = main([
                "--dist-dir", str(self.dist), "--project-file", str(self.project_file),
                "--event", "push", "--ref-type", "tag", "--ref-name", "v1.2.3",
                "--github-output", str(github_output),
            ])
        self.assertEqual(result, 0)
        self.assertEqual(github_output.read_text(encoding="utf-8"), "name=release-sentinel\nversion=1.2.3\n")

    def test_push_requires_strict_three_component_tag(self):
        self.write_distributions("1.2.3")
        for ref_type, ref_name in [
            ("branch", "v1.2.3"), ("tag", "v01.2.3"), ("tag", "v1.2.3rc1"),
            ("tag", "v1.2.3-extra"), ("tag", "v1.2"), ("tag", "v1.2.3.0"),
        ]:
            with self.subTest(ref_type=ref_type, ref_name=ref_name):
                with self.assertRaisesRegex(ValidationError, "exact format"):
                    self.validate(ref_type=ref_type, ref_name=ref_name)

    def test_release_tag_checks_exact_version_on_push_and_dispatch(self):
        self.write_distributions("1.2")
        for event in ("push", "workflow_dispatch"):
            with self.subTest(event=event):
                with self.assertRaisesRegex(ValidationError, "match the tag version exactly"):
                    self.validate(event=event, ref_name="v1.2.0")

    def test_dispatch_allows_public_pep440_versions_without_a_strict_release_tag(self):
        self.write_distributions("1.2.3rc1")
        for ref_type, ref_name in (("branch", "v1.2.3"), ("tag", "candidate")):
            with self.subTest(ref_type=ref_type, ref_name=ref_name):
                self.assertEqual(self.validate("workflow_dispatch", ref_type, ref_name), ("release-sentinel", "1.2.3rc1"))
        self.write_distributions("1.2.3+local")
        with self.assertRaisesRegex(ValidationError, "local PEP 440 version"):
            self.validate("workflow_dispatch", "branch", "main")

    def test_actual_archive_metadata_checks_project_name_and_exact_version(self):
        self.write_distributions("1.2.3", wheel_name="different-package")
        with self.assertRaisesRegex(ValidationError, "match project.name"):
            self.validate()
        self.write_distributions("1.2", sdist_version="1.2.0")
        with self.assertRaisesRegex(ValidationError, "Version strings must match exactly"):
            self.validate("workflow_dispatch", "branch", "main")

    def test_rejects_unexpected_artifacts_and_runtime_or_sensitive_members(self):
        self.write_distributions("1.2.3")
        extra = self.dist / "unknown.tar.gz"
        extra.touch()
        with self.assertRaisesRegex(ValidationError, "exactly one wheel"):
            self.validate()
        extra.unlink()
        for member in ("db.sqlite3-wal", ".env.production", "worker.log.1", "secrets/private.pem"):
            with self.subTest(member=member):
                self.write_distributions("1.2.3", extra_member=member)
                with self.assertRaisesRegex(ValidationError, "runtime or credential file"):
                    self.validate()


if __name__ == "__main__":
    unittest.main()

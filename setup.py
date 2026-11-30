import json
import os
from datetime import UTC, datetime
from pathlib import Path
from runpy import run_path

from setuptools import setup
from setuptools.command.build_py import build_py
from setuptools.command.sdist import sdist
from setuptools.errors import OptionError


ROOT = Path(__file__).resolve().parent
PACKAGE = ROOT / "sentinel"
# The source tree is not necessarily on sys.path in a PEP 517 build subprocess.
build_info = run_path(str(PACKAGE / "build_info.py"))
BUILD_INFO_FILENAME = build_info["BUILD_INFO_FILENAME"]


def write_build_info(distribution, directory):
    version = distribution.get_version()
    commit, dirty = build_info["checkout_revision"](ROOT)
    if commit is None and not (ROOT / ".git").exists():
        inherited = build_info["_embedded_build_info"](PACKAGE)
        if inherited is not None and inherited.version == version:
            commit, dirty = inherited.commit, inherited.dirty

    epoch = os.environ.get("SOURCE_DATE_EPOCH")
    try:
        built_at = datetime.now(UTC) if epoch is None else datetime.fromtimestamp(int(epoch), UTC)
    except (ValueError, OverflowError, OSError):
        raise OptionError("SOURCE_DATE_EPOCH must be a valid Unix timestamp") from None
    data = {"version": version, "commit": commit, "built_at": built_at.isoformat(timespec="seconds"), "dirty": dirty}

    output = Path(directory) / "sentinel" / BUILD_INFO_FILENAME
    output.parent.mkdir(parents=True, exist_ok=True)
    # A release-tree file copied by sdist may be hard-linked to its source.
    output.unlink(missing_ok=True)
    output.write_text(json.dumps(data, sort_keys=True) + "\n", encoding="utf-8")


class BuildWithInfo(build_py):
    def run(self):
        super().run()
        if not self.editable_mode:
            write_build_info(self.distribution, self.build_lib)

    def get_outputs(self, include_bytecode=True):
        outputs = super().get_outputs(include_bytecode)
        metadata = str(Path(self.build_lib) / "sentinel" / BUILD_INFO_FILENAME)
        if not self.editable_mode and metadata not in outputs:
            outputs.append(metadata)
        return outputs


class SdistWithInfo(sdist):
    def make_release_tree(self, base_dir, files):
        super().make_release_tree(base_dir, files)
        write_build_info(self.distribution, base_dir)


setup(cmdclass={"build_py": BuildWithInfo, "sdist": SdistWithInfo})

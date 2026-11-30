"""Smoke-test an installed Release Sentinel wheel outside the repository."""

import argparse
import os
import secrets
import subprocess
import venv
from pathlib import Path
from tempfile import TemporaryDirectory


INSTALLED_CHECK = """
import sys
from importlib.metadata import distribution
from pathlib import Path

import sentinel
from django.conf import settings
from django.core.management import get_commands, load_command_class
from django.template.loader import get_template
from sentinel.wsgi import application

prefix = Path(sys.prefix).resolve()
if not Path(sentinel.__file__).resolve().is_relative_to(prefix):
    raise SystemExit('Release Sentinel was not imported from the installed venv')
installed = distribution('release-sentinel')
commands = [(entry.name, entry.value) for entry in installed.entry_points if entry.group == 'console_scripts']
if commands != [('release-sentinel', 'sentinel.cli:main')]:
    raise SystemExit(f'Unexpected Release Sentinel console commands: {commands}')
if not callable(application):
    raise SystemExit('Installed WSGI application is not callable')
for name in ('check_monitor', 'init_roles', 'monitor_worker'):
    app = get_commands().get(name)
    if app != 'sentinel.monitoring':
        raise SystemExit(f'Missing Release Sentinel management command: {name}')
    load_command_class(app, name)
for name in (
    'monitoring/overview.html',
    'admin/monitoring/monitortask/change_list.html',
    'admin/monitoring/monitortask/import_config.html',
):
    origin = get_template(name).origin
    if not Path(origin.name).resolve().is_relative_to(prefix):
        raise SystemExit(f'Template was not loaded from the installed venv: {name}')

run_directory = Path.cwd().resolve()
database = settings.DATABASES['default']
if (
    database['ENGINE'] != 'django.db.backends.sqlite3'
    or Path(database['NAME']).resolve() != run_directory / 'smoke.sqlite3'
):
    raise SystemExit('Wheel smoke check requires the temporary SQLite database')
if not Path(settings.STATIC_ROOT).resolve().is_relative_to(run_directory):
    raise SystemExit('Wheel smoke check requires a temporary static output directory')
print(installed.version)
"""

STATIC_CHECK = """
import os
from pathlib import Path

from django.conf import settings

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'sentinel.settings')
if not (Path(settings.STATIC_ROOT) / 'admin/css/base.css').is_file():
    raise SystemExit('Django admin CSS was not collected')
"""


def verify(wheel: Path) -> None:
    with TemporaryDirectory(prefix="release-sentinel-wheel-") as temporary:
        root = Path(temporary).resolve()
        if root.is_relative_to(Path(__file__).resolve().parents[1]):
            raise SystemExit("Set TMPDIR to a location outside the checkout and retry.")
        run_directory = root / "run"
        run_directory.mkdir()
        venv_directory = root / "venv"
        venv.EnvBuilder(with_pip=True).create(venv_directory)
        python = venv_directory / "bin" / "python"
        cli = python.with_name("release-sentinel")

        env = {
            key: value for key, value in os.environ.items()
            if not key.startswith(("SENTINEL_", "PYTHON")) and key != "DJANGO_SETTINGS_MODULE"
        }
        env.update(
            SENTINEL_DB_PATH=str(run_directory / "smoke.sqlite3"),
            SENTINEL_DEBUG="0",
            SENTINEL_SECRET_KEY=secrets.token_urlsafe(48),
        )

        def run(program, *args, stdout=None):
            return subprocess.run(
                [str(program), *args], cwd=run_directory, env=env, check=True, text=True, stdout=stdout,
            )

        print(f"Installing {wheel.name} in an isolated venv", flush=True)
        run(python, "-I", "-m", "pip", "--disable-pip-version-check", "install", "--no-input", str(wheel))
        run(python, "-I", "-m", "pip", "check")
        expected_version = run(python, "-I", "-c", INSTALLED_CHECK, stdout=subprocess.PIPE).stdout.strip()
        cli_version = run(cli, "--version", stdout=subprocess.PIPE).stdout.strip()
        if cli_version != expected_version:
            raise SystemExit(f"Installed CLI version {cli_version!r} does not match {expected_version!r}")
        run(cli, "check")
        run(cli, "migrate", "--noinput")
        run(cli, "migrate", "--check")
        run(cli, "init_roles")
        run(cli, "collectstatic", "--noinput", "--verbosity", "0")
        run(cli, "monitor_worker", "--help", stdout=subprocess.DEVNULL)
        run(python, "-I", "-c", STATIC_CHECK)
        print(f"Installed-wheel smoke check passed for {wheel.name}.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist-dir", type=Path, required=True, help="Directory containing one Release Sentinel wheel")
    directory = parser.parse_args().dist_dir.resolve()
    wheels = sorted(path for path in directory.glob("*.whl") if path.is_file())
    if len(wheels) != 1:
        parser.error(f"expected exactly one wheel in {directory}, found {len(wheels)}")
    try:
        verify(wheels[0])
    except subprocess.CalledProcessError as error:
        raise SystemExit(error.returncode) from None


if __name__ == "__main__":
    main()

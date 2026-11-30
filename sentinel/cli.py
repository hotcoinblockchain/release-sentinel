import os
import sys

from django.core.management import execute_from_command_line

from .build_info import get_build_info


def main():
    if sys.argv[1:] == ["--version"]:
        print(get_build_info().version or "unknown")
        return

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "sentinel.settings")
    execute_from_command_line()

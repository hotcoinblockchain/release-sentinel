from django.contrib.auth.models import Group, Permission
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from ...roles import GROUP_PERMISSIONS


class Command(BaseCommand):
    help = "Initialize the Release Sentinel operator and read-only Django groups."

    @transaction.atomic
    def handle(self, *args, **options):
        required = {name for names in GROUP_PERMISSIONS.values() for name in names}
        permissions = {
            permission.codename: permission
            for permission in Permission.objects.filter(content_type__app_label="monitoring", codename__in=required)
        }
        missing = required - permissions.keys()
        if missing:
            raise CommandError("Run migrate before initializing roles. Missing permissions: " + ", ".join(sorted(missing)))

        for name, codenames in GROUP_PERMISSIONS.items():
            group, _ = Group.objects.get_or_create(name=name)
            group.permissions.add(*(permissions[codename] for codename in codenames))
            self.stdout.write(f"已初始化角色组 {name}")

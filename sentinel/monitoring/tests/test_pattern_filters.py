from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase

from ..admin import MonitorTaskForm
from ..checking import check_task, eligible_records
from ..configuration import detection_scope, save_task_configuration
from ..docker_source import scan_tags
from ..models import MonitorTask, UpdateEvent
from ..package_sources import _collection, _source_record
from ..pattern_filters import serialize_patterns
from ..registry_config import normalize_registry_rules
from ..task_config_io import apply_task_configs, export_task_configs
from ..web_versions import extract_versions
from .test_checking import release


FILTERS = {"include": ["v*", "stable-?"], "exclude": ["*-rc*", "*-beta*"]}
TAGS = ["v1", "v1-rc1", "stable-2", "v2-beta", "V3", "stable-22", "v4-RC"]
EXPECTED = ["v1", "stable-2", "v4-RC"]


class GlobTests(SimpleTestCase):
    def test_textarea_and_legacy_representation(self):
        field = MonitorTaskForm.base_fields["release_exclude"]
        self.assertEqual(field.clean(" *-rc*\r\n\n*-beta*  "), FILTERS["exclude"])
        self.assertEqual(field.prepare_value(FILTERS["exclude"]), "*-rc*\n*-beta*")
        self.assertEqual(field.clean("  "), "")
        self.assertEqual(field.clean([]), "")
        self.assertEqual(field.clean(["v*"]), "v*")
        self.assertEqual(field.clean("v1,v2"), "v1,v2")
        self.assertEqual(field.clean(["x" * 255] * 20), ["x" * 255] * 20)
        with self.assertRaises(ValidationError):
            field.clean("x\n" * 21)
        for invalid in (True, {}, [None], [""], [" "], ["a\nb"], ["\x00"], ["x" * 256], ["x"] * 21):
            with self.subTest(value=invalid), self.assertRaises(ValueError):
                serialize_patterns(invalid)

    def test_releases_and_tags(self):
        rows = [dict(release(i, tag), name=tag) for i, tag in enumerate(TAGS, 1)]
        for source in ("github", "gitlab", "git"):
            for kind in ("release", "tag"):
                if source == "git" and kind == "release":
                    continue
                item = SimpleNamespace(kind=kind, task=SimpleNamespace(source=source), rules=FILTERS)
                with self.subTest(source=source, kind=kind):
                    self.assertEqual([row["tag"] for _, row in eligible_records(item, rows)], EXPECTED)

    def test_registry_collectors(self):
        with patch("sentinel.monitoring.docker_source.tag_page", return_value=({"tags": TAGS, "next": None}, False)):
            result = scan_tags(None, None, "library/fixture", FILTERS)
        self.assertEqual([row["value"] for row in result["records"]], EXPECTED)
        rows = [_source_record(tag, "https://example.test/") for tag in TAGS]
        for source in ("pypi", "npm", "maven"):
            rules = normalize_registry_rules(source, FILTERS)
            result = _collection({"items": rows, "received": len(rows), "excluded": {}}, True, rules)
            self.assertEqual([row["value"] for row in result["records"]], EXPECTED)
            self.assertEqual(result["excluded"], {"name_filter": len(TAGS) - len(EXPECTED)})

    def test_directory_and_web(self):
        url = "https://example.test/downloads/"
        rules = {**FILTERS, "strategy": "all", "pattern": r"(?P<version>[A-Za-z0-9-]+)"}
        found = extract_versions(" ".join(TAGS), url, "web", rules)
        self.assertCountEqual([row["version"] for row in found["versions"]], EXPECTED)
        html = "".join(f'<a href="{tag}.zip">file</a>' for tag in TAGS)
        rules.update(entry_include=["*.zip", "*.tar"], entry_exclude=["stable-*", "*-RC.zip"],
                     pattern=r"^(?P<version>.+)\.zip$")
        found = extract_versions(html, url, "directory", rules)
        self.assertEqual([row["version"] for row in found["versions"]], ["v1"])

    def test_equivalent_scopes(self):
        for source, kind in (("github", "release"), ("gitlab", "tag"), ("web", "version"),
                             ("directory", "version"), ("docker", "version"), ("npm", "version")):
            self.assertEqual(detection_scope(source, kind, {"include": "v*", "exclude": ""}),
                             detection_scope(source, kind, {"include": ["v*", "v*"], "exclude": []}))


class GlobTaskTests(TestCase):
    def test_reordered_or_duplicated_globs_preserve_next_release(self):
        task = MonitorTask(name="Example", owner="o", repo="r", notify_on_first_check=False)
        save_task_configuration(task, {"release": FILTERS})
        collector = Mock()
        collector.scan.return_value = [release(1, "v1")]
        check_task(task.pk, collector)
        task.refresh_from_db()
        original = task.detections.get()
        changed = {**FILTERS, "exclude": ["*-beta*", "*-rc*", "*-rc*"]}
        save_task_configuration(task, {"release": changed})
        current = task.detections.get()
        self.assertEqual(current.generation, original.generation)
        self.assertEqual(current.initialized_at, original.initialized_at)
        collector.scan.return_value = [release(2, "v2"), release(3, "v3-rc1"), release(4, "v4-beta")]
        check_task(task.pk, collector)
        self.assertEqual(list(UpdateEvent.objects.values_list("new_value", flat=True)), ["v2"])
        save_task_configuration(task, {"release": {"exclude": ["*-dev*", "*-rc*"]}})
        self.assertIsNone(task.detections.get().initialized_at)

    def test_json_roundtrip(self):
        task = MonitorTask(name="Example", owner="o", repo="r")
        save_task_configuration(task, {"release": FILTERS, "tag": FILTERS})
        raw = export_task_configs(MonitorTask.objects.all())
        task.delete()
        self.assertEqual(apply_task_configs(raw, MonitorTaskForm), 1)
        for item in MonitorTask.objects.get().detections.all():
            for key, patterns in FILTERS.items():
                self.assertEqual(item.rules[key], patterns)

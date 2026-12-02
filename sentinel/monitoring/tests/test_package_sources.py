import httpx
from cryptography.fernet import Fernet
from django.test import SimpleTestCase, TestCase, override_settings

from ..credentials import encrypt_secret
from ..models import Detection, MonitorTask, RequestCache
from ..package_sources import (
    MAVEN_ACCEPT, NPM_ACCEPT, PYPI_ACCEPT, MavenCentralClient, NpmClient, PyPIClient, newest_package_version_key,
)
from ..source_errors import SourceError


class PyPIClientTests(TestCase):
    def test_simple_index_groups_files_and_handles_yanked_prerelease_and_missing_files(self):
        task = MonitorTask(registry_target="Acme...Cli")
        detection = Detection(kind=Detection.Kind.VERSION, rules={})
        requests = []
        metadata = {
            "name": "Acme_Cli",
            "versions": ["1.0.0", "1.0", "2.0rc1", "3.0.dev1", "4.0", "5.0", "6.0", "old-version"],
            "files": [
                {"filename": "acme_cli-1.0.0-cp310-cp310-win_amd64.whl", "requires-python": "<3.11"},
                {"filename": "acme_cli-1.0.tar.gz", "yanked": "Only this file was yanked"},
                {"filename": "acme_cli-2.0rc1.tar.gz"},
                {"filename": "acme_cli-3.0.dev1-py3-none-any.whl"},
                {"filename": "acme_cli-4.0.tar.gz", "yanked": ""},
                {"filename": "acme_cli-6.0.zip", "yanked": True},
                {"filename": "acme_cli-6.0-py3-none-any.whl", "yanked": False},
                {"filename": "acme-archive-older.egg"},
            ],
        }

        def respond(request):
            requests.append(request)
            etag = '"pypi-v1"' if len(metadata["files"]) == 8 else '"pypi-v2"'
            if request.headers.get("If-None-Match") == etag:
                return httpx.Response(304)
            return httpx.Response(200, json=metadata, headers={"ETag": etag})

        with httpx.Client(transport=httpx.MockTransport(respond)) as http:
            client = PyPIClient(http)
            first = client.scan(task, detection)
            self.assertEqual(first["mode"], "new")
            self.assertTrue(first["complete"])
            self.assertFalse(first["cached"])
            self.assertEqual({row["key"] for row in first["records"]}, {"1", "6"})
            self.assertEqual(newest_package_version_key("pypi", first), "6")
            self.assertTrue(all(row["upstream_at"] is None for row in first["records"]))
            self.assertEqual(first["excluded"], {
                "invalid_version": 1, "unrecognized_file": 1, "prerelease": 2, "yanked": 1, "no_files": 1,
            })

            detection.rules = {"include_prereleases": True, "include_yanked": True}
            cached = PyPIClient(http).scan(task, detection)
            self.assertTrue(cached["cached"])
            self.assertEqual({row["key"] for row in cached["records"]}, {"1", "2rc1", "3.dev1", "4", "6"})

            metadata["files"].append({"filename": "acme_cli-1.0.0-cp312-cp312-macosx_12_0_arm64.whl"})
            preview = PyPIClient(http).scan(task, Detection(rules={}), preview=True)
        self.assertEqual(preview["records"], first["records"])
        self.assertFalse(preview["cached"])
        self.assertEqual(RequestCache.objects.get().etag, '"pypi-v1"')
        self.assertEqual([(request.method, str(request.url)) for request in requests], [("GET", "https://pypi.org/simple/acme-cli/")] * 3)
        self.assertTrue(all(request.headers["Accept"] == PYPI_ACCEPT for request in requests))

    def test_no_files_can_filter_to_empty_but_unrecognizable_files_report_parse_failure(self):
        task = MonitorTask(registry_target="widget")
        detection = Detection(rules={})
        replies = [
            {"versions": ["1.0.0"], "files": []},
            {"versions": ["1.0.0"], "files": [{"filename": "widget-1.0.0.win32.exe"}]},
        ]
        with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=replies.pop(0)))) as http:
            client = PyPIClient(http)
            result = client.scan(task, detection)
            self.assertEqual(result["records"], [])
            self.assertEqual(result["excluded"], {"no_files": 1})
            with self.assertRaises(SourceError) as captured:
                client.scan(task, detection, preview=True)
        self.assertEqual(captured.exception.category, "parse")
        self.assertEqual(captured.exception.preview["excluded"], {"unrecognized_file": 1})


@override_settings(CREDENTIAL_KEY=Fernet.generate_key())
class NpmClientTests(TestCase):
    def test_authenticated_scoped_metadata_preserves_prefix_and_filters_with_semver(self):
        task = MonitorTask(
            registry_target="@team/ui", registry_url="https://npm.example.test/hosted/pkg/",
            registry_auth="token", registry_token_encrypted=encrypt_secret("fixture-npm-token"),
        )
        detection = Detection(rules={})
        calls = []
        metadata = {
            "name": "@team/ui",
            "versions": {
                "1.0.0": {"deprecated": "Older maintenance branch"}, "2.0.0+build.7": {}, "2.0.1-next.0": {},
                "2.0.1-01": {}, "2.0.1rc1": {}, "not-a-version": {},
            },
            "time": {"1.0.0": "2025-01-02T03:04:05Z"},
        }

        def respond(request):
            calls.append(request)
            return httpx.Response(200, json=metadata)

        with httpx.Client(transport=httpx.MockTransport(respond)) as http:
            client = NpmClient(http)
            result = client.scan(task, detection, preview=True)
            self.assertEqual([row["value"] for row in result["records"]], ["1.0.0", "2.0.0+build.7"])
            self.assertEqual(result["records"][0]["upstream_at"], "2025-01-02T03:04:05+00:00")
            self.assertIsNone(result["records"][1]["upstream_at"])
            self.assertEqual(result["records"][0]["url"], "https://npm.example.test/hosted/pkg/@team%2Fui")
            self.assertEqual(result["excluded"], {"invalid_version": 3, "prerelease": 1})
            self.assertEqual(RequestCache.objects.count(), 0)
            detection.rules = {"include_prereleases": True, "include": "*next.*"}
            self.assertEqual([row["value"] for row in client.scan(task, detection)["records"]], ["2.0.1-next.0"])

        self.assertEqual([request.url.raw_path for request in calls], [b"/hosted/pkg/@team%2Fui"] * 2)
        self.assertTrue(all(request.headers["Authorization"] == "Bearer fixture-npm-token" for request in calls))
        self.assertTrue(all(request.headers["Accept"] == NPM_ACCEPT for request in calls))

    def test_dist_tag_reads_exact_pointer_including_prerelease_and_rejects_invalid_pointer(self):
        task = MonitorTask(registry_target="widget")
        detection = Detection(rules={"mode": "dist_tag", "tag": "next", "include": "should-not-filter"})
        tags = [{"next": "2.0.0-beta.1"}, {"next": "1.0.0"}, {"next": "2.0.0-beta.1"}, {"next": "3.0.0"}, {}]

        def respond(request):
            self.assertEqual(str(request.url), "https://registry.npmjs.org/widget")
            return httpx.Response(200, json={
                "versions": {"1.0.0": {}, "2.0.0-beta.1": {}, "4.0.0": {}}, "dist-tags": tags.pop(0),
            })

        with httpx.Client(transport=httpx.MockTransport(respond)) as http:
            client = NpmClient(http)
            pointers = [client.scan(task, detection) for _ in range(3)]
            for message in ("指向不存在", "缺少指定"):
                with self.assertRaisesRegex(SourceError, message):
                    client.scan(task, detection)
        self.assertTrue(all(item["mode"] == "dist_tag" for item in pointers))
        self.assertEqual([item["records"][0]["value"] for item in pointers], ["2.0.0-beta.1", "1.0.0", "2.0.0-beta.1"])
        self.assertEqual(pointers[0]["records"][0]["url"], "https://www.npmjs.com/package/widget/v/2.0.0-beta.1")

    def test_bearers_partition_validators_and_are_not_forwarded_through_redirects(self):
        primary = MonitorTask(registry_target="widget", registry_auth="token", registry_token_encrypted=encrypt_secret("first"))
        second = MonitorTask(registry_target="widget", registry_auth="token", registry_token_encrypted=encrypt_secret("second"))
        sequence = [("first", None, 200), ("second", None, 200), ("first", '"first"', 304), ("second", '"second"', 302)]

        def respond(request):
            self.assertEqual(request.url.host, "registry.npmjs.org")
            token, etag, status = sequence.pop(0)
            self.assertEqual(request.headers["Authorization"], f"Bearer {token}")
            self.assertEqual(request.headers.get("If-None-Match"), etag)
            if status == 302:
                return httpx.Response(302, headers={"Location": "https://untrusted.example.test/widget"})
            if status == 304:
                return httpx.Response(304)
            return httpx.Response(200, json={"versions": {"1.0.0": {}}}, headers={"ETag": f'"{token}"'})

        with httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=True) as http:
            client = NpmClient(http)
            detection = Detection(rules={})
            client.scan(primary, detection)
            client.scan(second, detection)
            self.assertTrue(client.scan(primary, detection)["cached"])
            with self.assertRaises(SourceError):
                client.scan(second, detection)
        self.assertEqual(sequence, [])

    def test_cache_validators_do_not_cross_proxy_bindings(self):
        task = MonitorTask(registry_target="widget", registry_url="https://registry.example.test/", proxy_id=1)
        detection = Detection(rules={})
        validators = []

        def respond(request):
            validators.append(request.headers.get("If-None-Match"))
            if validators[-1]:
                return httpx.Response(304)
            return httpx.Response(200, json={"versions": {"1.0.0": {}}}, headers={"ETag": f'"proxy-{len(validators)}"'})

        with httpx.Client(transport=httpx.MockTransport(respond)) as http:
            client = NpmClient(http)
            client.scan(task, detection)
            task.proxy_id = 2
            client.scan(task, detection)
            task.proxy_id = 1
            self.assertTrue(client.scan(task, detection)["cached"])
        self.assertEqual(validators, [None, None, '"proxy-1"'])


class MavenCentralClientTests(TestCase):
    def test_namespaced_artifact_metadata_preserves_case_and_reads_all_releases_without_time(self):
        task = MonitorTask(maven_group="org.Apache.commons", registry_target="Tools-v2")
        detection = Detection(rules={"exclude": "*-Beta"})
        requests = []
        values = ["3.1", "1.7-Final", "2.0-Beta", "2.0-SNAPSHOT", "9.0-20250102.030405-1"]
        changed = False

        def respond(request):
            requests.append(request)
            entries = "".join(f"<version>{value}</version>" for value in values)
            return httpx.Response(200, content=f"""<?xml version="1.0" encoding="UTF-8"?>
<metadata xmlns="http://maven.apache.org/METADATA/1.1.0">
  <groupId>org.Apache.commons</groupId><artifactId>Tools-v2</artifactId>
  <versioning><latest>999</latest><release>999</release>
    <lastUpdated>{'20250102030406' if changed else '20250102030405'}</lastUpdated>
    <versions>{entries}</versions>
  </versioning>
</metadata>""".encode())

        with httpx.Client(transport=httpx.MockTransport(respond)) as http:
            client = MavenCentralClient(http)
            first = client.scan(task, detection)
            self.assertEqual([row["value"] for row in first["records"]], ["3.1", "1.7-Final"])
            self.assertEqual(first["excluded"], {"snapshot": 2, "name_filter": 1})
            changed = True
            self.assertEqual(client.scan(task, detection)["records"], first["records"])
            values.append("1.2-hotfix")
            added = client.scan(task, detection)["records"][-1]
        self.assertEqual(added["key"], "1.2-hotfix")
        self.assertEqual(added["url"], "https://repo.maven.apache.org/maven2/org/Apache/commons/Tools-v2/1.2-hotfix/")
        self.assertIsNone(added["upstream_at"])
        self.assertEqual([str(request.url) for request in requests], [
            "https://repo.maven.apache.org/maven2/org/Apache/commons/Tools-v2/maven-metadata.xml",
        ] * 3)
        self.assertTrue(all(request.headers["Accept"] == MAVEN_ACCEPT for request in requests))

    def test_current_version_respects_metadata_filters_and_legacy_cache(self):
        task = MonitorTask(maven_group="org.example", registry_target="widget")
        detection = Detection(rules={})
        metadata = b"""<metadata><versioning><release>published-build</release><latest>1.7-Final</latest><versions>
            <version>published-build</version><version>1.7-Final</version><version>2.9-GA</version>
            <version>2.20-RELEASE</version><version>3.0-SNAPSHOT</version>
        </versions></versioning></metadata>"""

        def respond(request):
            if request.headers.get("If-None-Match") == '"artifact"':
                return httpx.Response(304)
            return httpx.Response(200, content=metadata, headers={"ETag": '"artifact"'})

        with httpx.Client(transport=httpx.MockTransport(respond)) as http:
            client = MavenCentralClient(http)
            result = client.scan(task, detection)
            self.assertEqual(newest_package_version_key("maven", result), "published-build")
            detection.rules = {"exclude": "published-*"}
            self.assertEqual(newest_package_version_key("maven", client.scan(task, detection)), "1.7-Final")
            detection.rules = {"include": "2.*"}
            self.assertEqual(newest_package_version_key("maven", client.scan(task, detection)), "2.20-RELEASE")

            cache = RequestCache.objects.get()
            RequestCache.objects.update(payload={k: v for k, v in cache.payload.items() if k not in ("release", "latest")})
            detection.rules = {}
            legacy = client.scan(task, detection)
            self.assertTrue(legacy["cached"])
            self.assertEqual(newest_package_version_key("maven", legacy), "2.20-RELEASE")

    def test_xml_doctype_rejected_in_utf8_and_utf16_and_missing_versions_is_failure(self):
        task = MonitorTask(maven_group="org.apache.commons", registry_target="commons-lang3")
        detection = Detection(rules={})
        invalid = '<!DOCTYPE metadata [<!ENTITY injected "1.0">]><metadata><versioning><versions><version>&injected;</version></versions></versioning></metadata>'
        for content in (invalid.encode(), invalid.encode("utf-16"), b"<metadata><versioning/></metadata>"):
            with self.subTest(size=len(content)):
                with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=content))) as http:
                    with self.assertRaises(SourceError) as outcome:
                        MavenCentralClient(http).scan(task, detection)
                self.assertEqual(outcome.exception.category, "parse")
        self.assertEqual(RequestCache.objects.count(), 0)


class NpmVersionSelectionTests(SimpleTestCase):
    def test_semver_uses_numeric_identifiers_and_disregards_build_metadata_precedence(self):
        for versions, selected in (
            (["2.1.0-beta.2", "2.1.0-beta.10", "2.1.0-beta.9+extra", "2.0.99"], "2.1.0-beta.10"),
            (["3.0.0-rc.10+x", "3.0.0+older", "3.0.0", "2.9.9"], "3.0.0"),
            (["3.0.0-9", "3.0.0-a", "3.0.0-a.1"], "3.0.0-a.1"),
        ):
            with self.subTest(versions=versions):
                records = [{"value": version, "key": version} for version in versions]
                self.assertEqual(newest_package_version_key("npm", {"records": records}), selected)

from django.test import SimpleTestCase, override_settings

from ..source_errors import SourceError
from ..web_versions import extract_versions, validate_version_rules


PAGE_PATTERN = r'Current version:\s*<a href="(?P<url>[^"]+)">(?P<version>v[0-9]+(?:\.[0-9]+)+)</a>'
FILE_PATTERN = r"^widget-(?P<version>[0-9]+(?:\.[0-9]+)+)-(?:linux-x86_64|macos-aarch64|win64)\.(?:zip|tar\.gz)$"
BITCOIN_PATTERN = r"^bitcoin-core-(?P<version>[0-9]+(?:\.[0-9]+)+(?:rc[0-9]+)?)$"


class WebVersionExtractionTests(SimpleTestCase):
    source = "https://example.test/releases/index.html"

    def extract(self, text, pattern, *, kind="web", url=None, **rules):
        return extract_versions(text, url or self.source, kind, {"pattern": pattern, **rules})

    def error(self, category, text, pattern, *, kind="web", **rules):
        with self.assertRaises(SourceError) as caught:
            self.extract(text, pattern, kind=kind, **rules)
        self.assertEqual(caught.exception.category, category)
        return caught.exception.preview

    def test_readme_page_example_and_optional_links(self):
        first = self.extract(
            'Current version: <a href="downloads/widget.zip">v1.10.0</a>',
            PAGE_PATTERN, strip_v=True,
        )
        self.assertEqual(first["strategy"], "single")
        self.assertEqual(first["versions"], [{
            "version": "1.10.0", "raw_versions": ["v1.10.0"],
            "links": ["https://example.test/releases/downloads/widget.zip"],
        }])
        self.assertEqual(first["samples"][0]["raw"], "v1.10.0")
        self.assertEqual([first["matches"], first["valid"], first["eligible"], first["merged"]], [1, 1, 1, 1])
        fallback = self.extract(
            '1.10.0 javascript:gone', r"(?P<version>\d+\.\d+\.\d+)(?:\s(?P<url>.+))?",
        )
        self.assertEqual(fallback["versions"][0]["version"], "1.10.0")
        self.assertEqual(fallback["versions"][0]["links"], [self.source])

    def test_readme_files_example_groups_platforms_and_keeps_query(self):
        directory = """
            <a href="../">Parent</a><a href="./?C=M&amp;O=D">Sort</a>
            <a href="index.html?C=N">Self</a><a href="#files">Anchor</a>
            <a href="javascript:widget-1.10.0-win64.zip">Script</a>
            <!-- <a href="widget-1.0.0-win64.zip">hidden</a> -->
            <A HREF='widget-1.10.0-linux-x86_64.tar.gz?download=1&amp;platform=linux#fragment'>Linux</A>
            <a href="https://cdn.example.test/%77idget-1.10.0-win64.zip">Windows</a>
            <a href="widget-1.10.0-win64.zip.asc">Signature</a>
        """
        result = self.extract(directory, FILE_PATTERN, kind="directory", entry_type="file")
        self.assertEqual(result["strategy"], "all")
        self.assertEqual(result["versions"], [{
            "version": "1.10.0", "raw_versions": ["1.10.0"], "links": [
                "https://cdn.example.test/%77idget-1.10.0-win64.zip",
                "https://example.test/releases/widget-1.10.0-linux-x86_64.tar.gz?download=1&platform=linux",
            ],
        }])
        self.assertEqual([result["matches"], result["valid"], result["eligible"], result["merged"]], [2, 2, 2, 1])
        reordered = self.extract(
            '<a href="https://cdn.example.test/%77idget-1.10.0-win64.zip">Windows</a>'
            '<a href="widget-1.10.0-linux-x86_64.tar.gz?download=1&amp;platform=linux">Linux</a>',
            FILE_PATTERN, kind="directory", entry_type="file",
        )
        self.assertEqual(result["versions"], reordered["versions"])

    def test_readme_bitcoin_example_and_entry_filters(self):
        result = self.extract(
            '<a href="bitcoin-core-30.2/">30.2</a><a href="bitcoin-core-31.0rc1/">31 RC</a>'
            '<a href="bitcoin-core-30.3">File that looks like a directory</a>',
            BITCOIN_PATTERN, kind="directory", url="https://bitcoincore.org/bin/", entry_type="directory",
            entry_include="bitcoin-core-*", exclude="*rc*",
        )
        self.assertEqual(result["versions"], [{
            "version": "30.2", "raw_versions": ["30.2"], "links": ["https://bitcoincore.org/bin/bitcoin-core-30.2/"],
        }])
        self.assertEqual([result["matches"], result["valid"], result["eligible"], result["merged"]], [3, 3, 1, 1])
        filtered = self.extract(
            '<a href="widget-1.0.zip">File</a>', r"^widget-(?P<version>[\d.]+)\.zip$",
            kind="directory", entry_exclude="*.zip",
        )
        self.assertEqual(filtered["versions"], [])
        self.assertEqual((filtered["valid"], filtered["eligible"]), (1, 0))

    def test_zero_invalid_and_filtered_have_distinct_results(self):
        pattern = r"version=(?P<version>[^;]*);"
        zero = self.error("parse", "login", pattern)
        self.assertEqual((zero["matches"], zero["valid"]), (0, 0))
        invalid = self.error("parse", "version= ;", pattern)
        self.assertEqual((invalid["matches"], invalid["valid"]), (1, 0))
        filtered = self.extract("version=2.0rc1;", pattern, exclude="*rc*")
        self.assertEqual([filtered["matches"], filtered["valid"], filtered["eligible"], filtered["merged"]], [1, 1, 0, 0])
        self.assertEqual(filtered["versions"], [])
        self.assertIn("无符合条件版本", filtered["reason"])

    def test_single_max_and_noncomparable_versions(self):
        pattern = r"release=(?P<version>[^;]+);"
        self.assertEqual(self.error("ambiguity", "release=1.9;release=1.10;", pattern)["merged"], 2)
        maximum = self.extract("release=1.9;release=1.10;", pattern, strategy="max")
        self.assertEqual([record["version"] for record in maximum["versions"]], ["1.10"])
        self.assertEqual(maximum["merged"], 2)
        self.assertEqual(self.error("ambiguity", "release=1.0;release=1.0.0;", pattern, strategy="max")["merged"], 2)
        versions = "release=1.0;release=1.0.0;release=1.0+vendor;release=1.0rc1;release=grapefruit;"
        all_versions = self.extract(versions, pattern, strategy="all")
        self.assertCountEqual(
            [record["version"] for record in all_versions["versions"]],
            ["1.0", "1.0.0", "1.0+vendor", "1.0rc1", "grapefruit"],
        )
        self.error("parse", versions, pattern, strategy="max")
        unique = self.extract("release= VV1.2 ;release= V1.2 ;", pattern, strategy="all", strip_v=True)
        self.assertCountEqual([record["version"] for record in unique["versions"]], ["V1.2", "1.2"])

    def test_rule_validation_rejects_missing_group_and_unknown_values(self):
        for pattern, strategy, kind, extras in (
            ("[", "single", "web", {}), (r"1\.0", "single", "web", {}),
            (r"(?P<version>.+)", "first", "web", {}),
            (r"(?P<version>.+)", "all", "directory", {"entry_type": "recursive"}),
        ):
            with self.subTest(pattern=pattern, strategy=strategy, kind=kind):
                with self.assertRaises(ValueError):
                    validate_version_rules(kind, {"pattern": pattern, "strategy": strategy, **extras})
        validate_version_rules("web", {"pattern": PAGE_PATTERN})
        validate_version_rules("directory", {"pattern": FILE_PATTERN, "entry_type": "file"})

    def test_preview_sample_limit_keeps_full_selection(self):
        result = self.extract(" ".join(f"v{n}" for n in range(10)), r"v(?P<version>\d+)", strategy="all")
        self.assertTrue(result["samples_truncated"])
        self.assertEqual(len(result["samples"]), 8)
        self.assertEqual(len(result["versions"]), 10)

    def test_match_candidate_and_capture_limits_fail_without_selected_values(self):
        with override_settings(WEB_MAX_MATCHES=1):
            exceeded = self.error("limit", "v1 v2", r"v(?P<version>\d+)", strategy="all")
            self.assertEqual((exceeded["matches"], exceeded["versions"]), (2, []))
        with override_settings(WEB_MAX_CANDIDATES=1):
            exceeded = self.error(
                "limit", '<a href="v1"></a><a href="other"></a>', r"v(?P<version>\d+)", kind="directory",
            )
            self.assertEqual((exceeded["valid"], exceeded["versions"]), (1, []))
        self.error("limit", "a" * 257, r"(?P<version>.+)")

    @override_settings(WEB_REGEX_TIMEOUT=0.03)
    def test_catastrophic_pattern_stops_with_real_timeout(self):
        result = self.error("timeout", "a" * 1000 + "!", r"^(?P<version>(?:a|aa)+)$")
        self.assertTrue(result["request_ok"])
        self.assertEqual(result["versions"], [])

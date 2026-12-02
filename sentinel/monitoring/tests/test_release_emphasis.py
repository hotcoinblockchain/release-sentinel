from unittest import TestCase

from ..release_emphasis import compile_release_emphasis, normalize_emphasis_keywords


class ReleaseEmphasisTests(TestCase):
    def setUp(self):
        self.classify = compile_release_emphasis({})

    def test_mandatory_mainnet_fork_gets_two_red_labels(self):
        self.assertEqual(
            self.classify("Mainnet HARD-FORK. Node operators MUST UPGRADE before block 123456. Breaking changes."),
            {"severity": "red", "labels": ["强制升级", "主网硬分叉"]},
        )

    def test_common_markdown_emphasis_and_reversed_mandatory_phrases(self):
        for notes in ("**Mandatory** upgrade", "**upgrade is mandatory**", "__Update__ is mandatory"):
            with self.subTest(notes=notes):
                self.assertEqual(self.classify(notes), {"severity": "red", "labels": ["强制升级"]})
        self.assertEqual(
            self.classify("__Mainnet__ hard **fork**. The **update is mandatory** before block 123456."),
            {"severity": "red", "labels": ["强制升级", "主网硬分叉"]},
        )

    def test_planned_and_testnet_only_forks_remain_orange(self):
        for notes in (
            "A Mainnet HARDFORK is planned at activation height 123456.",
            "Testnet only: this is a mandatory upgrade for the hard fork at block 123456.",
            "# Testnet only\n\nThis is a mandatory upgrade for the hard fork at block 123456.",
            "仅限测试网，此次硬分叉必须升级。",
        ):
            with self.subTest(notes=notes):
                self.assertEqual(self.classify(notes), {"severity": "orange", "labels": ["网络升级"]})

    def test_negative_clauses_do_not_promote_or_suppress_unrelated_matches(self):
        self.assertEqual(
            self.classify("This is not a mandatory upgrade. No hard fork required. 修复漏洞，兼容性变更。"),
            {"severity": "orange", "labels": ["安全更新", "兼容性变更"]},
        )
        self.assertEqual(self.classify("无需强制升级。硬分叉不是必须。"), {"severity": "blue", "labels": []})
        self.assertEqual(self.classify("Hard fork is **not** required."), {"severity": "blue", "labels": []})
        self.assertEqual(
            self.classify("No hard fork is required, but this release fixes unauthenticated RCE."),
            {"severity": "red", "labels": ["未认证远程代码执行"]},
        )

    def test_security_labels_and_severity(self):
        cases = (
            ("Fix a PRE-AUTH RCE", "red", ["未认证远程代码执行"]),
            ("Remote root shell actively exploited in the wild", "red", ["严重安全漏洞"]),
            ("GH advisory (CVSS v3.1 base score: 9.8).", "red", ["严重安全漏洞"]),
            ("CVSS 3.1: 9.5", "red", ["严重安全漏洞"]),
            ("CVSS: 10.0", "red", ["严重安全漏洞"]),
            ("CVE-2026-12345 (CVSS 8.8)", "orange", ["安全更新"]),
            ("Critical build path, optional root shell and CVSS: 10.1", "blue", []),
        )
        for notes, severity, labels in cases:
            with self.subTest(notes=notes):
                self.assertEqual(self.classify(notes), {"severity": severity, "labels": labels})

    def test_complete_notes_matching_and_standalone_english_terms(self):
        notes = "Routine changes. " * 400 + "\n\nThis fix addresses a PrIvAtE KeY LeAk."
        self.assertEqual(self.classify(notes), {"severity": "red", "labels": ["资金或密钥风险"]})
        self.assertEqual(self.classify("Not a mandatory upgrade or a hardforked build"), {"severity": "blue", "labels": []})

    def test_custom_keywords_are_literal_and_empty_groups_disable_special_terms(self):
        custom = compile_release_emphasis({
            "security_update": [],
            "critical_vulnerability": ["Zero.Day + Trigger"],
        })
        self.assertEqual(custom("ZERO.DAY + TRIGGER"), {"severity": "red", "labels": ["严重安全漏洞"]})
        self.assertEqual(custom("ZeroXDay + Trigger; CVE-2026-1234; CVSS 9.8"), {"severity": "blue", "labels": []})
        self.assertEqual(custom("共识故障"), {"severity": "red", "labels": ["共识故障"]})

    def test_override_validation_preserves_group_disable_and_deduplicates_phrases(self):
        self.assertEqual(normalize_emphasis_keywords({"mandatory_upgrade": ["  Hello   世界", "HELLO 世界"], "security_update": []}),
                         {"mandatory_upgrade": ["Hello 世界"], "security_update": []})
        for invalid in (
            [], {"typo": ["urgent"]}, {"network_upgrade": "not a list"}, {"breaking_change": ["x"] * 49},
            {"funds_risk": ["x" * 161]}, {"critical_vulnerability": [""]}, {"mandatory_upgrade": ["one\ntwo"]},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                normalize_emphasis_keywords(invalid)

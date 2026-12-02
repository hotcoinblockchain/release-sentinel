import re
from unicodedata import normalize


GROUP_LABELS = {
    "mandatory_upgrade": "强制升级",
    "mainnet_hardfork": "主网硬分叉",
    "consensus_failure": "共识故障",
    "funds_risk": "资金或密钥风险",
    "unauthenticated_rce": "未认证远程代码执行",
    "critical_vulnerability": "严重安全漏洞",
    "network_upgrade": "网络升级",
    "security_update": "安全更新",
    "breaking_change": "兼容性变更",
}
RED_GROUPS = frozenset((
    "mandatory_upgrade", "mainnet_hardfork", "consensus_failure", "funds_risk",
    "unauthenticated_rce", "critical_vulnerability",
))
_FORK_TERMS = ("hard fork", "hardfork", "hard-fork", "hard forks", "hardforks", "硬分叉")
DEFAULT_KEYWORDS = {
    "mandatory_upgrade": (
        "mandatory upgrade", "mandatory update", "upgrade is mandatory", "update is mandatory", "upgrade is required",
        "must upgrade", "must update before", "node operators must update", "强制升级", "必须升级", "紧急升级",
    ),
    "mainnet_hardfork": _FORK_TERMS,
    "consensus_failure": (
        "chain halt", "chain halted", "block production halted", "consensus failure", "unexpected chain split",
        "finality halted", "停止出块", "共识故障", "主网异常分裂",
    ),
    "funds_risk": (
        "loss of funds", "funds at risk", "private key leak", "private key exposure", "资金损失", "资金面临风险", "私钥泄露",
    ),
    "unauthenticated_rce": (
        "unauthenticated RCE", "unauthenticated remote code execution", "pre-auth RCE", "preauth RCE",
        "pre-authentication remote code execution", "未认证远程代码执行", "无需认证即可远程执行代码",
    ),
    "critical_vulnerability": (
        "critical vulnerability", "critical security vulnerability", "actively exploited", "exploited in the wild",
        "remote root shell", "严重安全漏洞", "已被实际利用", "远程 root shell", "CVSS",
    ),
    "network_upgrade": (*_FORK_TERMS, "mainnet upgrade", "activation height", "consensus change", "主网升级", "激活高度", "共识规则变更"),
    "security_update": (
        "security fix", "security patch", "authentication bypass", "privilege escalation", "修复漏洞", "认证绕过", "权限提升", "CVE",
    ),
    "breaking_change": (
        "breaking change", "breaking changes", "backward incompatible", "backwards incompatible",
        "database migration required", "兼容性变更", "不向后兼容", "需要数据库迁移",
    ),
}
MAX_KEYWORDS_PER_GROUP = 48
MAX_KEYWORD_LENGTH = 160

_WORD_CHAR = re.compile(r"[a-z0-9_]", re.IGNORECASE | re.ASCII)
_MARKDOWN_EMPHASIS = re.compile(r"(?<![a-z0-9_])(\*\*|__|\*|_)(\S(?:[^\n]{0,159}?\S)?)\1(?![a-z0-9_])")
_PARAGRAPHS = re.compile(r"\n[^\S\n]*\n+")
_CLAUSES = re.compile(r"(?<=[.!?;])\s+|[。！？；]|\n\s{0,3}[-*+]\s+")
_CVE = r"(?<![a-z0-9_])cve-[0-9]{4}-[0-9]{4,}(?![a-z0-9_])"
_CRITICAL_CVSS = (
    r"(?<![a-z0-9_])cvss(?:(?:\s*\(?\s*v(?:ersion\s+)?|\s+\(?\s*)[234](?:\.[0-9]+)?\s*\)?)?"
    r"(?:(?:\s+base)?\s+score)?(?:\s+of)?\s*[:=]?\s*"
    r"(?:9(?:\.[0-9]+)?|10(?:\.0+)?)(?![a-z0-9_]|\.[0-9])"
)
_PREFIX_NEGATION = re.compile(
    r"\b(?:no(?!\s+(?:later|earlier|less)\b)|not(?!\s+(?:only|just)\b)|never|without)\b"
    r"(?:[\s*`_'\"-]+[a-z0-9'-]+){0,4}[\s*`_'\"-]*$"
    r"|(?:没有|无需|不需要|非必须|并非|不涉及|未发现|未发生)(?:任何|进行)?[\s*`_'\"-]*$"
)
_SUFFIX_NEGATION = re.compile(
    r"^[\s*`_'\")-]*(?:(?:is|are|was|were|will be)[\s*`_]+)?"
    r"(?:(?:not|never)[\s*`_]+(?:required|needed|necessary|mandatory|affected|exploitable)|optional)\b"
    r"|^[\s*`_'\"-]*(?:为可选|是可选|并非必须|不是必须|无须执行)"
)
_TESTNET_ONLY = re.compile(
    r"\btestnets?[-\s]+only\b|\bonly\s+(?:for\s+|on\s+|affects?\s+)?(?:the\s+)?testnets?\b"
    r"|仅限(?:于)?测试网|仅(?:适用|用于|影响)测试网|只(?:适用|影响)测试网"
)
_MAINNET = re.compile(r"\bmainnet\b|主网")
_MAINNET_UPGRADE_REQUIRED = re.compile(
    r"\b(?:mandatory (?:upgrade|update)|must (?:upgrade|update)|(?:upgrade|update) is (?:mandatory|required)|"
    r"required to (?:upgrade|update))\b|强制升级|必须.{0,30}(?:升级|更新)"
)
_MAINNET_DEADLINE = re.compile(
    r"\b(?:before|prior to|no later than|by)\s+(?:the\s+)?(?:activation|(?:fork\s+)?(?:block|epoch|slot)\b|"
    r"20[0-9]{2}-[0-9]{2}-[0-9]{2}|(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+[0-9]{1,2}\b)"
    r"|\b(?:activation height|(?:block|epoch|slot)\s+(?:height\s+)?#?[0-9][0-9,]*)\b"
    r"|(?:激活高度|区块高度|第\s*[0-9][0-9,]*\s*(?:号)?区块|\d{4}[-年]\d{1,2}[-月]\d{1,2})"
)


def normalize_emphasis_keywords(value):
    if not isinstance(value, dict):
        raise ValueError("强调关键词必须是按标签分组的对象。")
    if any(group not in GROUP_LABELS for group in value):
        raise ValueError("强调关键词包含未知标签。")

    normalized = {}
    for group in GROUP_LABELS:
        if group not in value:
            continue
        phrases = value[group]
        if not isinstance(phrases, list) or len(phrases) > MAX_KEYWORDS_PER_GROUP:
            raise ValueError(f"{GROUP_LABELS[group]}需要关键词列表，最多 {MAX_KEYWORDS_PER_GROUP} 项。")
        result = {}
        for phrase in phrases:
            if not isinstance(phrase, str) or not phrase.isprintable():
                raise ValueError(f"{GROUP_LABELS[group]}关键词必须是单行文本。")
            cleaned = " ".join(normalize("NFKC", phrase).split())
            if not cleaned or len(cleaned) > MAX_KEYWORD_LENGTH:
                raise ValueError(f"{GROUP_LABELS[group]}关键词长度须为 1 至 {MAX_KEYWORD_LENGTH} 个字符。")
            result.setdefault(cleaned.casefold(), cleaned)
        normalized[group] = list(result.values())
    return normalized


def _literal_pattern(phrase):
    left = r"(?<![a-z0-9_])" if _WORD_CHAR.fullmatch(phrase[0]) else ""
    right = r"(?![a-z0-9_])" if _WORD_CHAR.fullmatch(phrase[-1]) else ""
    return left + r"\s+".join(re.escape(word) for word in phrase.split()) + right


def _compile_group(group, phrases):
    special = {
        ("critical_vulnerability", "cvss"): _CRITICAL_CVSS,
        ("security_update", "cve"): _CVE,
    }
    return re.compile("|".join(
        special.get((group, phrase), _literal_pattern(phrase))
        for phrase in sorted((term.casefold() for term in phrases), key=len, reverse=True)
    ))


def _has_affirmative_match(pattern, clauses):
    for clause in clauses:
        for match in pattern.finditer(clause):
            prefix = clause[max(0, match.start() - 96):match.start()]
            suffix = clause[match.end():match.end() + 96]
            if not _PREFIX_NEGATION.search(prefix) and not _SUFFIX_NEGATION.match(suffix):
                return True
    return False


def compile_release_emphasis(overrides):
    keywords = {**DEFAULT_KEYWORDS, **normalize_emphasis_keywords(overrides)}
    patterns = {group: _compile_group(group, phrases) for group, phrases in keywords.items() if phrases}

    def classify(notes):
        matched = set()
        if notes:
            body = normalize("NFKC", notes).casefold().replace("\r\n", "\n").replace("\r", "\n")
            body = _MARKDOWN_EMPHASIS.sub(r"\2", body)
            paragraphs = _PARAGRAPHS.split(body)
            testnet_release = bool(_TESTNET_ONLY.search(body)) and not any(
                _has_affirmative_match(_MAINNET, _CLAUSES.split(paragraph)) for paragraph in paragraphs
            )
            for paragraph in paragraphs:
                clauses = _CLAUSES.split(paragraph)
                testnet_only = testnet_release or _TESTNET_ONLY.search(paragraph) is not None
                for group, pattern in patterns.items():
                    if group in matched or (testnet_only and group in ("mainnet_hardfork", "mandatory_upgrade")):
                        continue
                    if not _has_affirmative_match(pattern, clauses):
                        continue
                    if group == "mainnet_hardfork" and not all(_has_affirmative_match(pattern, clauses) for pattern in (
                        _MAINNET, _MAINNET_UPGRADE_REQUIRED, _MAINNET_DEADLINE,
                    )):
                        continue
                    matched.add(group)
        severity = "red" if matched & RED_GROUPS else "orange" if matched else "blue"
        if "mainnet_hardfork" in matched:
            matched.discard("network_upgrade")
        labels = [label for group, label in GROUP_LABELS.items() if group in matched][:2]
        return {"severity": severity, "labels": labels}

    return classify

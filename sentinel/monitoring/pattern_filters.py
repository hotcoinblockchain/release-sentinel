"""Case-sensitive glob lists shared by task configuration and collectors."""

from fnmatch import fnmatchcase


MAX_GLOB_PATTERNS = 20
MAX_GLOB_PATTERN_LENGTH = 255
PATTERN_RULE = str | list[str]


def pattern_list(value, label="包含／排除规则"):
    if isinstance(value, str):
        value = [value] if value else []
    if not isinstance(value, list):
        raise ValueError(f"{label}必须为 glob 字符串或字符串数组。")
    if len(value) > MAX_GLOB_PATTERNS:
        raise ValueError(f"{label}最多配置 {MAX_GLOB_PATTERNS} 个模式。")
    for index, pattern in enumerate(value, 1):
        if not isinstance(pattern, str) or not pattern.strip():
            raise ValueError(f"{label}第 {index} 项必须为非空字符串。")
        if len(pattern) > MAX_GLOB_PATTERN_LENGTH:
            raise ValueError(f"{label}第 {index} 项不能超过 {MAX_GLOB_PATTERN_LENGTH} 个字符。")
        if "\x00" in pattern or pattern.splitlines() != [pattern]:
            raise ValueError(f"{label}第 {index} 项不能包含换行或 NUL 字符。")
    return value


def serialize_patterns(value, label="包含／排除规则"):
    """Keep the original storage and API format for zero or one pattern."""
    patterns = pattern_list(value, label)
    return patterns if len(patterns) > 1 else next(iter(patterns), "")


def _matches_any(name, patterns):
    if isinstance(patterns, str):
        return fnmatchcase(name, patterns)
    return any(fnmatchcase(name, pattern) for pattern in patterns)


def matches_patterns(name, rules, *, entry=False):
    include = rules.get("entry_include" if entry else "include", "")
    exclude = rules.get("entry_exclude" if entry else "exclude", "")
    return (not include or _matches_any(name, include)) and not (exclude and _matches_any(name, exclude))

from fnmatch import fnmatchcase


MAX_GLOB_PATTERNS = 20
MAX_GLOB_PATTERN_LENGTH = 255


def normalize_patterns(value, label="包含／排除规则"):
    if isinstance(value, str):
        patterns = [] if value == "" else [value]
    elif isinstance(value, list):
        patterns = value
    else:
        raise ValueError(f"{label}必须为 glob 字符串或字符串数组。")
    if len(patterns) > MAX_GLOB_PATTERNS:
        raise ValueError(f"{label}最多配置 {MAX_GLOB_PATTERNS} 个模式。")
    for index, pattern in enumerate(patterns):
        if not isinstance(pattern, str):
            raise ValueError(f"{label}第 {index + 1} 项必须为字符串。")
        if not pattern:
            raise ValueError(f"{label}第 {index + 1} 项不能为空。")
        if len(pattern) > MAX_GLOB_PATTERN_LENGTH:
            raise ValueError(f"{label}第 {index + 1} 项不能超过 {MAX_GLOB_PATTERN_LENGTH} 个字符。")
        if "\x00" in pattern:
            raise ValueError(f"{label}不能包含 NUL 字符。")
    return list(patterns)


def serialize_patterns(value, label="包含／排除规则"):
    patterns = normalize_patterns(value, label)
    if not patterns:
        return ""
    return patterns[0] if len(patterns) == 1 else patterns


def patterns_to_text(value, label="包含／排除规则"):
    return "\n".join(normalize_patterns(value, label))


def patterns_from_text(value, label="包含／排除规则"):
    patterns = [line.strip() for line in value.splitlines() if line.strip()]
    return serialize_patterns(patterns, label)


def matches_patterns(value, include="", exclude=""):
    includes = normalize_patterns(include, "包含规则")
    excludes = normalize_patterns(exclude, "排除规则")
    return (not includes or any(fnmatchcase(value, pattern) for pattern in includes)) and not any(
        fnmatchcase(value, pattern) for pattern in excludes
    )
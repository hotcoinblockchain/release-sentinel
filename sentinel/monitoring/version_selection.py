from packaging.version import Version


def newest_comparable_version(names):
    best = None
    for name in names:
        try:
            version = Version(name)
        except ValueError:
            continue
        candidate = (version, len(version.release), name)
        if best is None or candidate > best:
            best = candidate
    return best[-1] if best is not None else None

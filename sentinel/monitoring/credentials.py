import os

from .source_errors import SourceError


def credential_environment_name(reference, legacy_env, *, kind, purpose):
    if reference is None:
        return legacy_env or ""
    if reference.kind != kind:
        raise SourceError("configuration", f"Invalid credential type for {purpose}")
    return reference.env_name


def resolve_environment(reference, legacy_env, *, kind, purpose, required=True):
    name = credential_environment_name(reference, legacy_env, kind=kind, purpose=purpose)
    if name:
        value = os.environ.get(name)
        if not value or not value.strip():
            raise SourceError("configuration", f"{purpose} environment variable {name} is missing or empty")
        return value
    if required:
        raise SourceError("configuration", f"No environment variable configured for {purpose}")
    return ""

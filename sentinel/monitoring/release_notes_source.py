from .http_cache import cache_key, fetch_cached
from .http_utils import object_payload
from .models import Detection
from .release_emphasis import DEFAULT_KEYWORDS, GROUP_LABELS, compile_release_emphasis, normalize_emphasis_keywords
from .source_errors import SourceError


def capture_options(task, detection, *, capture_release_summary, select_initial_release):
    if detection.kind != Detection.Kind.RELEASE:
        return {}

    options = {}
    notify_initial = select_initial_release and task.notify_on_first_check and not detection.first_check_completed
    if (
        capture_release_summary and (detection.initialized_at is not None or notify_initial)
        and task.release_summary_enabled and task.release_summary_provider_id is not None
    ):
        options["max_chars"] = task.release_summary_provider.max_input_chars

    if detection.rules.get("emphasis_enabled"):
        try:
            overrides = normalize_emphasis_keywords(detection.rules.get("emphasis_keywords", {}))
            classify = compile_release_emphasis(overrides)
        except ValueError as error:
            raise SourceError("configuration", str(error)) from None
        options["emphasis"] = cache_key(sorted({**DEFAULT_KEYWORDS, **overrides}.items())), classify
    return options


def _summary_body(value, max_chars):
    if value is None:
        return "", False
    if not isinstance(value, str):
        raise ValueError("Invalid release body")
    body = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    bounded = body[:max_chars].encode("utf-8", errors="replace").decode("utf-8")
    return bounded, len(body) > max_chars


def summary_detail_body(payload, *, cached, release_id, max_chars, id_field, body_field):
    record = object_payload(payload)
    if cached:
        if not isinstance(record.get("body"), str) or type(record.get("input_truncated")) is not bool:
            raise ValueError("Invalid cached release body")
        if len(record["body"]) > max_chars:
            raise ValueError("Cached release body exceeds its limit")
        return record
    identifier = record.get(id_field)
    if type(identifier) is not type(release_id) or identifier != release_id or body_field not in record:
        raise ValueError("Invalid release detail")
    body, truncated = _summary_body(record[body_field], max_chars)
    return {"body": body, "input_truncated": truncated}


def _cached_emphasis(value):
    if (
        not isinstance(value, dict) or value.get("severity") not in ("red", "orange", "blue")
        or not isinstance(value.get("labels"), list) or len(value["labels"]) > 2
        or any(label not in GROUP_LABELS.values() for label in value["labels"])
    ):
        raise ValueError("Invalid cached release emphasis")
    return {"severity": value["severity"], "labels": value["labels"]}


def process_release_notes(payload, records, *, body_field, max_chars=None, emphasis=None, cached=False):
    classify = emphasis[1] if emphasis is not None else None
    summary_inputs = {}
    if classify is None and (max_chars is None or cached):
        return summary_inputs
    for raw, record in zip(payload, records):
        if record.get("draft"):
            continue
        value = raw.get(body_field)
        if max_chars is not None and not cached and body_field in raw and (isinstance(value, str) or value is None):
            summary_inputs[record["id"]] = _summary_body(value, max_chars)
        if classify is not None:
            if cached:
                record["release_emphasis"] = _cached_emphasis(raw.get("release_emphasis"))
            else:
                if value is not None and not isinstance(value, str):
                    raise ValueError("Invalid release body")
                record["release_emphasis"] = classify(value or "")
    return summary_inputs


def attach_summary_inputs(records, summary_inputs):
    if summary_inputs:
        for record in records:
            if record["id"] in summary_inputs:
                record["_summary_body"], record["_summary_body_truncated"] = summary_inputs[record["id"]]


def fetch_with_release_notes(url, cache_identity, *, parse, body_field, max_chars=None, emphasis=None, **options):
    if emphasis is not None:
        cache_identity = [*cache_identity, "release-emphasis-v1", emphasis[0]]
    summary_inputs = {}

    def parse_page(payload, *, cached):
        parsed = parse(payload, cached=cached)
        summary_inputs.update(process_release_notes(
            payload, parsed, body_field=body_field, max_chars=max_chars, emphasis=emphasis, cached=cached,
        ))
        return parsed

    records, next_url = fetch_cached(url, cache_key(cache_identity), parse=parse_page, **options)
    # The page cache holds the excerpt and optional emphasis result. Summary input is transient.
    attach_summary_inputs(records, summary_inputs)
    return records, next_url

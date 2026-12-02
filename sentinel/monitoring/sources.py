from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
from functools import partial
from typing import Callable

import httpx

from .docker_source import DockerHubClient
from .github import GitHubClient
from .gitlab import GitLabClient
from .git_remote import GitRemoteClient
from .models import Detection, MonitorTask
from .package_sources import MavenCentralClient, NpmClient, PyPIClient
from .proxies import get_proxy_config
from .source_errors import SourceError
from .source_http import SOCKS_DEPENDENCY_ERROR, source_http_options
from .web_source import WebSourceClient


REGISTRY_CLIENTS = {
    MonitorTask.Source.DOCKER: DockerHubClient,
    MonitorTask.Source.PYPI: PyPIClient,
    MonitorTask.Source.NPM: NpmClient,
    MonitorTask.Source.MAVEN: MavenCentralClient,
}


def scan_registry(client, task, detection, *, preview=False):
    result = client.scan(task, detection, preview=preview)
    if not result["complete"]:
        raise SourceError("resource", "仓库元数据读取未完成。", preview=result)
    if result["mode"] != "new" and len(result["records"]) != 1:
        raise SourceError("resource", "指定标签未返回唯一的当前值。", preview=result)
    return result


@dataclass(frozen=True)
class _TaskSource:
    scanner: Callable | None = None
    previewer: Callable | None = None
    error: SourceError | None = None

    def scan(self, task, detection):
        if self.error is not None:
            raise self.error
        if task.uses_version_detection != (detection.kind == Detection.Kind.VERSION):
            raise SourceError("configuration", "Detection type is incompatible with the selected source")
        return self.scanner(task, detection)

    def preview(self, task, detection):
        if self.error is not None:
            raise self.error
        if self.previewer is None:
            raise SourceError("configuration", "Extraction previews require a web source")
        return self.previewer(task, detection)


class SourceClient:
    def __init__(self, http=None):
        self.http = http
        self.github = GitHubClient(http)

    @contextmanager
    def for_task(self, task, *, capture_release_summary=False, select_initial_release=False):
        with ExitStack() as resources:
            try:
                source = self._task_source(
                    task, resources,
                    capture_release_summary=capture_release_summary,
                    select_initial_release=select_initial_release,
                )
            except SourceError as error:
                source = _TaskSource(error=error)
            except ImportError:
                source = _TaskSource(error=SourceError("configuration", SOCKS_DEPENDENCY_ERROR))
            yield source

    def _task_http(self, proxy, resources):
        if proxy is None and self.http is not None:
            return self.http
        return resources.enter_context(httpx.Client(**source_http_options(proxy)))

    def _task_source(self, task, resources, *, capture_release_summary, select_initial_release):
        proxy = get_proxy_config(task)
        if task.source == MonitorTask.Source.GIT:
            return _TaskSource(GitRemoteClient(proxy=proxy).scan)
        if task.is_web_source:
            web = WebSourceClient(http_options=source_http_options(proxy))
            return _TaskSource(web.scan, web.preview)

        http = self._task_http(proxy, resources)
        if task.source == MonitorTask.Source.GITHUB:
            return _TaskSource(partial(
                self.github.scan, http=http,
                capture_release_summary=capture_release_summary, select_initial_release=select_initial_release,
            ))
        if task.source == MonitorTask.Source.GITLAB:
            return _TaskSource(partial(
                GitLabClient(http).scan,
                capture_release_summary=capture_release_summary, select_initial_release=select_initial_release,
            ))
        if client := REGISTRY_CLIENTS.get(task.source):
            scan = partial(scan_registry, client(http))
            return _TaskSource(scan, partial(scan, preview=True))
        raise SourceError("configuration", "Unsupported monitoring source")

    def scan(self, task, detection):
        with self.for_task(task) as source:
            return source.scan(task, detection)

    def preview(self, task, detection):
        with self.for_task(task) as source:
            return source.preview(task, detection)

    def release_summary_body(self, task, release_id, *, max_chars, timeout_seconds=None):
        with ExitStack() as resources:
            try:
                http = self._task_http(get_proxy_config(task), resources)
            except ImportError:
                raise SourceError("configuration", SOCKS_DEPENDENCY_ERROR) from None
            if task.source == MonitorTask.Source.GITLAB:
                return GitLabClient(http).release_summary_body(
                    task, release_id, max_chars=max_chars, timeout_seconds=timeout_seconds,
                )
            return self.github.release_summary_body(
                task, release_id, max_chars=max_chars, timeout_seconds=timeout_seconds, http=http,
            )


def task_source(collector, task, *, capture_release_summary=False, select_initial_release=False):
    if isinstance(collector, SourceClient):
        return collector.for_task(
            task, capture_release_summary=capture_release_summary, select_initial_release=select_initial_release,
        )
    return nullcontext(collector)

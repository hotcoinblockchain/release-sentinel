from .github import GitHubClient
from .gitlab import GitLabClient
from .git_remote import GitRemoteClient
from .models import Detection, MonitorTask
from .source_errors import SourceError
from .web_source import WebSourceClient


class SourceClient:
    def __init__(self, http):
        self.web = WebSourceClient()
        self.clients = {
            MonitorTask.Source.GITHUB: GitHubClient(http),
            MonitorTask.Source.GITLAB: GitLabClient(http),
            MonitorTask.Source.GIT: GitRemoteClient(),
            MonitorTask.Source.WEB: self.web,
            MonitorTask.Source.DIRECTORY: self.web,
        }

    def scan(self, task, detection):
        if task.is_web_source != (detection.kind == Detection.Kind.VERSION):
            raise SourceError("configuration", "Detection type is incompatible with the selected source")
        client = self.clients.get(task.source)
        if client is None:
            raise SourceError("configuration", "Unsupported monitoring source")
        return client.scan(task, detection)

    def preview(self, task, detection):
        return self.web.preview(task, detection)

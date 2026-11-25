class SourceError(Exception):
    def __init__(self, category, message, retry_at=None, *, preview=None, skipped=False):
        super().__init__(message)
        self.category = category
        self.retry_at = retry_at
        self.preview = preview
        self.skipped = skipped

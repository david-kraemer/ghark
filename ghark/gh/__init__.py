"""GitHub API and local git/gh adapters."""

__all__ = ["GitHubError"]


class GitHubError(RuntimeError):
    """A GitHub API request failed or returned invalid data."""

    def __init__(
        self,
        message: str,
        *,
        retry_after: float | None = None,
        transient: bool = False,
        rate_limited: bool = False,
    ) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        self.transient = transient
        self.rate_limited = rate_limited

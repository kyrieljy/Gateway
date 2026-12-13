class GatewayError(Exception):
    def __init__(self, status: int, code: str, message: str, *, retry_after: int | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.retry_after = retry_after
        self.dispatched = False


class UpstreamError(GatewayError):
    pass


class UnsentTimeout(UpstreamError):
    """Connection establishment failed before the HTTP request could be sent."""


class CredentialRejected(UpstreamError):
    """Sidecar key or model policy, never an account pool outage."""


class InvalidJSON(UpstreamError):
    def __init__(self):
        super().__init__(502, "invalid_json", "Upstream did not return a complete JSON object")


class NeedsLogin(UpstreamError):
    def __init__(self, reason: str | None = None):
        message = "Browser requires manual authentication or verification"
        super().__init__(503, "needs_login", f"{message} ({reason})" if reason else message)


class RateLimited(UpstreamError):
    def __init__(self):
        super().__init__(429, "upstream_rate_limited", "Upstream rate limit reached")


class SiteLimited(UpstreamError):
    def __init__(self):
        super().__init__(503, "l1_site_limited", "The website reports a service-wide limit")

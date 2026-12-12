from time import monotonic
from typing import Callable


class CircuitBreaker:
    def __init__(self, cooldown: float, clock: Callable[[], float] = monotonic, *, threshold: int = 2):
        self.cooldown = cooldown
        self.threshold = threshold
        self.clock = clock
        self.failures = 0
        self.login_required = False
        self.open_until: float | None = None

    @property
    def state(self) -> str:
        if self.login_required:
            return "needs_login"
        if self.open_until is None:
            return "closed"
        return "open" if self.remaining_cooldown else "half_open"

    @property
    def remaining_cooldown(self) -> float:
        if self.open_until is None:
            return 0
        return max(0, self.open_until - self.clock())

    def success(self) -> None:
        self.failures = 0
        self.login_required = False
        self.open_until = None

    def failure(self, *, force_open: bool = False) -> None:
        self.failures += 1
        if force_open or self.open_until is not None or self.failures >= self.threshold:
            self.open_until = self.clock() + self.cooldown

    def require_login(self) -> None:
        self.login_required = True
        self.open_until = None

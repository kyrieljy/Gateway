from dataclasses import dataclass
from typing import Protocol

from ..media import PreparedImage
from ..schemas import ChatRequest


@dataclass(frozen=True)
class UpstreamReply:
    content: str
    finish_reason: str = "stop"
    usage: dict[str, int] | None = None
    repair_kind: str | None = None


class ProfiledUpstream(Protocol):
    async def complete(
        self, request: ChatRequest, images: tuple[PreparedImage, ...]
    ) -> UpstreamReply: ...

    async def probe(self) -> None: ...


class WebUpstream(ProfiledUpstream, Protocol):
    async def close(self) -> None: ...


class OfficialUpstream(Protocol):
    async def complete(self, request: ChatRequest) -> UpstreamReply: ...

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

RESILIENT = "doubao-listingo-resilient"
Model = Literal["doubao-gateway", "doubao-web-only", "doubao-official-only", "doubao-trae-only", "doubao-workbuddy-only", "doubao-listingo-resilient"]
MODELS = ("doubao-gateway", "doubao-web-only", "doubao-official-only", "doubao-trae-only", "doubao-workbuddy-only")


class TextPart(BaseModel):
    type: Literal["text"]
    text: str = Field(min_length=1)


class ImageURL(BaseModel):
    url: str


class ImagePart(BaseModel):
    type: Literal["image_url"]
    image_url: ImageURL


Part = Annotated[TextPart | ImagePart, Field(discriminator="type")]


class Message(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str | Annotated[list[Part], Field(min_length=1)]


class ResponseFormat(BaseModel):
    type: Literal["json_object", "text"]


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    model: Model
    messages: list[Message] = Field(min_length=1, max_length=64)
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_tokens: int | None = Field(default=None, gt=0)
    response_format: ResponseFormat | None = None
    stream: bool = False

    @property
    def expects_json(self) -> bool:
        return self.response_format is not None and self.response_format.type == "json_object"

    @property
    def has_images(self) -> bool:
        return any(isinstance(part, ImagePart) for message in self.messages
                   if isinstance(message.content, list) for part in message.content)

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field


class Selectors(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    new_chat: str = Field(min_length=1)
    composer: str = Field(min_length=1)
    send: str = Field(min_length=1)
    file_input: str = Field(min_length=1)
    uploaded_image: str = Field(min_length=1)
    assistant_message: str = Field(min_length=1)
    assistant_content: str = Field(min_length=1)
    generating: str = Field(min_length=1)
    message_complete: str = Field(min_length=1)
    login_required: str = Field(min_length=1)
    verification_required: str = Field(min_length=1)
    rate_limited: str = Field(min_length=1)
    content_filtered: str = Field(min_length=1)
    send_failed: str | None = Field(default=None, min_length=1)
    stop_generation: str | None = Field(default=None, min_length=1)
    site_limited: str | None = Field(default=None, min_length=1)

    @classmethod
    def load(cls, file: Path) -> "Selectors":
        try:
            return cls.model_validate_json(file.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            raise ValueError(f"L1 requires valid selectors in {file}") from None

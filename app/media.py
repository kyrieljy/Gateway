import base64
import binascii
import io
from dataclasses import dataclass

from PIL import Image, ImageOps, UnidentifiedImageError

from .errors import GatewayError
from .schemas import ChatRequest, ImagePart

MAX_BODY_BYTES = 32 * 1024 * 1024
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_PIXELS = 32_000_000
MAX_IMAGES = 8
VISION_MAX_EDGE = 1536
FORMATS = {"image/png": "PNG", "image/jpeg": "JPEG", "image/webp": "WEBP"}


@dataclass(frozen=True)
class PreparedImage:
    message_index: int
    part_index: int
    jpeg: bytes


def _make_preview(url: str) -> bytes:
    header, separator, encoded = url.partition(",")
    mime = header.removeprefix("data:").removesuffix(";base64")
    if not separator or mime not in FORMATS or header != f"data:{mime};base64":
        raise GatewayError(400, "invalid_image", "Use a Base64 PNG, JPEG or WebP data URL")
    if len(encoded) > 4 * ((MAX_IMAGE_BYTES + 2) // 3):
        raise GatewayError(413, "image_too_large", "Image exceeds the byte limit")
    try:
        source = base64.b64decode(encoded, validate=True)
        if len(source) > MAX_IMAGE_BYTES:
            raise GatewayError(413, "image_too_large", "Image exceeds the byte limit")
        with Image.open(io.BytesIO(source), formats=[FORMATS[mime]]) as image:
            if image.width * image.height > MAX_PIXELS:
                raise GatewayError(413, "image_too_large", "Image exceeds the pixel limit")
            if getattr(image, "is_animated", False):
                raise GatewayError(400, "invalid_image", "Animated images are unsupported")
            image.load()
            image.thumbnail((VISION_MAX_EDGE, VISION_MAX_EDGE), Image.Resampling.LANCZOS)
            oriented = ImageOps.exif_transpose(image)
            rgba = oriented.convert("RGBA")
            rgb = Image.new("RGB", rgba.size, "white")
            rgb.paste(rgba, mask=rgba.getchannel("A"))
            output = io.BytesIO()
            rgb.save(output, "JPEG", quality=85)
            return output.getvalue()
    except Image.DecompressionBombError:
        raise GatewayError(413, "image_too_large", "Image exceeds the pixel limit") from None
    except (binascii.Error, ValueError, UnidentifiedImageError, OSError):
        raise GatewayError(400, "invalid_image", "Image data is invalid or incomplete") from None


def prepare_images(request: ChatRequest) -> tuple[PreparedImage, ...]:
    images = []
    for message_index, message in enumerate(request.messages):
        if isinstance(message.content, list):
            for part_index, part in enumerate(message.content):
                if isinstance(part, ImagePart):
                    images.append((message_index, part_index, part.image_url.url))
    if len(images) > MAX_IMAGES:
        raise GatewayError(413, "too_many_images", "Request exceeds the image count limit")
    return tuple(PreparedImage(m, p, _make_preview(url)) for m, p, url in images)

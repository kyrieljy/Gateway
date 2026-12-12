import json
import re
from collections.abc import Callable

from json_repair import repair_json

from .errors import InvalidJSON, UpstreamError

THINK = re.compile(r"<think(?:\s[^>]*)?>.*?</think\s*>", re.I | re.S)
THINK_MARKER = re.compile(r"</?think\b", re.I)
CONTAINER_START = re.compile(r"[{\[]")
TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|[{}\[\],:]|[^{}\[\],:"\s]+')
WHITESPACE = re.compile(r"[ \t\r\n]*")
NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
ESCAPE = re.compile(r'\\(?:["\\/bfnrt]|u(?:[dD][89aAbB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}|[0-9a-fA-F]{4}))')


def _reject_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant {value}")


def _unique_keys(pairs: list[tuple]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


DECODER = json.JSONDecoder(parse_constant=_reject_constant, object_pairs_hook=_unique_keys)


def clean_output(text: str, expects_json: bool) -> str:
    cleaned = THINK.sub("", text).strip()
    if THINK_MARKER.search(cleaned):
        if expects_json:
            raise InvalidJSON()
        raise UpstreamError(502, "invalid_output", "Upstream returned incomplete reasoning markup")
    if not cleaned:
        if expects_json:
            raise InvalidJSON()
        raise UpstreamError(502, "empty_output", "Upstream returned a blank reply")
    if not expects_json:
        return cleaned

    try:
        value = DECODER.decode(cleaned)
    except (ValueError, RecursionError):
        # Skip over the entire decoded object so nested objects do not count as
        # separate candidates. Reject any second container or malformed wrapper.
        start = CONTAINER_START.search(cleaned)
        if not start:
            raise InvalidJSON() from None
        try:
            value, end = DECODER.raw_decode(cleaned, start.start())
        except (ValueError, RecursionError):
            raise InvalidJSON() from None
        if CONTAINER_START.search(cleaned, end):
            raise InvalidJSON() from None
    if not isinstance(value, dict):
        raise InvalidJSON()
    try:
        return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    except (ValueError, RecursionError):
        raise InvalidJSON() from None


def _quote_insertions(source: str, value: dict) -> list[int]:
    """Align candidate tokens with the source, allowing bare quotes in values."""
    tokens = TOKEN.findall(json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")))
    position = 0
    insertions = []
    for index, token in enumerate(tokens):
        position = WHITESPACE.match(source, position).end()
        if token[0] in "-0123456789":
            number = NUMBER.match(source, position)
            if number is None:
                raise InvalidJSON()
            original, repaired = json.loads(number[0]), json.loads(token)
            if type(original) is not type(repaired) or original != repaired:
                raise InvalidJSON()
            position = number.end()
            continue
        if not token.startswith('"'):
            if not source.startswith(token, position):
                raise InvalidJSON()
            position += len(token)
            continue
        expected = json.loads(token)
        if not source.startswith('"', position):
            raise InvalidJSON()
        position += 1
        is_key = index + 1 < len(tokens) and tokens[index + 1] == ":"
        for character in expected:
            actual = source[position:position + 1]
            if actual == "\\":
                escape = ESCAPE.match(source, position)
                if not escape or json.loads('"' + escape[0] + '"') != character:
                    raise InvalidJSON()
                position = escape.end()
                continue
            if actual != character or (actual == '"' and is_key):
                raise InvalidJSON()
            if actual == '"':
                insertions.append(position)
            position += 1
        if not source.startswith('"', position):
            raise InvalidJSON()
        position += 1
    if WHITESPACE.match(source, position).end() != len(source):
        raise InvalidJSON()
    return insertions


def repair_output_quotes(text: str) -> str:
    candidate = THINK.sub("", text).strip()
    fence = re.fullmatch(r"\x60{3}(?:json)?[ \t]*\r?\n(.*?)\r?\n\x60{3}", candidate, re.I | re.S)
    if fence:
        candidate = fence[1].strip()
    if (not candidate.startswith("{") or not candidate.endswith("}") or THINK_MARKER.search(candidate)
            or len(candidate) > 256 * 1024):
        raise InvalidJSON()
    try:
        DECODER.decode(candidate)
    except json.JSONDecodeError:
        pass
    except (ValueError, RecursionError):
        raise InvalidJSON() from None
    else:
        raise InvalidJSON()
    try:
        repaired = repair_json(candidate, skip_json_loads=True, ensure_ascii=False, strict=True)
        value = DECODER.decode(repaired)
        if not isinstance(value, dict):
            raise InvalidJSON()
        positions = _quote_insertions(candidate, value)
        if not positions:
            raise InvalidJSON()
        boundaries = [0, *positions, len(candidate)]
        escaped = "\\".join(candidate[start:end] for start, end in zip(boundaries, boundaries[1:]))
        if DECODER.decode(escaped) != value:
            raise InvalidJSON()
        return clean_output(escaped, True)
    except (ValueError, TypeError, RecursionError):
        raise InvalidJSON() from None


def clean_with_repair(
    text: str, expects_json: bool, *, repair_captions: Callable[[str], str] | None = None,
) -> tuple[str, str | None]:
    try:
        return clean_output(text, expects_json), None
    except InvalidJSON:
        if repair_captions is not None:
            repaired = repair_captions(text)
            if repaired != text:
                return clean_output(repaired, True), "caption_escape"
        return repair_output_quotes(text), "json_repair"

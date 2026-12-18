"""Small, side-effect-free helpers for interpreting G-code boundaries."""
import re

_COMMAND = re.compile(r"^([A-Z][0-9]+(?:[A-Z])?)(?=\s|$)")
_TOOL_DIRECT = re.compile(r"^T([1-4])([A-D])$")
_TOOL_INDEX = re.compile(r"^T([0-3])$")


def command_token(line: str) -> str:
    match = _COMMAND.match(line.upper())
    return match.group(1) if match else ""


def tool_slot(token: str):
    direct = _TOOL_DIRECT.fullmatch(token)
    if direct:
        return f"{direct.group(1)}{direct.group(2)}"
    indexed = _TOOL_INDEX.fullmatch(token)
    return f"1{'ABCD'[int(indexed.group(1))]}" if indexed else None


def validate_content_range(value: str, start: int, end: int) -> bool:
    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+|\*)", str(value or "").strip(), re.I)
    return bool(match and int(match.group(1)) == start and int(match.group(2)) == end and (match.group(3) == "*" or int(match.group(3)) > end))

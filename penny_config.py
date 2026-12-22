"""Non-secret settings scoped to one Hermes profile."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
from .penny_state import private_directory
import tempfile


@dataclass
class Config:
    capture: str = "on"
    tools: str = "default"
    owner_ids: list[str] = field(default_factory=list)


def _owner_ids(value):
    if isinstance(value, str):
        value = value.split(",") if value.strip() else []
    if not isinstance(value, list):
        raise ValueError("owner_ids must be a list or comma-separated platform:id pairs")
    result = []
    for entry in value:
        if not isinstance(entry, str) or ":" not in entry:
            raise ValueError("owner_ids entries must be platform:id pairs")
        platform, author_id = (part.strip() for part in entry.split(":", 1))
        if not platform or not author_id:
            raise ValueError("owner_ids entries require both platform and id")
        pair = f"{platform.lower()}:{author_id}"
        if pair not in result:
            result.append(pair)
    return result


def _config(values):
    capture = values.get("capture", "on")
    tools = values.get("tools", "default")
    if capture not in ("on", "off"):
        raise ValueError("capture must be on or off")
    if tools not in ("default", "compact"):
        raise ValueError("tools must be default or compact")
    return Config(capture, tools, _owner_ids(values.get("owner_ids", [])))


def load(hermes_home) -> Config:
    """Read settings, defaulting only when absent; never echo malformed file data."""
    path = Path(hermes_home) / "penny" / "config.json"
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return Config()
    try:
        values = json.loads(text)
    except (ValueError, UnicodeError):
        raise ValueError("Penny settings must be a JSON object") from None
    if not isinstance(values, dict):
        raise ValueError("Penny settings must be a JSON object")
    return _config(values)


def save(hermes_home, values):
    """Merge known settings and replace atomically with owner-only permissions."""
    current = asdict(load(hermes_home))
    current.update({key: values[key] for key in current if key in values})
    config = _config(current)
    directory = private_directory(hermes_home)
    fd, temporary = tempfile.mkstemp(prefix=".config-", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(asdict(config), stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, directory / "config.json")
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass

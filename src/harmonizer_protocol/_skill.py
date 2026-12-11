"""Bounded Agent Skills frontmatter check for declared on-disk skills only."""

from __future__ import annotations

import re

import yaml

from .validator import check_safe_path, scan_secrets_and_paths

_MAX = 2_097_152
_SKILL_NAME = re.compile(r"[a-z0-9](?:[a-z0-9]|-(?=[a-z0-9])){0,63}")


def _require(condition):
    if not condition:
        raise ValueError("Unsupported skill frontmatter")


def _string(value):
    return isinstance(value, str) and bool(value.strip())


def _mapping(loader, node):
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node)
        _require(isinstance(key, str) and key not in result and key != "<<")
        result[key] = loader.construct_object(value_node)
    return result


class _Frontmatter(yaml.SafeLoader):
    """Do not accept YAML features that expand the graph or override keys."""


_Frontmatter.add_constructor("tag:yaml.org,2002:map", _mapping)


def parse_skill(text: str, expected_name: str | None = None) -> dict:
    """Read the portable ASCII Agent Skills profile. Errors never echo parser text."""
    try:
        _require(0 < len(text.encode("utf-8")) <= _MAX and "\x00" not in text)
        lines = text.replace("\r\n", "\n").split("\n")
        _require(lines[0] == "---")
        end = lines.index("---", 1)
        front = "\n".join(lines[1:end])
        _require(len(front.encode("utf-8")) <= 32_768)
        for i, event in enumerate(yaml.parse(front, Loader=_Frontmatter)):
            _require(
                i < 512 and not getattr(event, "anchor", None) and not getattr(event, "tag", None)
            )
            _require(not isinstance(event, (yaml.AliasEvent, yaml.SequenceStartEvent)))
        obj = yaml.load(front, Loader=_Frontmatter)
        _require(isinstance(obj, dict))
        _require(
            obj.keys()
            <= {"name", "description", "license", "compatibility", "allowed-tools", "metadata"}
        )
        _require(all(_string(v) for k, v in obj.items() if k != "metadata"))
        _require(_SKILL_NAME.fullmatch(obj["name"]) and not check_safe_path(obj["name"]))
        _require(expected_name is None or obj["name"] == expected_name)
        _require(len(obj["description"]) <= 1024 and len(obj.get("compatibility", "")) <= 500)
        metadata = obj.get("metadata", {})
        _require(isinstance(metadata, dict) and all(isinstance(x, str) for x in metadata.values()))
        _require(not scan_secrets_and_paths(obj, set()) and not scan_secrets_and_paths(text, set()))
        return obj
    except Exception:  # noqa: BLE001 - scrub third-party parse and validation errors
        raise ValueError("Invalid or unsafe Agent Skills document") from None

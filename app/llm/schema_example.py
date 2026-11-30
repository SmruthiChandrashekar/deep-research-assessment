"""Build a value that satisfies a JSON Schema, for the offline fake model.

The fake provider answers ``with_structured_output`` calls through the same
tool-calling path real models use, so it needs valid arguments for any schema:
plans, critiques, notes, verdicts. Constraints (``minItems``, ``minimum``,
``enum``, ``minLength``…) are respected so the result parses into the Pydantic
model. String fields named like ``quote`` or ``claim`` take a sentence from a
hint text (the source passage in the prompt), so offline evidence notes still
quote their source verbatim.
"""

from __future__ import annotations

import re
from typing import Any

_SENTENCE = re.compile(r"[^.!?\n]{20,}[.!?]")
_TEXT_FIELDS_FROM_HINT = ("quote", "claim", "answer", "finding", "summary", "content")


def _resolve(schema: dict[str, Any], root: dict[str, Any]) -> dict[str, Any]:
    while "$ref" in schema:
        path = schema["$ref"].removeprefix("#/").split("/")
        target: Any = root
        for part in path:
            target = target[part]
        schema = {**target, **{k: v for k, v in schema.items() if k != "$ref"}}
    return schema


def _sentences(hint: str) -> list[str]:
    return [s.strip() for s in _SENTENCE.findall(hint)] or ([hint.strip()[:200]] if hint.strip() else [])


def example_for(schema: dict[str, Any], *, hint: str = "", name: str = "value") -> Any:
    return _Builder(schema, hint).build(schema, name)


class _Builder:
    def __init__(self, root: dict[str, Any], hint: str) -> None:
        self.root = root
        self.sentences = _sentences(hint)
        self.used = 0

    def _sentence(self) -> str | None:
        if not self.sentences:
            return None
        sentence = self.sentences[self.used % len(self.sentences)]
        self.used += 1
        return sentence

    def build(self, schema: dict[str, Any], name: str) -> Any:
        schema = _resolve(schema, self.root)
        if "const" in schema:
            return schema["const"]
        if schema.get("enum"):
            return schema["enum"][0]
        for key in ("anyOf", "oneOf"):
            if key in schema:
                options = [_resolve(o, self.root) for o in schema[key]]
                non_null = [o for o in options if o.get("type") != "null"]
                return self.build((non_null or options)[0], name)
        if "allOf" in schema:
            merged: dict[str, Any] = {}
            for part in schema["allOf"]:
                merged.update(_resolve(part, self.root))
            return self.build(merged, name)
        if "default" in schema and schema.get("type") not in ("object", "array"):
            return schema["default"]

        kind = schema.get("type")
        if isinstance(kind, list):
            kind = next((k for k in kind if k != "null"), "null")
        if kind == "object" or "properties" in schema:
            return {prop: self.build(sub, prop) for prop, sub in schema.get("properties", {}).items()}
        if kind == "array":
            count = max(int(schema.get("minItems", 1)), 1)
            count = min(count, int(schema.get("maxItems", count)))
            items = schema.get("items", {"type": "string"})
            return [self.build(items, f"{name}_{i + 1}") for i in range(count)]
        if kind == "integer":
            return int(self._number(schema, integer=True))
        if kind == "number":
            return self._number(schema, integer=False)
        if kind == "boolean":
            return False
        if kind == "null":
            return None
        return self._string(schema, name)

    def _number(self, schema: dict[str, Any], *, integer: bool) -> float:
        low = schema.get("minimum", schema.get("exclusiveMinimum"))
        high = schema.get("maximum", schema.get("exclusiveMaximum"))
        value = 1.0 if low is None else float(low) + (1 if "exclusiveMinimum" in schema else 0)
        if high is not None:
            value = min(value, float(high) - (1 if "exclusiveMaximum" in schema else 0))
            # Pick the middle of a closed range, e.g. a 0–10 score becomes 5.
            if low is not None:
                value = (float(low) + float(high)) / 2
        return round(value) if integer else value

    def _string(self, schema: dict[str, Any], name: str) -> str:
        if schema.get("format") in ("uri", "url") or name.endswith("url"):
            text = "https://example.org/fake"
        elif any(key in name.lower() for key in _TEXT_FIELDS_FROM_HINT) and (s := self._sentence()):
            text = s
        else:
            text = f"Example {name.replace('_', ' ')}"
        min_len, max_len = int(schema.get("minLength", 0)), schema.get("maxLength")
        if len(text) < min_len:
            text = text + "." * (min_len - len(text))
        if max_len is not None:
            text = text[: int(max_len)]
        return text

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import BaseModel

from config import Config, get_config

log = logging.getLogger(__name__)


class _ToolFunction(Protocol):
    __name__: str

    def __call__(self, *args: Any, **kwargs: Any) -> Any: ...


_EMPTY_PARAMETERS: dict[str, Any] = {"type": "object", "properties": {}, "required": []}


@dataclass
class Tool:
    func: Callable[..., Any]
    schema: dict[str, Any]
    args_model: type[BaseModel] | None = None
    # True only for read-only tools with no ordering dependence: chat_loop may
    # run several of them from one model round concurrently in worker threads.
    parallel_safe: bool = False
    # Tool exists only when this returns True for the current config (e.g. its
    # API key is set). None = always offered.
    configured: Callable[[Config], bool] | None = None


TOOLS: dict[str, Tool] = {}


def is_tool_allowed(name: str) -> bool:
    """True unless ``allowed_tools`` is set and leaves ``name`` out."""
    allowed = get_config().allowed_tools
    return allowed is None or name in allowed


def get_tool(name: str) -> Tool | None:
    """The tool if it is registered, allowed and configured in this instance.

    Everything that offers or runs a tool goes through here (or
    ``available_tools``), so a blocked tool cannot run even if the model
    invents a call to it.
    """
    found = TOOLS.get(name)
    if found is None or not is_tool_allowed(name):
        return None
    if found.configured is not None and not found.configured(get_config()):
        return None
    return found


def available_tools() -> dict[str, Tool]:
    """Registered tools this instance offers, in registration order."""
    return {name: t for name in TOOLS if (t := get_tool(name)) is not None}


def _inline_refs(node: Any, defs: dict[str, Any]) -> Any:
    """Replace every ``{"$ref": "#/$defs/X"}`` with a deep copy of ``defs[X]``.

    Providers receive a single self-contained JSON schema per tool; pydantic's
    nested-model output uses ``$defs`` + ``$ref`` which many backends reject
    and which local models simply never see. Sibling keys on the ``$ref``
    node (e.g. ``description``) are preserved and override the definition's.
    """
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/$defs/"):
            target = defs.get(ref.removeprefix("#/$defs/"))
            if target is not None:
                merged = dict(_inline_refs(target, defs))
                merged.update({k: v for k, v in node.items() if k != "$ref"})
                return merged
        return {k: _inline_refs(v, defs) for k, v in node.items()}
    if isinstance(node, list):
        return [_inline_refs(v, defs) for v in node]
    return node


def _clean_spec(spec: dict[str, Any]) -> None:
    any_of = spec.get("anyOf")
    if isinstance(any_of, list):
        non_null = [b for b in any_of if b.get("type") != "null"]
        if len(non_null) == 1:
            spec.pop("anyOf")
            spec.update(non_null[0])
    spec.pop("title", None)
    if "default" in spec and spec["default"] is None:
        spec.pop("default")
    for sub in spec.get("properties", {}).values():
        if isinstance(sub, dict):
            _clean_spec(sub)
    items = spec.get("items")
    if isinstance(items, dict):
        _clean_spec(items)


def _schema_from_model(model: type[BaseModel]) -> dict[str, Any]:
    raw = model.model_json_schema()
    defs = raw.pop("$defs", None) or raw.pop("definitions", None) or {}
    raw = _inline_refs(raw, defs)
    raw.pop("title", None)
    raw.pop("$defs", None)
    raw.pop("definitions", None)
    for spec in raw.get("properties", {}).values():
        _clean_spec(spec)
    raw.setdefault("required", [])
    return raw


def tool(
    *,
    description: str,
    args: type[BaseModel] | None = None,
    parallel_safe: bool = False,
    configured: Callable[[Config], bool] | None = None,
):
    """Register a function as a callable tool. ``args`` is a pydantic model whose
    fields define the tool's JSON schema; pass ``None`` for zero-argument tools.
    ``parallel_safe=True`` marks a read-only tool that may run concurrently with
    other parallel-safe calls from the same model round (never sent to providers).
    ``configured`` hides the tool until the config it needs is present."""
    parameters = _schema_from_model(args) if args is not None else _EMPTY_PARAMETERS

    def decorator[F: _ToolFunction](func: F) -> F:
        TOOLS[func.__name__] = Tool(
            func=func,
            schema={
                "type": "function",
                "function": {
                    "name": func.__name__,
                    "description": description,
                    "parameters": parameters,
                },
            },
            args_model=args,
            parallel_safe=parallel_safe,
            configured=configured,
        )
        log.debug(
            "registry: tool registered name=%s (total=%d)", func.__name__, len(TOOLS)
        )
        return func

    return decorator

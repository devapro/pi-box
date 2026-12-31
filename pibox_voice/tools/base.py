"""What a group of tools consists of. A new tool is one method: its schema stands right above it."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class Photo:
    """A result that the model has to see. The note goes before the picture."""
    jpeg: bytes
    note: str


def tool(about: str, required: tuple[str, ...] = (), /, **properties: dict) -> Callable:
    """Offer an async method of a ToolGroup to the model, under the name of the method.

    It returns text, a Photo or anything that fits into JSON. ToolError is a refusal that the model can explain.
    """
    def mark(method: Callable) -> Callable:
        method.schema = {"name": method.__name__, "description": about,
                         "inputSchema": {"type": "object", "properties": properties, "required": list(required)}}
        return method
    return mark


def text(description: str, **extra) -> dict:
    return {"type": "string", "description": description, **extra}


class ToolGroup:
    prompt = ""  # what the model must know besides the schemas; it is a part of the instructions for every question

    def tools(self) -> list[Callable[..., Awaitable]]:
        """In the order of the source: the model sees them so."""
        return [getattr(self, name) for name, item in vars(type(self)).items() if hasattr(item, "schema")]

    async def close(self) -> None:
        """Stop what the tools have left running."""

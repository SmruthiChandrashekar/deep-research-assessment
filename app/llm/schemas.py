"""Base class for schemas the model must fill (structured output)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class StrictModel(BaseModel):
    """Unknown fields are rejected. A model that echoes the JSON Schema back
    (``{"properties": …}``) or invents keys then fails validation and gets one
    repair attempt, instead of silently parsing as an empty answer."""

    model_config = ConfigDict(extra="forbid")

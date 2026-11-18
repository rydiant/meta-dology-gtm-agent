"""Validation for stored candidate data and the selected verifier contract."""

from __future__ import annotations

from typing import Any

def validate_provider_inputs(spec, inputs: dict[str, Any]) -> bool:
    if set(inputs) - set(spec.required_inputs) - set(spec.optional_inputs):
        return False
    return all(isinstance(inputs.get(name), str) and bool(inputs[name].strip())
               for name in spec.required_inputs)

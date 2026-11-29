"""Schema of an AI failure analysis.

The AI returns JSON constrained by ``FAILURE_ANALYSIS_SCHEMA`` (structured
outputs), and the reply is then validated again with ``FailureAnalysisOutput``
before anything is stored. Anything that does not fit is rejected as a handled
error. The analysis is advisory text only: it has no field that could carry a
test status, a count or any other outcome.
"""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

Confidence = Literal["high", "medium", "low"]
# "evidence": directly supported by the recorded result; "hypothesis": plausible but unverified.
Basis = Literal["evidence", "hypothesis"]

ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class LikelyCause(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cause: ShortText
    confidence: Confidence
    basis: Basis
    reasoning: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] = ""


class FailureAnalysisOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    likely_causes: list[LikelyCause] = Field(max_length=8)
    confirmed_evidence: list[ShortText] = Field(max_length=12)
    possible_explanations: list[ShortText] = Field(max_length=10)
    suggested_actions: list[ShortText] = Field(min_length=1, max_length=10)
    spec_mismatches: list[ShortText] = Field(max_length=10)


def _string_list() -> dict[str, Any]:
    return {"type": "array", "items": {"type": "string"}}


# Structural constraints only; lengths and counts are enforced by FailureAnalysisOutput.
FAILURE_ANALYSIS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "likely_causes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "cause": {"type": "string"},
                    "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                    "basis": {"type": "string", "enum": ["evidence", "hypothesis"]},
                    "reasoning": {"type": "string"},
                },
                "required": ["cause", "confidence", "basis", "reasoning"],
                "additionalProperties": False,
            },
        },
        "confirmed_evidence": _string_list(),
        "possible_explanations": _string_list(),
        "suggested_actions": _string_list(),
        "spec_mismatches": _string_list(),
    },
    "required": [
        "summary",
        "likely_causes",
        "confirmed_evidence",
        "possible_explanations",
        "suggested_actions",
        "spec_mismatches",
    ],
    "additionalProperties": False,
}

"""Literal per-input outcome rows shared by understanding and session surfaces."""
from __future__ import annotations

from collections.abc import Sequence

from ..domain import DomainWarning
from ..services.source_evidence import ObservedSource
from ..services.understanding import UnderstandInputOutcome, UnderstandingOutcome, input_detail_label, input_id_label
from ..services.web_urls import observed_http_url
from .literal_text import literal_observed_label


def render_understanding_inputs(
    outcomes: Sequence[UnderstandInputOutcome], *, sources: Sequence[ObservedSource] = (),
    warnings: Sequence[DomainWarning] = (),
) -> str:
    if not outcomes:
        return ""
    incomplete = any(warning.code == "analysis_not_completed" for warning in warnings)
    lines = ["Inputs:"]
    for outcome in outcomes:
        kind = literal_observed_label(outcome.kind, limit=128, shortened=" … [kind shortened]") or "(unknown kind)"
        line = f"- [{input_id_label(outcome.id)}] {kind}: {outcome.outcome.value}"
        if outcome.detail:
            uri = outcome.artifact.uri if outcome.artifact is not None else None
            detail = ((observed_http_url(uri) or "URI unavailable for display")
                      if uri and outcome.detail == uri else input_detail_label(outcome.detail))
            line += f" ({detail})"
        receipt = outcome.acknowledgment
        if outcome.outcome is UnderstandingOutcome.ANALYZED and receipt is not None:
            line += {"explicit_marker": " [explicit marker]",
                     "sole_submitted_input": " [sole submitted input; implicit]"}.get(
                         receipt.basis, " [acknowledgment basis unverified]")
            if receipt.source_role is not None:
                line += " [matching source observed; access not independently verified]"
        elif outcome.outcome is UnderstandingOutcome.ACCEPTED:
            if (outcome.artifact is not None and outcome.artifact.uri and not any(
                    source.url == outcome.artifact.uri and source.role in {"citation", "source_attribution"}
                    for source in sources)):
                line += " [remote access unverified]"
            elif incomplete:
                line += " [analysis incomplete]"
            else:
                line += " [individual acknowledgment unobserved]"
        lines.append(line)
    return "\n".join(lines)

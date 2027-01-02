"""Compose legacy analysis prose from the same classified answer and observations."""
from __future__ import annotations

from pathlib import Path

from ..domain import ArtifactResultData, CleanupObservation, CleanupState, DomainResult
from ..services.file_analysis_projection import AnalysisPresentationChanged, AnalysisProjection
from .literal_text import literal_media_label
from .source_text import source_footer


def analysis_display(
    projection: AnalysisProjection, body: str, *, file_path: str | None, failure_message: str,
) -> tuple[str, int]:
    """Return the first visible block and exact codepoint offset of its answer.

    The compatibility formatter may add media and chat metadata after the
    selected text. It must not substitute different text for that answer.
    """
    state = projection.observation.state
    offset = 0
    if state == "answer_observed":
        answer = projection.answer
        if body != answer and not body.startswith(answer + "\n\n"):
            raise AnalysisPresentationChanged("Legacy formatter changed selected answer")
        prefix = (f"✅ Successfully analyzed {literal_media_label(Path(file_path).name)}\n\n"
                  if file_path is not None else "")
        text = prefix + body + source_footer(projection.evidence.sources)
        offset = len(prefix)
        if file_path is not None:
            text += "\n\nLocal input location verified; content access not independently verified."
        elif projection.observation.source_role:
            text += "\n\nMatching structured source observed; remote content access not independently verified."
    elif state == "queued":
        text = "Analysis is queued; a completed analysis was not observed."
        if body:
            text += "\n\n" + body
    elif state == "output_only":
        text = "Media output observed; no textual analysis was returned."
        if body:
            text += "\n\n" + body
        text += source_footer(projection.evidence.sources)
    else:
        text = analysis_failure_text(failure_message, projection.result)
        if projection.observation.output_artifact_count:
            text += "\n\nOutput locators were observed, but they do not establish a completed analysis."
            if body:
                text += "\n\n" + body
    return text, offset


def analysis_failure_text(prefix: str, result: DomainResult[ArtifactResultData]) -> str:
    """Keep the legacy localized prefix and expose the same safe typed reason."""
    error = result.error
    return prefix + (f"\n{error.code.value}: {error.message}" if error is not None else "")


def analysis_warnings_text(text: str, result: DomainResult[ArtifactResultData]) -> str:
    """Warnings must be visible after cleanup has finished, not only in metadata."""
    notes: list[str] = []
    for warning in result.warnings:
        # These are local typed diagnostics, never raw SDK exception messages.
        if warning.message not in notes:
            notes.append(warning.message)
    cleanup = result.meta.details.get("cleanup")
    if isinstance(cleanup, CleanupObservation) and cleanup.state is CleanupState.PENDING:
        notes.append("Cleanup scheduled; deletion not yet verified.")
    return text + ("\n\nAnalysis notes:\n" + "\n".join(notes) if notes else "")

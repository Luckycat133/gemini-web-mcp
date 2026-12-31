"""Use the client's real request ContextVars on both sides of the core split."""

try:
    from gemini_web_core.thinking_request_options import _candidate_evidence, _web_request
except ModuleNotFoundError as exc:
    # Core 0.1.22 keeps both variables in the client. Propagate nested import failures.
    if exc.name != "gemini_web_core.thinking_request_options":
        raise
    from gemini_web_core.thinking_client import _candidate_evidence, _web_request

__all__ = ["_candidate_evidence", "_web_request"]

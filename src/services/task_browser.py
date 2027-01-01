"""Bounded Task browser screenshots and explicit, non-replayed inputs."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import asyncio
from dataclasses import dataclass, replace
import re
from typing import Any, cast

from ..domain import DomainErrorCode, DomainResult, DomainWarning
from ..domain.task_browser import TaskBrowserObservation
from gemini_web_core.infrastructure.account_identity import current_account_key
from ..infrastructure.browser_action_store import BrowserActionStore
from ..infrastructure.task_browser import browser_client_matches
from .browser_frame_storage import persist_browser_frame, verify_browser_frame
from gemini_web_core.services.deadlines import await_before_deadline
from .task_browser_sessions import pooled_task_browser_connection

_CID = re.compile(r'c_[A-Za-z0-9_-]{1,254}\Z')
_RID = re.compile(r'r_[A-Za-z0-9_-]{1,254}\Z')
_RCID = re.compile(r'rc_[A-Za-z0-9_-]{1,253}\Z')
_ACTION = re.compile(r'[A-Za-z0-9_-]{20,128}\Z')
_HASH = re.compile(r'[0-9a-f]{64}\Z')
_OBSERVATION_TIMEOUT = 150.0
_KEYS = frozenset({'Enter', 'Tab', 'Escape', 'Backspace', 'Delete', 'ArrowLeft', 'ArrowRight', 'ArrowUp',
                   'ArrowDown', 'Home', 'End', 'PageUp', 'PageDown', 'Space', 'Ctrl+l', 'Ctrl+a', 'Ctrl+r',
                   'Alt+Left', 'Alt+Right'})


class _InvalidBrowserInput(ValueError):
    """A fixed local validation message, never raw input content."""


def _validate_input(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _InvalidBrowserInput('browser_input.kind must be click, scroll, key or type.')
    value = dict(value)
    if value.get('kind') not in {'click', 'scroll', 'key', 'type'}:
        raise _InvalidBrowserInput('browser_input.kind must be click, scroll, key or type.')
    kind = value['kind']
    allowed = {'click': {'kind', 'x', 'y', 'button'}, 'scroll': {'kind', 'x', 'y', 'steps'},
               'key': {'kind', 'key'}, 'type': {'kind', 'text'}}[kind]
    if not set(value) <= allowed:
        raise _InvalidBrowserInput('Unknown or inapplicable browser input fields.')
    if kind in {'click', 'scroll'}:
        if any(type(value.get(key)) is not int or not 0 <= value[key] < 4096 for key in ('x', 'y')):
            raise _InvalidBrowserInput('Browser coordinates must be exact integers inside the screenshot.')
    if kind == 'click' and value.get('button', 'left') not in {'left', 'right', 'middle'}:
        raise _InvalidBrowserInput('Unknown mouse button.')
    if kind == 'scroll' and (type(value.get('steps')) is not int or not 1 <= abs(value['steps']) <= 10):
        raise _InvalidBrowserInput('scroll steps must be a nonzero integer between -10 and 10.')
    if kind == 'key' and value.get('key') not in _KEYS:
        raise _InvalidBrowserInput('Unknown browser key.')
    if kind == 'type' and (not isinstance(value.get('text'), str) or not 1 <= len(value['text']) <= 2048
                           or any(ord(char) < 32 and char not in '\n\t' or 0xD800 <= ord(char) <= 0xDFFF for char in value['text'])):
        raise _InvalidBrowserInput('Browser text must contain 1 to 2048 valid characters.')
    return dict(value)


@dataclass(frozen=True)
class TaskBrowserDependencies:
    client_initializer: Callable[[], Awaitable[Any]]
    client_provider: Callable[[], Any]
    read_turn: Callable[..., Awaitable[dict[str, Any] | None]]
    read_task: Callable[[Any, str], Awaitable[dict[str, Any] | None]]
    connection: Any = pooled_task_browser_connection
    account_key: Callable[[], str | None] = current_account_key


class _BrowserAccountChanged(RuntimeError):
    pass


class _ObservationExpired(TimeoutError):
    pass


@dataclass
class _Observation:
    """One call's authority and receipt, even if a dependency ignores cancellation."""

    chat_id: str
    owner: str | None
    deadline: float
    response_id: str = ""
    candidate_id: str = ""
    action_id: str | None = None
    action_state: str | None = None
    input_sent: bool | None = False
    client: Any = None
    stopped: bool = False
    receipt: DomainResult[TaskBrowserObservation] | None = None

    def check_time(self) -> None:
        if self.stopped or asyncio.get_running_loop().time() >= self.deadline:
            raise _ObservationExpired("The browser observation deadline expired.")

    def remember(self, result: DomainResult[TaskBrowserObservation]) -> DomainResult[TaskBrowserObservation]:
        self.receipt = result
        return result


class TaskBrowserService:
    def __init__(self, dependencies: TaskBrowserDependencies, *, store: BrowserActionStore | None = None):
        self.dependencies = dependencies
        self.store = store or BrowserActionStore()

    def _owner_current(self, scope: _Observation) -> bool:
        return bool(scope.owner and self.dependencies.account_key() == scope.owner)

    def _fence(self, scope: _Observation) -> None:
        if not self._owner_current(scope) or (scope.client is not None and not browser_client_matches(scope.client, scope.owner or "")):
            raise _BrowserAccountChanged()
        scope.check_time()

    def _mark_unknown(self, scope: _Observation) -> tuple[DomainWarning, ...]:
        # The persisted claim is consumed even after cancellation or a lost
        # checkpoint. Never write the previous account's ledger after drift.
        if (scope.action_state is None or scope.action_state == "verified"
                or scope.action_state == "outcome_unverified" or not scope.action_id
                or not self._owner_current(scope) or not scope.owner):
            return ()
        try:
            if self.store.finish(scope.owner, scope.action_id, state="outcome_unverified"):
                scope.action_state = "outcome_unverified"
                return ()
        except Exception:
            pass
        return (DomainWarning(code="browser_action_checkpoint_unverified",
                              message="The consumed action's final checkpoint is unverified; do not repeat the input."),)

    @staticmethod
    def _close_unverified(result: DomainResult[TaskBrowserObservation]) -> DomainResult[TaskBrowserObservation]:
        return replace(result, warnings=(*result.warnings, DomainWarning(
            code="browser_connection_close_unverified",
            message="The observed frame/action receipt remains valid, but viewer teardown was not verified.",
        )))

    def _unknown(self, scope: _Observation, message: str, *, code: DomainErrorCode = DomainErrorCode.VERIFICATION_FAILED,
                 details: dict[str, Any] | None = None) -> DomainResult[TaskBrowserObservation]:
        warnings = self._mark_unknown(scope)
        return DomainResult.failure(code, message, data=TaskBrowserObservation(
            scope.chat_id, scope.response_id, scope.candidate_id, "outcome_unverified",
            action_id=scope.action_id, action_state=scope.action_state, input_sent=scope.input_sent,
        ), warnings=warnings, verification_status="browser_unverified", details=details)

    def _duplicate(self, scope: _Observation, previous: dict[str, Any]) -> DomainResult[TaskBrowserObservation]:
        state = previous.get("state")
        # Old incomplete receipts are still consumed, but not evidence that
        # the post-input frame was saved for this exact candidate.
        artifact = previous.get("artifact_id")
        if (state not in ("claimed", "dispatched", "outcome_unverified", "verified")
                or state == "verified" and (not isinstance(artifact, str) or not artifact
                                            or previous.get("candidate_id") != scope.candidate_id)):
            state = "outcome_unverified"
        return DomainResult.success(TaskBrowserObservation(
            scope.chat_id, scope.response_id, scope.candidate_id, "duplicate",
            action_id=scope.action_id, action_state=state, input_sent=False,
        ), warnings=(DomainWarning(code="browser_action_consumed",
             message="This action ID was already consumed; this call sent no input. Its previous outcome applies only to the original request."),),
            verification_status="browser_input_not_repeated")

    async def observe(self, chat_id: str, **arguments: Any) -> DomainResult[TaskBrowserObservation]:
        # Freeze the validated primitive fields before the first scheduling
        # boundary. Neither a caller mutation nor a connection retry may
        # change the explicitly requested input.
        if arguments.get("browser_input") is not None:
            try:
                arguments["browser_input"] = _validate_input(arguments["browser_input"])
            except _InvalidBrowserInput as error:
                return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, str(error))
            except (ValueError, TypeError):
                return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "Invalid browser input.")
        scope = _Observation(chat_id, self.dependencies.account_key(),
                             asyncio.get_running_loop().time() + _OBSERVATION_TIMEOUT)

        async def observe_before_dispatch() -> DomainResult[TaskBrowserObservation]:
            for attempt in range(3):
                scope.check_time()
                if scope.owner is not None and not self._owner_current(scope):
                    return self._account_failure()
                result = await self._observe(chat_id, _scope=scope, **arguments)
                diagnostics = result.meta.details
                transient = (not result.ok and result.data is not None and result.data.action_state is None
                             and result.data.input_sent is False and scope.action_state is None
                             and diagnostics.get("phase") in {"connect", "capture_frame"}
                             and diagnostics.get("error_type") in {"IncompleteReadError", "TimeoutError", "ConnectionError"})
                if not transient or attempt == 2:
                    return result
                # Retry only before any claim or user input. Each attempt
                # obtains fresh Task and native turn identity.
                await asyncio.sleep(2)
            raise AssertionError("unreachable browser observation retry")

        try:
            result = await await_before_deadline(observe_before_dispatch(), timeout=_OBSERVATION_TIMEOUT)
        except TimeoutError:
            scope.stopped = True
            if scope.owner is not None and not self._owner_current(scope):
                return self._account_failure()
            result = (self._close_unverified(scope.receipt) if scope.receipt is not None else
                      self._unknown(scope, "The browser deadline expired; a claimed action must not be repeated."))
        except asyncio.CancelledError:
            scope.stopped = True
            self._mark_unknown(scope)
            raise
        scope.stopped = True
        if scope.owner is not None and (not self._owner_current(scope)
                or scope.client is not None and not browser_client_matches(scope.client, scope.owner)):
            return self._account_failure()
        return cast(DomainResult[TaskBrowserObservation], result)

    async def _observe(self, chat_id: str, *, response_id: str | None = None, candidate_id: str | None = None,
                       browser_input: dict[str, Any] | None = None, action_id: str | None = None,
                       expected_frame_sha256: str | None = None, known_frame_sha256: str | None = None,
                       _scope: _Observation) -> DomainResult[TaskBrowserObservation]:
        scope = _scope
        if not isinstance(chat_id, str) or not _CID.fullmatch(chat_id):
            return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "An exact Task c_ ID is required.")
        if (response_id is not None and (not isinstance(response_id, str) or not _RID.fullmatch(response_id))
                or candidate_id is not None and (not isinstance(candidate_id, str) or not _RCID.fullmatch(candidate_id))):
            return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "Invalid Task response or candidate ID.")
        if bool(response_id) != bool(candidate_id):
            return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "Provide both exact response and candidate IDs.")
        if known_frame_sha256 is not None and (
            browser_input is not None or not isinstance(known_frame_sha256, str) or not _HASH.fullmatch(known_frame_sha256)
        ):
            return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT,
                                        "known_frame_sha256 must be a SHA-256 digest for observation without input.")
        if browser_input is not None:
            if not response_id or not candidate_id or not isinstance(action_id, str) or not _ACTION.fullmatch(action_id):
                return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT,
                                            "Browser input requires the screenshot response/candidate and a unique action_id.")
            if not isinstance(expected_frame_sha256, str) or not _HASH.fullmatch(expected_frame_sha256):
                return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "Browser input requires the screenshot frame hash.")
        elif action_id is not None or expected_frame_sha256 is not None:
            return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "Input metadata requires browser_input.")

        scope.response_id, scope.candidate_id = response_id or "", candidate_id or ""
        scope.action_id = action_id
        scope.receipt = None
        scope.client = None  # a pre-dispatch retry acquires the newly initialized transport
        phase = "initialize"
        try:
            await await_before_deadline(self.dependencies.client_initializer(), timeout=60)
            now = self.dependencies.account_key()
            if not now or scope.owner is not None and scope.owner != now:
                raise _BrowserAccountChanged()
            scope.owner = now
            self._fence(scope)
            client = self.dependencies.client_provider()
            if client is None:
                raise _BrowserAccountChanged()
            scope.client = client
            self._fence(scope)

            phase = "action_lookup"
            if browser_input is not None and action_id is not None:
                previous = self.store.read(now, action_id)
                self._fence(scope)
                if previous is not None:
                    if previous.get("candidate_id") is not None and previous["candidate_id"] != candidate_id:
                        return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "The action ID belongs to another candidate.")
                    if (previous["chat_id"], previous["response_id"], previous["action"], previous["expected_frame_sha256"]) != (
                            chat_id, response_id, browser_input["kind"], expected_frame_sha256):
                        return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "The browser action ID belongs to another request.")
                    return self._duplicate(scope, previous)

            phase = "read_task"
            task = await await_before_deadline(self.dependencies.read_task(client, chat_id), timeout=30)
            self._fence(scope)
            status = task.get("upstream_status") if isinstance(task, dict) and task.get("chat_id") == chat_id else None
            # A bool is not a verified status integer.
            if type(status) is not int:
                status = None
            if browser_input is not None and status not in {3, 5}:
                return DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE,
                                            "Input requires a Task verified as completed or waiting for input; exclusive takeover is unavailable.",
                                            verification_status="browser_task_not_quiescent")
            phase = "read_turn"
            observed = await await_before_deadline(self.dependencies.read_turn(
                client, chat_id, response_id, candidate_id), timeout=60)
            self._fence(scope)
            if not observed or observed.get("chat_id") != chat_id:
                raise ValueError("The exact Task browser response is unavailable.")
            candidate = observed.get("candidate")
            rid = observed.get("response_id")
            if (not isinstance(candidate, list) or not candidate or not isinstance(rid, str)
                    or not _RID.fullmatch(rid) or not isinstance(candidate[0], str) or not _RCID.fullmatch(candidate[0])
                    or observed.get("candidate_id") not in (None, candidate[0])
                    or response_id is not None and rid != response_id
                    or candidate_id is not None and candidate[0] != candidate_id):
                raise ValueError("The browser response identity did not match.")
            candidate_id = candidate[0]
            scope.response_id, scope.candidate_id = rid, candidate_id

            phase = "connect"
            async with self.dependencies.connection(client, observed) as rfb:
                self._fence(scope)
                phase = "capture_frame"
                raw = await await_before_deadline(rfb.screenshot_png(), timeout=30)
                self._fence(scope)
                before = verify_browser_frame(raw, dimensions=(rfb.width, rfb.height))
                self._fence(scope)
                if browser_input is not None:
                    if before.sha256 != expected_frame_sha256:
                        phase = "save_frame"
                        artifact = persist_browser_frame(before, chat_id, rid, candidate_id, now,
                            self.store.path, guard=lambda: self._fence(scope))
                        return scope.remember(DomainResult.failure(DomainErrorCode.VERIFICATION_FAILED,
                            "The browser frame changed; inspect the new screenshot before sending a new action.",
                            data=TaskBrowserObservation(chat_id, rid, candidate_id, "frame_changed", before.sha256, (artifact,)),
                            verification_status="browser_frame_changed"))
                    if browser_input["kind"] in {"click", "scroll"} and (
                            browser_input["x"] >= before.width or browser_input["y"] >= before.height):
                        return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "The coordinates are outside the current frame.")
                    phase = "read_task_before_input"
                    fresh = await await_before_deadline(self.dependencies.read_task(client, chat_id), timeout=30)
                    self._fence(scope)
                    if not fresh or fresh.get("chat_id") != chat_id or type(fresh.get("upstream_status")) is not int or fresh["upstream_status"] != status:
                        return DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE, "The Task state changed before input.")
                    if (rfb.width, rfb.height) != (before.width, before.height):
                        return DomainResult.failure(DomainErrorCode.VERIFICATION_FAILED, "The browser framebuffer changed before input.")
                    phase = "claim"
                    self._fence(scope)
                    claim = self.store.claim(account_key=now, chat_id=chat_id, response_id=rid, action_id=action_id or "",
                                             action=browser_input["kind"], expected_frame_sha256=expected_frame_sha256 or "",
                                             candidate_id=candidate_id)
                    if claim["new"]:
                        scope.action_state = "claimed"
                    self._fence(scope)
                    if not claim["new"]:
                        return scope.remember(self._duplicate(scope, claim))
                    phase = "dispatch"
                    if not self.store.finish(now, action_id or "", state="dispatched"):
                        raise RuntimeError("The browser input dispatch checkpoint was not saved.")
                    scope.action_state = "dispatched"
                    self._fence(scope)
                    # No await between the durable dispatch checkpoint, the
                    # final current-account/deadline fence, and one input.
                    scope.input_sent = None
                    kind = browser_input["kind"]
                    if kind == "click":
                        rfb.click(browser_input["x"], browser_input["y"], browser_input.get("button", "left"))
                    elif kind == "scroll":
                        rfb.scroll(browser_input["x"], browser_input["y"], browser_input["steps"])
                    elif kind == "key":
                        rfb.key(browser_input["key"])
                    else:
                        rfb.type_text(browser_input["text"])
                    scope.input_sent = True
                    phase = "capture_after_input"
                    raw = await await_before_deadline(rfb.screenshot_png(), timeout=30)
                    self._fence(scope)
                    frame = verify_browser_frame(raw, dimensions=(rfb.width, rfb.height))
                else:
                    frame = before
                    if known_frame_sha256 == frame.sha256:
                        return scope.remember(DomainResult.success(TaskBrowserObservation(
                            chat_id, rid, candidate_id, "frame_unchanged",
                            frame_sha256=frame.sha256, upstream_status=status,
                        ), verification_status="browser_frame_hash_matched"))
                phase = "save_frame"
                self._fence(scope)
                artifact = persist_browser_frame(frame, chat_id, rid, candidate_id, now,
                    self.store.path, guard=lambda: self._fence(scope))
                if scope.action_state is not None:
                    if not self.store.finish(now, action_id or "", state="verified", artifact_id=artifact.id):
                        raise RuntimeError("The browser input verification checkpoint was not saved.")
                    scope.action_state = "verified"
                    self._fence(scope)
                return scope.remember(DomainResult.success(TaskBrowserObservation(
                    chat_id, rid, candidate_id, "input_sent" if scope.action_state else "frame_ready",
                    frame.sha256, (artifact,), action_id, scope.action_state, scope.input_sent, status),
                    warnings=(DomainWarning(code="browser_effect_unverified", message="Input was dispatched and a subsequent frame saved; website effects need independent verification."),) if scope.action_state else (),
                    verification_status="browser_input_sent_frame_observed" if scope.action_state else "browser_frame_verified"))
        except _BrowserAccountChanged:
            return self._account_failure()
        except asyncio.CancelledError:
            self._mark_unknown(scope)
            raise
        except Exception as exc:
            if scope.owner and (not self._owner_current(scope)
                    or scope.client is not None and not browser_client_matches(scope.client, scope.owner)):
                return self._account_failure()
            if scope.receipt is not None:
                return self._close_unverified(scope.receipt)
            code = DomainErrorCode.CAPABILITY_UNAVAILABLE if getattr(exc, "code", "") == "CAPABILITY_UNAVAILABLE" else DomainErrorCode.VERIFICATION_FAILED
            message = ("Install gemini-web-mcp[browser-control] for remote browser access." if code is DomainErrorCode.CAPABILITY_UNAVAILABLE
                       else "The Task browser observation or input could not be verified; do not repeat a claimed action.")
            diagnostics: dict[str, Any] = {"phase": phase, "error_type": type(exc).__name__}
            if isinstance(exc, asyncio.IncompleteReadError):
                diagnostics.update(read_expected_bytes=exc.expected, read_received_bytes=len(exc.partial))
            return self._unknown(scope, message, code=code, details=diagnostics)

    @staticmethod
    def _account_failure() -> DomainResult[TaskBrowserObservation]:
        return DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "The Task browser account changed or is unavailable.",
                                    verification_status="account_mismatch")

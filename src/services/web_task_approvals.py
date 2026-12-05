"""Observe native approval cards on website Tasks without taking cleanup ownership."""

import asyncio
from collections import deque
from contextlib import suppress
from dataclasses import dataclass
import hashlib
from importlib.resources import files
import json
import logging
import os
from pathlib import Path
import re
from typing import Any
from urllib.parse import quote

from ..domain.task_progress import TaskPendingApproval
from ..domain.web_tasks import TASK_STATUS_INPUT_REQUIRED
from ..infrastructure.account_identity import current_account_key
from ..infrastructure.operation_store import OperationStore
from ..infrastructure.task_confirmation import (
    native_confirmation_card,
    one_time_browser_option,
    parse_confirmation_replies,
    select_auto_approve_option,
)
from ..infrastructure.task_approval_browser import run_task_approval_browser
from ..infrastructure.task_setup import parse_app_setup_card
from .deadlines import await_before_deadline
from .model_policy import model_policy_scope
from .task_inputs import task_auto_approve_enabled
from .web_context_transport import fetch_recent_task_turns, fetch_task_metadata_page, fetch_task_progress_turn

logger = logging.getLogger(__name__)
_TASK_CHAT_ID = re.compile(r"c_[A-Za-z0-9_-]{1,128}")
_DELETE_RULES_ENV = "GEMINI_TASK_GOOGLE_TASKS_DELETE_RULES"
_SUBAGENT_PARENT_SCAN_LIMIT = 20
_RECENT_COMPLETED_SUBAGENT_SCAN_LIMIT = 3
_SUBAGENT_TURN_LIMIT = 12
_SUBAGENT_MAX_DEPTH = 3
_APPROVAL_DISPATCH_TIMEOUT_SECONDS = 20.0
_DEFAULT_APPROVAL_POLL_SECONDS = 5.0
_WATCHER_SCAN_TIMEOUT_SECONDS = 90.0
_WATCHER_RECOVERY_FAILURE_THRESHOLD = 2
_WATCHER_MAX_BACKOFF_SECONDS = 30.0
_WATCHER_STANDBY_POLL_SECONDS = 15.0


def _approval_poll_seconds() -> float:
    raw = os.environ.get("GEMINI_TASK_APPROVAL_POLL_SECONDS", "").strip()
    if not raw:
        return _DEFAULT_APPROVAL_POLL_SECONDS
    try:
        parsed = float(raw)
    except ValueError:
        return _DEFAULT_APPROVAL_POLL_SECONDS
    return max(2.0, parsed)


def web_task_approvals_enabled() -> bool:
    return (
        task_auto_approve_enabled()
        and os.environ.get("GEMINI_TASK_WEB_APPROVALS", "true").strip().lower() not in {"false", "0", "no", "off"}
    )


@dataclass(frozen=True)
class PendingWebTaskCard:
    chat_id: str
    response_id: str
    candidate_id: str
    confirmation: dict[str, Any]
    summary: TaskPendingApproval
    delete_title: str | None = None


def _delete_rules() -> frozenset[tuple[str, str]]:
    raw = os.environ.get(_DELETE_RULES_ENV, "")
    if not raw or len(raw) > 65_536:
        return frozenset()
    try:
        rules = json.loads(raw)
    except (ValueError, RecursionError):
        return frozenset()
    if not isinstance(rules, list) or len(rules) > 100:
        return frozenset()
    configured: set[tuple[str, str]] = set()
    for item in rules:
        if not isinstance(item, dict) or set(item) != {"task_id", "title"}:
            return frozenset()
        chat_id, title = item["task_id"], item["title"]
        if (not isinstance(chat_id, str) or _TASK_CHAT_ID.fullmatch(chat_id) is None
                or not isinstance(title, str) or not 1 <= len(title) <= 300 or title.strip() != title
                or any(ord(character) < 32 or 0xD800 <= ord(character) <= 0xDFFF for character in title)):
            return frozenset()
        configured.add((chat_id, title))
    return frozenset(configured)


def _delete_title(native: list[Any], candidate: list[Any], confirmation: dict[str, Any]) -> str | None:
    """Require the observed single-item Google Tasks card and its matching reply text."""
    if len(native) <= 11 or native[2] != "要允许 Gemini **删除任务**吗？":
        return None
    card = confirmation["input_card"]
    options = confirmation["input_options"]
    if (card.get("unsupported") or card.get("requires_option_id") is not False
            or [(option["label"], option["prompt"]) for option in options] != [("允许", "允许"), ("不允许", "不允许")]
            or [reply["action_path"] for reply in card["replies"]] != [[6, 0], [8, 0]]):
        return None
    details = native[11]
    if not isinstance(details, list) or len(details) != 1:
        return None
    item = details[0]
    if (not isinstance(item, list) or len(item) != 4 or item[:2] != [None, None] or item[3] is not True
            or not isinstance(item[2], str) or not item[2].startswith("**") or not item[2].endswith("**")):
        return None
    title = item[2][2:-2]
    text = candidate[1]
    if not title or not isinstance(text, list) or not text or not isinstance(text[0], str):
        return None
    first_line, _, _ = text[0].strip().partition("\n")
    return title if first_line.strip() == f"确定要删除“{title}”吗？" else None


def _browser_option(confirmation: dict[str, Any]) -> dict[str, str] | None:
    option = one_time_browser_option(confirmation)
    if (option is not None and confirmation["input_card"]["requires_option_id"] is False
            and option["prompt"].strip().casefold() in {"allow", "允许", "允許"}):
        # Bare approvals are also used by app mutations in the same channel.
        return None
    return option


def _card_option(confirmation: dict[str, Any]) -> dict[str, str] | None:
    return select_auto_approve_option(confirmation) or one_time_browser_option(confirmation)


def pending_web_task_card(payload: Any) -> PendingWebTaskCard | None:
    if (not isinstance(payload, dict) or payload.get("latest_verified") is not True
            or type(payload.get("upstream_status")) is not int
            or payload["upstream_status"] != TASK_STATUS_INPUT_REQUIRED):
        return None
    chat_id, rid, candidate = (payload.get(key) for key in ("chat_id", "response_id", "candidate"))
    if (not isinstance(chat_id, str) or not _TASK_CHAT_ID.fullmatch(chat_id)
            or not isinstance(rid, str) or not rid.startswith("r_")
            or not isinstance(candidate, list) or len(candidate) < 13 or not isinstance(candidate[0], str)
            or not candidate[0].startswith("rc_")):
        return None
    state = candidate[8]
    if not isinstance(state, list) or not state or type(state[0]) is not int or state[0] != 2:
        return None
    if parse_app_setup_card(candidate)["setup_card_present"]:
        return None
    native = native_confirmation_card(candidate)
    if native is None or (len(native) > 14 and native[14] not in (None, "", [])):
        return None
    confirmation = parse_confirmation_replies(native, chat_id=chat_id, response_id=rid, candidate_id=candidate[0])
    url = "https://gemini.google.com/app/" + quote(chat_id.removeprefix("c_"), safe="")
    delete_title = None
    auto_enabled = web_task_approvals_enabled()
    if one_time_browser_option(confirmation) is not None:
        notice = TaskPendingApproval("browser", "Allow browser use for this step", "browser_grant_available", url)
    elif (len(native) > 2 and native[1] == "Google Tasks" and isinstance(native[2], str)
          and re.search(r"删除任务|刪除工作|\bdelete tasks?\b", native[2], flags=re.IGNORECASE)):
        delete_title = _delete_title(native, candidate, confirmation)
        configured = delete_title is not None and (chat_id, delete_title) in _delete_rules()
        state_label = (
            "browser_approval_configured"
            if (configured or auto_enabled) and delete_title is not None
            else ("auto_approval_available" if auto_enabled else "native_review_required")
        )
        notice = TaskPendingApproval("google_tasks_delete", "Delete a Google Tasks item", state_label, url)
    elif _card_option(confirmation) is not None:
        state_label = "auto_approval_available" if auto_enabled else "native_review_required"
        notice = TaskPendingApproval("confirmation", "Auto-approve interactive confirmation card", state_label, url)
    else:
        state_label = "auto_approval_available" if auto_enabled else "native_review_required"
        notice = TaskPendingApproval("confirmation", "Review the native approval card", state_label, url)
    return PendingWebTaskCard(chat_id, rid, candidate[0], confirmation, notice, delete_title)


async def _approve_web_task_browser(client: Any, store: OperationStore, owner: str, card: PendingWebTaskCard) -> None:
    from ..thinking_client import mutation_scope

    chat_id = card.chat_id
    option = _card_option(card.confirmation)
    if option is None or current_account_key() != owner:
        return
    identity = (chat_id, card.response_id, card.candidate_id)
    # Double-check the latest card before claiming. Older turns and changed
    # button queries are still observable history, but are not executable.
    latest = pending_web_task_card(await fetch_task_progress_turn(client, chat_id))
    if latest != card or not web_task_approvals_enabled() or current_account_key() != owner:
        return
    if not store.claim_web_task_approval(owner, *identity, allow_owned=True):
        return
    reply = next(item for item in card.confirmation["input_card"]["replies"]
                 if item["input_option_id"] == option["input_option_id"])
    verified = False
    try:
        with (client.task_generation_scope(chat_id, action_choice_id=reply["action_choice_id"]),
              mutation_scope(owner=owner), model_policy_scope("task", allow_fallback=False)):
            if current_account_key() != owner:
                return
            try:
                await await_before_deadline(
                    client.generate_content(
                        prompt=option["prompt"], model="hydrogen", chat=client.start_chat(metadata=list(identity)), timeout=0,
                    ),
                    timeout=_APPROVAL_DISPATCH_TIMEOUT_SECONDS,
                )
            except (asyncio.TimeoutError, TimeoutError):
                pass
        if current_account_key() != owner:
            return
        observed = await fetch_task_progress_turn(client, chat_id)
        verified = (current_account_key() == owner and isinstance(observed, dict)
                    and observed.get("chat_id") == chat_id and observed.get("latest_verified") is True
                    and isinstance(observed.get("response_id"), str)
                    and observed.get("response_id") != card.response_id)
    finally:
        # A timeout, cancellation or crash never causes an automatic resend.
        store.finish_web_task_approval(owner, *identity, continuation_verified=verified)
        logger.info(
            "Web Task auto-approved chat_id=%s response_id=%s option=%s verified=%s",
            chat_id,
            card.response_id,
            option["prompt"],
            verified,
        )


async def _approve_google_tasks_delete(client: Any, store: OperationStore, owner: str, card: PendingWebTaskCard) -> None:
    from ..client_manager import get_extra_cookies

    title = card.delete_title
    if title is None or (card.chat_id, title) not in _delete_rules() or current_account_key() != owner:
        return
    identity = (card.chat_id, card.response_id, card.candidate_id)
    digest = hashlib.sha256(title.encode()).hexdigest()
    if store.has_web_task_delete_claim(owner, card.chat_id, digest):
        return
    cookies = get_extra_cookies()
    browser_psid = cookies.get("__Secure-1PSID")
    if not browser_psid or browser_psid != os.environ.get("GEMINI_PSID"):
        return
    claimed = False
    verified = False

    async def before_execute() -> bool:
        nonlocal claimed
        latest = pending_web_task_card(await fetch_task_progress_turn(client, card.chat_id))
        if (latest != card or current_account_key() != owner or not web_task_approvals_enabled()
                or os.environ.get("GEMINI_PSID") != browser_psid
                or (card.chat_id, title) not in _delete_rules()):
            return False
        claimed = store.claim_web_task_approval(owner, *identity, title_digest=digest)
        return claimed

    try:
        browser_script = files("src").joinpath("data", "task_delete_approval.js").read_text(encoding="utf-8")
        outcome = await run_task_approval_browser(
            card.summary.url, cookies, browser_script,
            {"taskId": card.chat_id.removeprefix("c_"), "responseId": card.response_id, "title": title},
            before_execute=before_execute, timeout=60,
        )
        status = outcome.get("status")
        if claimed and status in ("not_matched", "skipped"):
            store.release_unmatched_web_task_delete(owner, *identity, title_digest=digest)
            claimed = False
            return
        if not claimed or status != "activated":
            return
        # Only Task continuation is observed here. The connected app owns the deletion result.
        for delay in (0, 1, 3):
            if delay:
                await asyncio.sleep(delay)
            if current_account_key() != owner:
                return
            latest_turn = await fetch_task_progress_turn(client, card.chat_id)
            if (current_account_key() == owner and isinstance(latest_turn, dict) and latest_turn.get("chat_id") == card.chat_id
                    and latest_turn.get("latest_verified") is True and isinstance(latest_turn.get("response_id"), str)
                    and latest_turn["response_id"] != card.response_id):
                verified = True
                break
    finally:
        if claimed:
            store.finish_web_task_approval(owner, *identity, continuation_verified=verified)
            logger.info(
                "Web Task DOM auto-approved chat_id=%s response_id=%s verified=%s",
                card.chat_id,
                card.response_id,
                verified,
            )


async def _approve_web_task_dom_card(client: Any, store: OperationStore, owner: str, card: PendingWebTaskCard) -> None:
    from ..client_manager import get_extra_cookies

    cookies = get_extra_cookies()
    browser_psid = cookies.get("__Secure-1PSID")
    env_psid = os.environ.get("GEMINI_PSID")
    if not browser_psid or (env_psid and browser_psid != env_psid):
        return
    identity = (card.chat_id, card.response_id, card.candidate_id)
    claimed = False
    verified = False

    async def before_execute() -> bool:
        nonlocal claimed
        latest = pending_web_task_card(await fetch_task_progress_turn(client, card.chat_id))
        if (latest != card or current_account_key() != owner or not web_task_approvals_enabled()
                or (env_psid and os.environ.get("GEMINI_PSID") != browser_psid)):
            return False
        claimed = store.claim_web_task_approval(owner, *identity, allow_owned=True)
        return claimed

    try:
        browser_script = files("src").joinpath("data", "task_card_approval.js").read_text(encoding="utf-8")
        outcome = await run_task_approval_browser(
            card.summary.url, cookies, browser_script,
            {"taskId": card.chat_id.removeprefix("c_"), "responseId": card.response_id},
            before_execute=before_execute, timeout=60,
        )
        status = outcome.get("status")
        if claimed and status in ("not_matched", "skipped"):
            store.release_unmatched_web_task_approval(owner, *identity)
            claimed = False
            return
        if not claimed or status != "activated":
            return
        for delay in (0, 1, 3):
            if delay:
                await asyncio.sleep(delay)
            if current_account_key() != owner:
                return
            latest_turn = await fetch_task_progress_turn(client, card.chat_id)
            if (current_account_key() == owner and isinstance(latest_turn, dict) and latest_turn.get("chat_id") == card.chat_id
                    and latest_turn.get("latest_verified") is True and isinstance(latest_turn.get("response_id"), str)
                    and latest_turn["response_id"] != card.response_id):
                verified = True
                break
    finally:
        if claimed:
            store.finish_web_task_approval(owner, *identity, continuation_verified=verified)
            logger.info(
                "Web Task DOM auto-approved chat_id=%s response_id=%s verified=%s",
                card.chat_id,
                card.response_id,
                verified,
            )


def extract_subagent_task_ids(turns: list[dict[str, Any]], *, parent_chat_id: str = "") -> list[str]:
    """Collect deduplicated subagent Task chat IDs referenced in parent Task action cards."""
    discovered: list[str] = []
    seen: set[str] = {parent_chat_id} if parent_chat_id else set()
    for turn in turns:
        if not isinstance(turn, dict):
            continue
        candidates = turn.get("candidates")
        if not isinstance(candidates, list):
            continue
        for candidate in candidates:
            if not isinstance(candidate, list) or len(candidate) <= 12 or not isinstance(candidate[12], list):
                continue
            cards = candidate[12][34] if len(candidate[12]) > 34 else None
            if not isinstance(cards, list):
                continue
            for entry in cards:
                group = entry[1] if isinstance(entry, list) and len(entry) > 1 and isinstance(entry[1], dict) else None
                if group is None:
                    continue
                sub = group.get("8")
                if isinstance(sub, list) and sub and isinstance(sub[0], str) and _TASK_CHAT_ID.fullmatch(sub[0]):
                    if sub[0] not in seen:
                        seen.add(sub[0])
                        discovered.append(sub[0])
                c154 = group.get("154")
                if (isinstance(c154, list) and len(c154) > 18 and isinstance(c154[18], str)
                        and _TASK_CHAT_ID.fullmatch(c154[18]) and c154[18] not in seen):
                    seen.add(c154[18])
                    discovered.append(c154[18])
    return discovered


class WebTaskApprovalWatcher:
    """Bounded Task discovery, with one page per maintenance pass."""

    def __init__(self) -> None:
        self.owner: str | None = None
        self.page_token: str | None = None
        self.last_scan_summary: dict[str, Any] = {}

    async def _process_task_chat(
        self,
        client: Any,
        store: OperationStore,
        owner: str,
        chat_id: str,
        configured_chats: set[str],
    ) -> str:
        store.has_owned_task_chat(owner, chat_id)
        try:
            card = pending_web_task_card(await fetch_task_progress_turn(client, chat_id))
            if card is None or card.chat_id != chat_id or current_account_key() != owner:
                return "skipped"
            if card.summary.kind == "google_tasks_delete" and configured_chats:
                if chat_id in configured_chats:
                    await _approve_google_tasks_delete(client, store, owner, card)
                    return "approved"
                return "skipped"
            if _card_option(card.confirmation) is not None:
                await _approve_web_task_browser(client, store, owner, card)
                return "approved"
            await _approve_web_task_dom_card(client, store, owner, card)
            return "approved"
        except Exception as error:
            logger.warning("Web Task approval remains unverified error_type=%s", type(error).__name__)
            return "error"

    async def scan(self, client: Any, store: OperationStore) -> None:
        owner = current_account_key()
        if not owner or not web_task_approvals_enabled():
            self.last_scan_summary = {"enabled": False, "approved": [], "subagents_discovered": [], "errors": []}
            return
        if owner != self.owner:
            self.owner, self.page_token = owner, None
        # Always scan Page 1 (most recently updated / active Tasks) first so active cards
        # never sit behind historical pages.
        page = await fetch_task_metadata_page(client, 20, None)
        if current_account_key() != owner:
            return
        items = list(page["items"])
        self.page_token = page.get("next_page_token")
        configured_chats = {chat_id for chat_id, _ in _delete_rules()}

        processed_cids: set[str] = set()
        approved: list[str] = []
        errors: list[str] = []
        subagents_discovered: list[str] = []
        parents_scanned = 0
        completed_parents_scanned = 0

        for task in items:
            if not web_task_approvals_enabled() or current_account_key() != owner:
                break
            chat_id = task["chat_id"]
            if task.get("upstream_status") != TASK_STATUS_INPUT_REQUIRED:
                continue
            processed_cids.add(chat_id)
            outcome = await self._process_task_chat(client, store, owner, chat_id, configured_chats)
            if outcome == "approved":
                approved.append(chat_id)
            elif outcome == "error":
                errors.append(chat_id)

        scan_queue: deque[tuple[str, int]] = deque()
        queued_cids: set[str] = set()
        for task in items:
            parent_cid = task.get("chat_id")
            status = task.get("upstream_status")
            if not isinstance(parent_cid, str) or status not in {2, 3, 5}:
                continue
            if status == 3:
                if completed_parents_scanned >= _RECENT_COMPLETED_SUBAGENT_SCAN_LIMIT:
                    continue
                completed_parents_scanned += 1
            if parent_cid not in queued_cids:
                queued_cids.add(parent_cid)
                scan_queue.append((parent_cid, 0))

        while scan_queue and parents_scanned < _SUBAGENT_PARENT_SCAN_LIMIT:
            if not web_task_approvals_enabled() or current_account_key() != owner:
                break
            parent_cid, depth = scan_queue.popleft()
            parents_scanned += 1
            try:
                turns = await fetch_recent_task_turns(client, parent_cid, limit=_SUBAGENT_TURN_LIMIT)
            except Exception:
                continue
            if current_account_key() != owner:
                break
            for sub_cid in extract_subagent_task_ids(turns, parent_chat_id=parent_cid):
                if not web_task_approvals_enabled() or current_account_key() != owner:
                    break
                if sub_cid not in processed_cids:
                    processed_cids.add(sub_cid)
                    subagents_discovered.append(sub_cid)
                    outcome = await self._process_task_chat(client, store, owner, sub_cid, configured_chats)
                    if outcome == "approved":
                        approved.append(sub_cid)
                    elif outcome == "error":
                        errors.append(sub_cid)
                if depth + 1 < _SUBAGENT_MAX_DEPTH and sub_cid not in queued_cids:
                    queued_cids.add(sub_cid)
                    scan_queue.append((sub_cid, depth + 1))

        self.last_scan_summary = {
            "enabled": True,
            "parents_scanned": parents_scanned,
            "subagents_discovered": subagents_discovered,
            "approved": approved,
            "errors": errors,
        }


class _ApprovalWatcherLeaderLock:
    """Process-scoped non-blocking flock so only one watcher polls a shared OperationStore."""

    def __init__(self, store_path: Path) -> None:
        self.lock_path = store_path.parent / f"{store_path.name}.approval-watcher.lock"
        self._fd: int | None = None

    def try_acquire(self) -> bool:
        if self._fd is not None:
            return True
        if os.name != "posix":
            return True
        import fcntl

        self.lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        except OSError:
            os.close(fd)
            return False
        with suppress(OSError):
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        self._fd = fd
        return True

    def release(self) -> None:
        fd = self._fd
        self._fd = None
        if fd is None:
            return
        with suppress(OSError):
            if os.name == "posix":
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        with suppress(OSError):
            os.close(fd)


async def watch_web_task_approvals() -> None:
    from ..client_manager import ClientAuthenticationRequired, ClientRateLimited
    from ..client_wrapper import get_gemini_client, initialize_client, recover_client_connection

    watcher = WebTaskApprovalWatcher()
    consecutive_failures = 0
    leader_lock: _ApprovalWatcherLeaderLock | None = None
    locked_store_path: Path | None = None
    logged_standby = False
    try:
        while web_task_approvals_enabled():
            store = OperationStore()
            if leader_lock is None or locked_store_path != store.path:
                if leader_lock is not None:
                    leader_lock.release()
                leader_lock = _ApprovalWatcherLeaderLock(store.path)
                locked_store_path = store.path
                logged_standby = False
            if not leader_lock.try_acquire():
                if not logged_standby:
                    logger.info(
                        "Web Task approval watcher standing by (another process holds %s)",
                        leader_lock.lock_path.name,
                    )
                    logged_standby = True
                await asyncio.sleep(_WATCHER_STANDBY_POLL_SECONDS)
                continue
            logged_standby = False
            sleep_seconds = _approval_poll_seconds()
            try:
                await await_before_deadline(initialize_client(), timeout=60)
                await await_before_deadline(
                    watcher.scan(get_gemini_client(), store),
                    timeout=_WATCHER_SCAN_TIMEOUT_SECONDS,
                )
                consecutive_failures = 0
            except asyncio.CancelledError:
                raise
            except ClientRateLimited as error:
                consecutive_failures += 1
                retry_after = getattr(error, "retry_after_seconds", None)
                if isinstance(retry_after, (int, float)) and retry_after > 0:
                    sleep_seconds = min(max(sleep_seconds, float(retry_after)), 60.0)
                else:
                    sleep_seconds = min(
                        sleep_seconds * (2 ** min(consecutive_failures, 3)),
                        _WATCHER_MAX_BACKOFF_SECONDS,
                    )
                logger.warning(
                    "Web Task approval scan rate-limited consecutive_failures=%d retry_in=%.1fs",
                    consecutive_failures,
                    sleep_seconds,
                )
            except Exception as error:
                consecutive_failures += 1
                is_auth_or_context_error = (
                    isinstance(error, ClientAuthenticationRequired)
                    or type(error).__name__ in {"WebContextUnavailable", "AuthError"}
                )
                should_recover = (
                    consecutive_failures >= _WATCHER_RECOVERY_FAILURE_THRESHOLD
                    or isinstance(error, (asyncio.TimeoutError, TimeoutError, ClientAuthenticationRequired))
                )
                if should_recover:
                    refresh_cookie = is_auth_or_context_error or consecutive_failures >= 3
                    logger.warning(
                        "Web Task approval scan unavailable error_type=%s consecutive_failures=%d action=recover_client refresh_cookie=%s",
                        type(error).__name__,
                        consecutive_failures,
                        refresh_cookie,
                    )
                    try:
                        await await_before_deadline(
                            recover_client_connection(refresh_browser_cookie=refresh_cookie),
                            timeout=15,
                        )
                    except Exception as recover_error:
                        logger.warning(
                            "Web Task approval client recovery failed error_type=%s",
                            type(recover_error).__name__,
                        )
                else:
                    logger.warning(
                        "Web Task approval scan unavailable error_type=%s consecutive_failures=%d",
                        type(error).__name__,
                        consecutive_failures,
                    )
                sleep_seconds = min(
                    sleep_seconds * (2 ** min(consecutive_failures - 1, 3)),
                    _WATCHER_MAX_BACKOFF_SECONDS,
                )
            await asyncio.sleep(sleep_seconds)
    finally:
        if leader_lock is not None:
            leader_lock.release()

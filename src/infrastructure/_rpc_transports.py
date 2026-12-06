"""Central registry for observed Gemini Web RPC contracts.

The Web RPC layer is deliberately kept below MCP handlers.  A contract owns the
RPC id, source path, payload builder, parser name, and the evidence describing
where it was observed.  Services refer to a stable contract key rather than
embedding private RPC ids or payload shapes.
"""

from __future__ import annotations

from dataclasses import dataclass
from copy import deepcopy
import base64
import json
import re
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Callable, Literal, Mapping

if TYPE_CHECKING:
    from .rpc_parsers import RPCParseResult


RPCMode = Literal["read", "mutation"]
RPCStability = Literal["stable", "preview", "experimental"]
PayloadBuilder = Callable[..., str]



class RawRPCData:
    """Small payload object compatible with ``gemini-webapi`` batch RPCs."""

    def __init__(self, rpcid: str, payload: str, identifier: str = "generic"):
        self.rpcid = rpcid
        self.payload = payload
        self.identifier = identifier

    def serialize(self) -> list[Any]:
        return [self.rpcid, self.payload, None, self.identifier]


@dataclass(frozen=True, slots=True)
class RPCContract:
    """Evidence-backed description of one upstream RPC use."""

    key: str
    surface: str
    name: str
    rpc_id: str
    source_path: str
    mode: RPCMode
    payload_builder: PayloadBuilder
    parser: str
    observed: str
    stability: RPCStability = "experimental"
    verified_dependency: str = "gemini-webapi>=2.0.0"
    verification_strategy: str = "fixture_contract"

    def build_payload(self, **arguments: Any) -> str:
        return self.payload_builder(**arguments)

    def as_probe(self, **arguments: Any) -> dict[str, str]:
        return {
            "surface": self.surface,
            "name": self.name,
            "rpcid": self.rpc_id,
            "payload": self.build_payload(**arguments),
            "source_path": self.source_path,
            "observed": self.observed,
        }


@dataclass(frozen=True, slots=True)
class GraphQLReadContract:
    """A separately observed persisted query, never a synthetic batch RPC."""

    key: str
    endpoint: str
    query_signature: str
    parser: str
    observed: str


GRAPHQL_READ_CONTRACTS: Mapping[str, GraphQLReadContract] = MappingProxyType({
    "notebooklm.picker": GraphQLReadContract(
        key="notebooklm.picker",
        endpoint="https://gemini.google.com/_/BardChatUi/graphql/schemas/GEMINI_WEB_GRAPHQL/executeQuery",
        query_signature="2//7i/6hNce8+k21vSBk6MXemEMhzGDBdQT11Mb+ykkII=",
        parser="notebooklm_picker",
        observed="2026-11-01 public NotebooksDialogContent query and authenticated metadata read",
    ),
})


async def execute_graphql_read(client: Any, contract_key: str) -> Any:
    """Execute one account-authenticated metadata query without generation."""
    contract = GRAPHQL_READ_CONTRACTS[contract_key]
    return await client.client.get(contract.endpoint, params={"query_signature": contract.query_signature},
                                   headers={"Accept": "application/json"})


async def read_completed_empty_media_turn(
    client: Any, chat_id: str, rid: str, rcid: str, text: str,
) -> RPCParseResult:
    """Reuse the registered exact workflow read, requiring positive empty-media evidence."""
    from .rpc_contracts import execute_contract, get_contract
    from .rpc_parsers import RPCParseResult, parse_completed_empty_media_turn, parse_rpc_envelope

    contract = get_contract("web_workflow.turn")
    response = await execute_contract(client, contract.key, chat_id=chat_id, limit=100)
    if getattr(response, "status_code", None) != 200:
        return RPCParseResult("rejected", reject_code=getattr(response, "status_code", None))
    envelope = parse_rpc_envelope(getattr(response, "text", ""), contract.rpc_id)
    if not envelope.parsed:
        return RPCParseResult("changed_shape")
    if envelope.reject_code is not None:
        return RPCParseResult("rejected", reject_code=envelope.reject_code)
    if len(envelope.bodies) != 1:
        return RPCParseResult("empty" if not envelope.bodies else "changed_shape")
    return parse_completed_empty_media_turn(envelope.bodies[0], chat_id=chat_id, rid=rid, rcid=rcid, text=text)


async def read_completed_music_failure_turn(
    client: Any, chat_id: str, rid: str, rcid: str, text: str,
) -> RPCParseResult:
    """Independently read an exact known NoTool reply with the observed music error card."""
    from .rpc_contracts import execute_contract, get_contract
    from .rpc_parsers import RPCParseResult, parse_completed_music_failure_turn, parse_rpc_envelope

    contract = get_contract("web_workflow.turn")
    response = await execute_contract(client, contract.key, chat_id=chat_id, limit=100)
    if getattr(response, "status_code", None) != 200:
        return RPCParseResult("rejected", reject_code=getattr(response, "status_code", None))
    envelope = parse_rpc_envelope(getattr(response, "text", ""), contract.rpc_id)
    if not envelope.parsed:
        return RPCParseResult("changed_shape")
    if envelope.reject_code is not None:
        return RPCParseResult("rejected", reject_code=envelope.reject_code)
    if len(envelope.bodies) != 1:
        return RPCParseResult("empty" if not envelope.bodies else "changed_shape")
    return parse_completed_music_failure_turn(envelope.bodies[0], chat_id=chat_id, rid=rid, rcid=rcid, text=text)


class WebWorkflowTransportChanged(RuntimeError):
    code = "UPSTREAM_CHANGED"


def apply_task_generation_transport(inner_request: Any, *, conversation_id: str | None = None,
                                    action_choice_id: str | None = None) -> None:
    """Observed Task feature50=40 and agent84=true on the SDK nonce scaffold."""
    if not isinstance(inner_request, list) or len(inner_request) <= 55:
        raise WebWorkflowTransportChanged("Task generation request shape changed.")
    if not isinstance(inner_request[0], list) or len(inner_request[0]) < 7:
        raise WebWorkflowTransportChanged("Task generation query shape changed.")
    if not isinstance(inner_request[3], str) or not inner_request[3].startswith("!"):
        raise WebWorkflowTransportChanged("Task generation nonce is unavailable.")
    if not isinstance(inner_request[4], str) or not inner_request[4]:
        raise WebWorkflowTransportChanged("Task generation context is unavailable.")
    if inner_request[49] != 1 or inner_request[54] != [[[[[1]]]]] or inner_request[55] != [[1]]:
        raise WebWorkflowTransportChanged("Task generation scaffolding changed.")
    if action_choice_id is not None and (conversation_id is None or not isinstance(action_choice_id, str)
            or not action_choice_id.strip() or len(action_choice_id) > 512
            or any(ord(char) < 32 for char in action_choice_id)):
        raise WebWorkflowTransportChanged("Task confirmation choice identity is unavailable.")
    inner_request[49], inner_request[54], inner_request[55] = 40, [], None
    if len(inner_request) < 84:
        inner_request.extend([None] * (84 - len(inner_request)))
    inner_request[83] = 1
    if conversation_id is not None:
        if not isinstance(conversation_id, str) or not re.fullmatch(r"c_[0-9a-f]{16}", conversation_id):
            raise WebWorkflowTransportChanged("Task continuation requires its observed conversation identity.")
        # Native confirmation query: FK.CONTINUATION_IDENTIFIERS (field 72),
        # rather than the legacy turn metadata (field 3). No context token is
        # fabricated or persisted. Observed in the controlled confirmation HAR.
        inner_request[2] = None
        inner_request[71] = [conversation_id, None, None, None, None, None, None, ""]
    if action_choice_id is not None:
        if len(inner_request) > 89 and inner_request[89] is not None:
            raise WebWorkflowTransportChanged("Task confirmation context changed.")
        inner_request.extend([None] * max(0, 90 - len(inner_request)))
        # Public RVe -> Fc.OS.nBa, encoded by _.bVd as ZUd.field3
        # within FK.field90. Subagent routing is intentionally unsupported.
        inner_request[89] = [None, None, action_choice_id]


def _varint_bytes(value: int) -> bytes:
    result = bytearray()
    while value > 127:
        result.append((value & 127) | 128)
        value >>= 7
    result.append(value)
    return bytes(result)


def _proto_bytes(field: int, value: bytes) -> bytes:
    return _varint_bytes((field << 3) | 2) + _varint_bytes(len(value)) + value


def notebook_file_reference(notebook_id: str, title: str) -> str:
    """Public picker File builder, independently byte-matched to the Web request.

    This is a reversible reference to a notebook, not an authentication token.
    """
    payload = (_proto_bytes(1, _proto_bytes(15, _proto_bytes(1, notebook_id.encode("utf-8"))))
               + b"\x10\x14" + _proto_bytes(3, title.encode("utf-8")) + b"\x48\x0e\x62\x00")
    return base64.b64encode(payload).decode("ascii")


def notebook_attachment(notebook_id: str, title: str, *, as_file_reference: bool = False) -> list[Any]:
    """Observed Query.attachments notebookFile oneof; unrelated to project moves."""
    if not isinstance(notebook_id, str) or not notebook_id.strip() or not isinstance(title, str):
        raise ValueError("A resolved notebook ID and title are required.")
    if as_file_reference:
        return [[None, 20, 14, ""], title, notebook_file_reference(notebook_id, title)]
    attachment: list[Any] = [None] * 12
    attachment[1] = title
    attachment[11] = [[notebook_id]]
    return attachment


def apply_notebook_attachments(inner_request: Any, notebooks: tuple[tuple[str, str], ...],
                               *, use_file_reference: bool = True) -> None:
    """Append explicit notebook references to the observed generation query."""
    if not isinstance(inner_request, list) or not inner_request or not isinstance(inner_request[0], list):
        raise WebWorkflowTransportChanged("Notebook generation request shape changed.")
    query = inner_request[0]
    if len(query) < 4 or (query[3] is not None and not isinstance(query[3], list)):
        raise WebWorkflowTransportChanged("Notebook attachment request shape changed.")
    additions = [notebook_attachment(identifier, title, as_file_reference=use_file_reference)
                 for identifier, title in notebooks]
    query[3] = [*(query[3] or []), *additions]


@dataclass(frozen=True, slots=True)
class GenerationTransportContract:
    """Observed StreamGenerate mode fields, separate from batch RPC probes."""

    key: str
    mode_index: int
    mode_value: int
    content_options_index: int
    observed: str


VIDEO_GENERATION_TRANSPORT = GenerationTransportContract(
    key="media.video_generation",
    mode_index=49,
    mode_value=11,
    content_options_index=9,
    observed="2026-10-31 Web request and video artifact; 2026-11-06 public Create video route confirms mode 11",
)


class VideoTransportChanged(RuntimeError):
    """The observed video request contract cannot be safely applied."""

    code = "UPSTREAM_CHANGED"


def apply_image_generation_transport(inner_request: Any) -> None:
    """Select the image tool in the legacy Web generation request."""
    # Current official Gemini Web composer FEATURE_MODE_IMAGE_GENERATION=14
    # feeds Oxe(query, featureMode), which writes protobuf field50 (index49).
    # Rechecked against BardChatUi.en.c3ZkJFn_XPs.2018.O on 2026-11-21.
    if (not isinstance(inner_request, list) or len(inner_request) <= 49
            or not isinstance(inner_request[0], list) or len(inner_request[0]) < 7
            or inner_request[49] not in (None, 14)):
        raise WebWorkflowTransportChanged("Image generation request shape changed.")
    inner_request[49] = 14


_IMAGE_FORMAT_OPTIONS = {64: 1, 65: 2}
_IMAGE_ASPECT_OPTIONS = {61: "1:1", 59: "9:16", 60: "3:4", 62: "4:3", 63: "16:9"}


def apply_image_companion_options(inner_request: Any, option_ids: tuple[int, ...]) -> None:
    """Encode confirmed Image companion options in query[55] and query[0][9][6][1].

    Official PI8Ctf ``Hze`` writes Eze (format) to TYd.field3, Fze (aspect ratio)
    to TYd.field2, and stores TYd at query[0][9][6][1] (media field 2).
    """
    if (not isinstance(inner_request, list) or len(inner_request) <= 55
            or inner_request[49] != 14 or not isinstance(inner_request[0], list)
            or len(inner_request[0]) < 7 or not isinstance(option_ids, tuple) or not option_ids):
        raise WebWorkflowTransportChanged("Image companion request shape changed.")
    if any(type(value) is not int for value in option_ids) or len(set(option_ids)) != len(option_ids):
        raise WebWorkflowTransportChanged("Image companion choices are invalid.")
    aspect_value: str | None = None
    format_value: int | None = None
    for option_id in option_ids:
        if option_id in _IMAGE_ASPECT_OPTIONS:
            if aspect_value is not None:
                raise WebWorkflowTransportChanged("Image companion aspect ratio choices conflict.")
            aspect_value = _IMAGE_ASPECT_OPTIONS[option_id]
        elif option_id in _IMAGE_FORMAT_OPTIONS:
            if format_value is not None:
                raise WebWorkflowTransportChanged("Image companion format choices conflict.")
            format_value = _IMAGE_FORMAT_OPTIONS[option_id]
        else:
            raise WebWorkflowTransportChanged("Image companion option is not in the observed transport contract.")
    parameters: list[Any] = [None, aspect_value, format_value]
    while parameters and parameters[-1] is None:
        parameters.pop()
    if not parameters:
        raise WebWorkflowTransportChanged("Image companion choices contain no observed native parameters.")
    selection = [list(option_ids)]
    if inner_request[55] not in (None, [], selection):
        raise WebWorkflowTransportChanged("Image companion selection metadata conflicts with the request.")
    content = deepcopy(inner_request[0])
    content.extend([None] * max(0, 10 - len(content)))
    context = content[9]
    if context is None:
        context = []
    if not isinstance(context, list):
        raise WebWorkflowTransportChanged("Image content context shape changed.")
    context.extend([None] * max(0, 7 - len(context)))
    media = context[6]
    if media is None:
        media = []
    if not isinstance(media, list):
        raise WebWorkflowTransportChanged("Image content options shape changed.")
    media.extend([None] * max(0, 2 - len(media)))
    if (media[0] not in (None, []) or any(value not in (None, []) for value in media[2:])):
        raise WebWorkflowTransportChanged("Image content conflicts with another media type.")
    existing = media[1]
    if existing not in (None, []):
        if not isinstance(existing, list):
            raise WebWorkflowTransportChanged("Image native parameter shape changed.")
        comparable = existing.copy()
        while comparable and comparable[-1] is None:
            comparable.pop()
        if comparable != parameters:
            raise WebWorkflowTransportChanged("Image native parameters conflict with the selected choices.")
    media[1] = parameters
    context[6] = media
    content[9] = context
    inner_request[0] = content
    inner_request[55] = selection


def apply_music_generation_transport(inner_request: Any) -> None:
    """Select the current official Web Create music composer feature."""
    # 2026-11-21 official BardChatUi.en.c3ZkJFn_XPs.2018.O frontend:
    # Create music.featureMode=21 -> Oxe(query, a.Ke) -> og(query,50,21).
    if (not isinstance(inner_request, list) or len(inner_request) <= 49
            or not isinstance(inner_request[0], list) or len(inner_request[0]) < 7
            or inner_request[49] not in (None, 21)):
        raise WebWorkflowTransportChanged("Music generation request shape changed.")
    inner_request[49] = 21


_MUSIC_DURATION_OPTIONS = {23: 1, 24: 2, 25: 3, 42: 4, 43: 5}
_MUSIC_VOCAL_OPTIONS = {26: 1, 27: 2, 69: 3}
_MUSIC_GENRE_OPTIONS = {option_id: option_id - 27 for option_id in range(28, 41)}
_MUSIC_CUSTOM_GENRE_OPTIONS = frozenset({41, 44, 45, 46, 47, 48, 49, 50, 51, 52, 53, 54, 55, 56, 57, 68})


def apply_music_companion_options(inner_request: Any, option_ids: tuple[int, ...]) -> None:
    """Encode the same confirmed choices in selection metadata and music input.

    Official c3ZkJFn_XPs.2018.O ``qve`` maps EIb.HGa to Gte fields1/2/3;
    ``ewe`` embeds it in eI.field3 -> GL.field7; ``mwe`` writes lwe.field10.
    This is query[0][9][6][2], independently of EIb at query.field56.
    Option41 means custom genre and deliberately has no fixed genre enum.
    Validate a copy completely before changing either part of the request.
    """
    if (not isinstance(inner_request, list) or len(inner_request) <= 55
            or inner_request[49] != 21 or not isinstance(inner_request[0], list)
            or len(inner_request[0]) < 7 or not isinstance(option_ids, tuple) or not option_ids):
        raise WebWorkflowTransportChanged("Music companion request shape changed.")
    if (any(type(value) is not int for value in option_ids)
            or len(set(option_ids)) != len(option_ids)):
        raise WebWorkflowTransportChanged("Music companion choices are invalid.")
    parameters: list[int | None] = [None, None, None]
    chosen_categories: set[int] = set()
    value: int | None
    for option_id in option_ids:
        if option_id in _MUSIC_DURATION_OPTIONS:
            category, value = 0, _MUSIC_DURATION_OPTIONS[option_id]
        elif option_id in _MUSIC_VOCAL_OPTIONS:
            category, value = 1, _MUSIC_VOCAL_OPTIONS[option_id]
        elif option_id in _MUSIC_GENRE_OPTIONS or option_id in _MUSIC_CUSTOM_GENRE_OPTIONS:
            category, value = 2, _MUSIC_GENRE_OPTIONS.get(option_id)
        else:
            raise WebWorkflowTransportChanged("Music companion option is not in the observed transport contract.")
        if category in chosen_categories:
            raise WebWorkflowTransportChanged("Music companion choices conflict.")
        chosen_categories.add(category)
        parameters[category] = value
    while parameters and parameters[-1] is None:
        parameters.pop()
    if not parameters:
        raise WebWorkflowTransportChanged("Music companion choices contain no observed native parameters.")
    selection = [list(option_ids)]
    if inner_request[55] not in (None, [], selection):
        raise WebWorkflowTransportChanged("Music companion selection metadata conflicts with the request.")
    content = deepcopy(inner_request[0])
    content.extend([None] * max(0, 10 - len(content)))
    context = content[9]
    if context is None:
        context = []
    if not isinstance(context, list):
        raise WebWorkflowTransportChanged("Music content context shape changed.")
    context.extend([None] * max(0, 7 - len(context)))
    media = context[6]
    if media is None:
        media = []
    if not isinstance(media, list):
        raise WebWorkflowTransportChanged("Music content options shape changed.")
    media.extend([None] * max(0, 3 - len(media)))
    if any(value not in (None, []) for value in media[:2]):
        raise WebWorkflowTransportChanged("Music content conflicts with another media type.")
    existing = media[2]
    if existing not in (None, []):
        if not isinstance(existing, list):
            raise WebWorkflowTransportChanged("Music native parameter shape changed.")
        comparable = existing.copy()
        while comparable and comparable[-1] is None:
            comparable.pop()
        if comparable != parameters:
            raise WebWorkflowTransportChanged("Music native parameters conflict with the selected choices.")
    media[2] = parameters
    context[6] = media
    content[9] = context
    inner_request[0] = content
    inner_request[55] = selection


VIDEO_DURATION_CODES: dict[int, int] = {
    10: 1,
    15: 2,
}

VIDEO_ASPECT_RATIO_CODES: dict[str, int] = {
    "16:9": 1,
    "9:16": 2,
}

# Official BardChatUi.en.c3ZkJFn_XPs.2018.O (2026-11-21):
# hve[67]=2; ive() writes the selected format to gvd protobuf field5.
VIDEO_FORMAT_CODES: dict[int, int] = {67: 2}


def apply_video_generation_transport(
    inner_request: Any,
    *,
    duration_seconds: int | None = None,
    aspect_ratio: str | None = None,
    format_code: int | None = None,
) -> None:
    """Apply observed video fields only to a validated SDK nonce/context request.

    The SDK's existing research-mode request builder supplies nonce and context;
    these are transport scaffolding only, not a request to start Deep Research.
    Reject changed shapes rather than issuing an unverified plain-chat request.
    """
    if duration_seconds is not None and (isinstance(duration_seconds, bool) or duration_seconds not in VIDEO_DURATION_CODES):
        raise ValueError("duration_seconds must be 10 or 15")
    if aspect_ratio is not None and (not isinstance(aspect_ratio, str) or aspect_ratio.strip() not in VIDEO_ASPECT_RATIO_CODES):
        raise ValueError("aspect_ratio must be '16:9' or '9:16'")
    if format_code is not None and (type(format_code) is not int or format_code != VIDEO_FORMAT_CODES[67]):
        raise ValueError("format_code must be the observed video format code 2")
    if not isinstance(inner_request, list) or len(inner_request) <= 55:
        raise VideoTransportChanged("Video generation transport request shape changed")
    content = inner_request[0]
    if not isinstance(content, list) or len(content) < 7:
        raise VideoTransportChanged("Video generation content request shape changed")
    if not isinstance(inner_request[3], str) or not inner_request[3].startswith("!"):
        raise VideoTransportChanged("Video generation transport nonce is unavailable")
    if not isinstance(inner_request[4], str) or not inner_request[4]:
        raise VideoTransportChanged("Video generation transport context is unavailable")
    if inner_request[49] != 1 or inner_request[54] != [[[[[1]]]]] or inner_request[55] != [[1]]:
        raise VideoTransportChanged("Video generation transport scaffolding changed")
    if len(content) > VIDEO_GENERATION_TRANSPORT.content_options_index and content[9] is not None:
        raise VideoTransportChanged("Video generation content options already present")
    while len(content) <= VIDEO_GENERATION_TRANSPORT.content_options_index:
        content.append(None)
    inner_request[VIDEO_GENERATION_TRANSPORT.mode_index] = VIDEO_GENERATION_TRANSPORT.mode_value
    inner_request[54] = []
    inner_request[55] = [[1]]
    duration_code = VIDEO_DURATION_CODES[duration_seconds] if duration_seconds is not None else None
    aspect_code = VIDEO_ASPECT_RATIO_CODES[aspect_ratio.strip()] if aspect_ratio is not None else 1
    video_options = [None, None, duration_code, aspect_code]
    if format_code is not None:
        video_options.append(format_code)
    content[VIDEO_GENERATION_TRANSPORT.content_options_index] = [None] * 6 + [[video_options]]

__all__ = ['RPCMode', 'RPCStability', 'PayloadBuilder', 'RawRPCData', 'RPCContract', 'GraphQLReadContract', 'GRAPHQL_READ_CONTRACTS', 'execute_graphql_read', 'read_completed_empty_media_turn', 'read_completed_music_failure_turn', 'WebWorkflowTransportChanged', 'apply_task_generation_transport', '_varint_bytes', '_proto_bytes', 'notebook_file_reference', 'notebook_attachment', 'apply_notebook_attachments', 'GenerationTransportContract', 'VIDEO_GENERATION_TRANSPORT', 'VideoTransportChanged', 'apply_image_generation_transport', '_IMAGE_FORMAT_OPTIONS', '_IMAGE_ASPECT_OPTIONS', 'apply_image_companion_options', 'apply_music_generation_transport', '_MUSIC_DURATION_OPTIONS', '_MUSIC_VOCAL_OPTIONS', '_MUSIC_GENRE_OPTIONS', '_MUSIC_CUSTOM_GENRE_OPTIONS', 'apply_music_companion_options', 'VIDEO_DURATION_CODES', 'VIDEO_ASPECT_RATIO_CODES', 'VIDEO_FORMAT_CODES', 'apply_video_generation_transport']

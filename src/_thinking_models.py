"""Model resolution, parsing, and generation entrypoints for ThinkingLevelGeminiClient."""

from __future__ import annotations

import re
from typing import Any, AsyncGenerator, Iterator

from gemini_webapi.constants import GRPC
from gemini_webapi.types import AvailableModel, ModelOutput


from .constants import (
    gemini_4_model_family, is_auto_model_name, resolve_thinking_level_id,
)
from .infrastructure.rpc_parsers import parse_candidate_attribution_sources
from .infrastructure.media_companions import MediaCompanionCatalog, parse_media_companions
from .services.model_policy import (
    ModelPolicyError, current_model_policy,
    model_policy_family,
)
from ._thinking_options import (
    WebRequestOptions as WebRequestOptions,
    _FLASH_COMPAT_NAMES as _FLASH_COMPAT_NAMES,
    _MediaReadback as _MediaReadback,
    _ObservedChatSession as _ObservedChatSession,
    _apply_no_hang_slots as _apply_no_hang_slots,
    _candidate_evidence as _candidate_evidence,
    _encode_learning_goa as _encode_learning_goa,
    _encode_learning_x9b as _encode_learning_x9b,
    _initializing_client as _initializing_client,
    _media_readback as _media_readback,
    _media_readback_scope as _media_readback_scope,
    _mutation_dispatch_owner as _mutation_dispatch_owner,
    _no_hang_enabled as _no_hang_enabled,
    _notebook_context as _notebook_context,
    _policy_family as _policy_family,
    _scoped_generation_timeout as _scoped_generation_timeout,
    _strict_session_recovery as _strict_session_recovery,
    _task_action_choice as _task_action_choice,
    _task_conversation as _task_conversation,
    _task_generation as _task_generation,
    _task_model_supported as _task_model_supported,
    _uncapped_generation as _uncapped_generation,
    _video_aspect_ratio as _video_aspect_ratio,
    _video_duration_seconds as _video_duration_seconds,
    _video_generation as _video_generation,
    _web_request as _web_request,
    gem_mutation_scope as gem_mutation_scope,
    inject_thinking_level as inject_thinking_level,
    inject_web_request_options as inject_web_request_options,
    mutation_scope as mutation_scope,
    strict_session_recovery_scope as strict_session_recovery_scope,
)


class _ThinkingModelsMixin:
    def _resolve_policy_model(self, value: Any) -> AvailableModel:
        try:
            selected = self._resolve_model_by_name(value) if isinstance(value, str) else value
        except (ValueError, LookupError) as error:
            raise ModelPolicyError("The requested model is unavailable in the discovered registry.") from error
        registry = getattr(self, "_model_registry", {})
        if not isinstance(selected, AvailableModel) or not isinstance(registry, dict):
            raise ModelPolicyError("The requested model is unavailable in the discovered registry.")
        matches = [model for model in registry.values() if isinstance(model, AvailableModel)
                   and model.model_id == selected.model_id]
        if len(matches) != 1 or not matches[0].is_available:
            raise ModelPolicyError("The requested model is unavailable in the discovered registry.")
        return matches[0]

    def _resolve_model_by_name(self, name: str) -> AvailableModel:
        """Resolve known model families without the SDK's ambiguous token fallback.

        SDK 2.1.1 can match ``gemini-3-flash`` to ``gemini-flash-lite``
        before it reaches ``gemini-flash``. Only select a discovered model
        whose exact name or explicit alias identifies the requested family.
        """
        normalized = name.strip().lower()
        families = {
            **dict.fromkeys(_FLASH_COMPAT_NAMES, "gemini-flash"),
            "pro": "gemini-pro",
            "3.1 pro": "gemini-pro",
            "gemini-3-pro": "gemini-pro",
            "gemini-pro": "gemini-pro",
            "lite": "gemini-flash-lite",
            "3.1 flash-lite": "gemini-flash-lite",
            "3.5 flash-lite": "gemini-flash-lite",
            "flash-lite": "gemini-flash-lite",
            "gemini-flash-lite": "gemini-flash-lite",
            "gemini-3-flash-lite": "gemini-flash-lite",
        }
        canonical = families.get(normalized)
        models = list(getattr(self, "_model_registry", {}).values())
        if canonical == "gemini-flash":
            models = [model for model in models if model.is_available]
            policy = current_model_policy()
            media_default = policy.purpose == "media" and normalized in _FLASH_COMPAT_NAMES
            if normalized in {"flash", "fast"} or policy.requested_alias == "flash" or media_default:
                hydrogen = self._gemini_4_family_models(models, "hydrogen")
                if hydrogen:
                    return self._unique_discovered_model(hydrogen, "hydrogen")
                if media_default and _video_generation.get():
                    raise ModelPolicyError(
                        "Hydrogen is required for Gemini Web video generation and is unavailable in the discovered registry."
                    )
        if canonical is None:
            if is_auto_model_name(normalized):
                return self._unique_discovered_model(
                    [model for model in models if model.is_available and model_policy_family(model) == "auto"], name)
            family = gemini_4_model_family(normalized)
            if family:
                return self._resolve_gemini_4_family(models, family)
            exact_matches = [model for model in models if normalized in {
                model.model_id.lower(), model.model_name.lower(), model.display_name.lower(),
            }]
            aliases = [model for model in models if normalized in {alias.lower() for alias in model.aliases}]
            return self._unique_discovered_model(exact_matches or aliases, name)
        for exact in (normalized, canonical):
            matches = [model for model in models if model.model_name.lower() == exact]
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                raise ValueError(f"Ambiguous discovered model: {name}")
        alias_matches = [
            model for model in models
            if normalized in {str(alias).lower() for alias in model.aliases}
            and re.sub(r"^gemini-(?:\d+(?:\.\d+)?-)?", "", model.model_name.lower())
            == canonical.removeprefix("gemini-")
        ]
        if len(alias_matches) == 1:
            return alias_matches[0]
        if len(alias_matches) > 1:
            raise ValueError(f"Ambiguous discovered model: {name}")
        if canonical == "gemini-flash":
            return self._resolve_gemini_4_family(models, "hydrogen")
        if canonical == "gemini-pro":
            neon = self._gemini_4_family_models([model for model in models if model.is_available], "neon")
            if neon:
                return self._unique_discovered_model(neon, "neon")
        raise ValueError(f"Requested model is not available in the discovered registry: {name}")

    @staticmethod
    def _unique_discovered_model(models: list[AvailableModel], name: str) -> AvailableModel:
        if len(models) == 1:
            return models[0]
        if models:
            raise ValueError(f"Ambiguous discovered model: {name}")
        raise ValueError(f"Requested model is not available in the discovered registry: {name}")

    @staticmethod
    def _gemini_4_family_models(models: list[AvailableModel], family: str) -> list[AvailableModel]:
        matches = []
        for model in models:
            names = {gemini_4_model_family(label) for label in (model.model_name, model.display_name)}
            if names - {None} == {family} and model_policy_family(model) != "lite":
                matches.append(model)
        return matches

    def _resolve_gemini_4_family(self, models: list[AvailableModel], family: str) -> AvailableModel:
        return self._unique_discovered_model(self._gemini_4_family_models(models, family), family)

    def _parse_rpc_results(self, response_text: str, target_id: str) -> Iterator[Any]:
        for body in super()._parse_rpc_results(response_text, target_id):
            if target_id == GRPC.GET_USER_STATUS:
                parsed = parse_media_companions(body)
                self._mcp_media_companions = parsed.value
            yield body

    def _media_companion_options(self, options: WebRequestOptions) -> tuple[int, ...]:
        catalog = getattr(self, "_mcp_media_companions", None)
        if not isinstance(catalog, MediaCompanionCatalog):
            return ()
        mode = 11 if options.video_generation else 14 if options.image_generation else 21
        selected = list(catalog.default_option_ids(mode))
        if mode == 14:
            groups_14 = catalog.by_mode.get(14, ())
            formats = [group for group in groups_14 if group.id == 20 and group.available]
            if formats:
                img_choices = [choice for group in formats for choice in group.options if choice.id == 65 and choice.available]
                if len(img_choices) == 1:
                    selected = [item for item in selected if item not in {choice.id for group in formats for choice in group.options}]
                    selected.append(65)
            if options.image_aspect_ratio:
                aspects = [group for group in groups_14 if group.id == 19 and group.available]
                if len(aspects) == 1:
                    group = aspects[0]
                    target_ratio = options.image_aspect_ratio.strip()
                    matches = [
                        choice for choice in group.options
                        if choice.available and (choice.title.strip() == target_ratio or target_ratio in choice.title)
                    ]
                    if len(matches) == 1:
                        selected = [item for item in selected if item not in {choice.id for choice in group.options}]
                        selected.append(matches[0].id)
            return tuple(dict.fromkeys(selected))
        if mode == 11:
            formats = [group for group in catalog.by_mode.get(mode, ()) if group.id == 21 and group.available]
            if formats:
                video_choices = [choice for group in formats for choice in group.options if choice.id == 67 and choice.available]
                if len(video_choices) != 1:
                    raise ModelPolicyError("Video format is unavailable in the current Web catalog.")
                selected = [item for item in selected if item not in {choice.id for group in formats for choice in group.options}]
                selected.append(video_choices[0].id)
            for group_id, requested in ((11, options.video_duration_seconds), (12, options.video_aspect_ratio)):
                if requested is None:
                    continue
                groups = [group for group in catalog.by_mode.get(mode, ()) if group.id == group_id and group.available]
                if len(groups) != 1:
                    raise ModelPolicyError("The requested video option is unavailable in the current Web catalog.")
                group = groups[0]
                matches = [choice for choice in group.options if choice.available and (
                    re.search(rf"(?<![0-9]){requested}(?![0-9])", choice.title) if group_id == 11
                    else str(requested) in choice.title)]
                if len(matches) != 1:
                    raise ModelPolicyError("The requested video option is unavailable in the current Web catalog.")
                selected = [item for item in selected if item not in {choice.id for choice in group.options}]
                selected.append(matches[0].id)
            return tuple(dict.fromkeys(selected))
        if mode == 21:
            music_groups = catalog.by_mode.get(21, ())
            _music_titles = {
                (16, "short"): {"短版", "short"},
                (16, "standard"): {"标准", "standard"},
                (17, "instrumental"): {"纯音乐", "instrumental"},
                (17, "vocals"): {"开启人声", "人声", "vocals", "with vocals"},
                (17, "auto"): {"自定义", "auto", "custom"},
                (18, "auto"): {"自定义", "auto", "custom"},
                (18, "pop"): {"流行", "pop"},
                (18, "hip_hop"): {"嘻哈与说唱", "hip hop & rap", "hip-hop & rap", "hip hop"},
                (18, "rock"): {"摇滚", "rock"},
                (18, "kpop"): {"韩国流行音乐", "k-pop", "kpop"},
                (18, "latin"): {"拉丁", "latin"},
                (18, "electronic"): {"电子", "electronic"},
                (18, "rnb"): {"r&b", "r & b"},
                (18, "country"): {"乡村", "country"},
                (18, "afrobeats"): {"非洲节拍", "afrobeats"},
                (18, "reggae"): {"雷鬼", "reggae"},
                (18, "jazz_blues"): {"爵士与布鲁斯", "jazz & blues", "jazz and blues"},
                (18, "classical"): {"古典", "classical"},
                (18, "folk"): {"民谣", "folk"},
                (18, "lofi"): {"低保真", "lo-fi", "lofi"},
                (18, "acoustic"): {"原声", "acoustic"},
                (18, "cinematic"): {"电影配乐", "cinematic"},
                (18, "ambient"): {"氛围音乐", "ambient"},
            }
            for group_id, requested in ((16, options.music_duration), (17, options.music_vocals), (18, options.music_genre)):
                if not requested:
                    continue
                groups = [group for group in music_groups if group.id == group_id and group.available]
                if len(groups) != 1:
                    continue
                group = groups[0]
                allowed = _music_titles.get((group_id, requested), {requested.lower()})
                matches = [
                    choice for choice in group.options
                    if choice.available and choice.title.strip().lower() in allowed
                ]
                if len(matches) == 1:
                    selected = [item for item in selected if item not in {choice.id for choice in group.options}]
                    selected.append(matches[0].id)
        return tuple(dict.fromkeys(selected))

    def _parse_candidate(self, candidate_data: list[Any], cid: str, rid: str, rcid: str) -> Any:
        result = super()._parse_candidate(candidate_data, cid, rid, rcid)
        evidence = _candidate_evidence.get()
        if evidence is not None:
            evidence[rcid] = parse_candidate_attribution_sources(candidate_data)
        options = _web_request.get()
        if (options and options.learning_mode_id == 8 and isinstance(candidate_data, list)
                and len(candidate_data) > 30 and isinstance(candidate_data[30], list)
                and candidate_data[30] and isinstance(candidate_data[30][0], list)
                and isinstance(result, tuple) and len(result) >= 1 and isinstance(result[0], str)):
            doc = candidate_data[30][0]
            if len(doc) <= 3 or not doc[3]:
                doc_title = doc[2] if len(doc) > 2 and isinstance(doc[2], str) else ""
                doc_body = ""
                if len(doc) > 4 and isinstance(doc[4], str) and doc[4].strip():
                    doc_body = doc[4]
                elif len(doc) > 17 and isinstance(doc[17], list) and doc[17] and isinstance(doc[17][0], str):
                    doc_body = doc[17][0]
                if doc_body.strip() and doc_body.strip() not in result[0]:
                    header = f"## {doc_title.strip()}\n\n" if doc_title.strip() else ""
                    merged = f"{result[0].rstrip()}\n\n{header}{doc_body}".strip()
                    result = (merged, *result[1:])
        return result

    async def init(self, *args: Any, **kwargs: Any) -> None:
        await super().init(*args, **kwargs)
        self._install_thinking_transport()
        from contextlib import suppress
        from .services.resilience import persist_client_quota_snapshot

        with suppress(Exception):
            persist_client_quota_snapshot(self)

    async def generate_content(
        self,
        *args: Any,
        model: Any = None,
        thinking_level: str | None = None,
        learning_mode: str | None = None,
        **kwargs: Any,
    ) -> ModelOutput:
        if _video_generation.get() or _task_generation.get():
            if kwargs.get("deep_research"):
                raise ValueError("A dedicated generation feature cannot start Deep Research")
            kwargs["deep_research"] = True
        token = self._set_web_request(model, thinking_level, learning_mode)
        try:
            self._apply_native_thinking_level(kwargs, thinking_level)
            args, kwargs = self._with_learning_prompt(args, kwargs, learning_mode)
            if model is None:
                return await super().generate_content(*args, **kwargs)
            return await super().generate_content(*args, model=model, **kwargs)
        finally:
            _web_request.reset(token)

    async def generate_content_stream(
        self,
        *args: Any,
        model: Any = None,
        thinking_level: str | None = None,
        learning_mode: str | None = None,
        **kwargs: Any,
    ) -> AsyncGenerator[ModelOutput, None]:
        if _video_generation.get() or _task_generation.get():
            if kwargs.get("deep_research"):
                raise ValueError("A dedicated generation feature cannot start Deep Research")
            kwargs["deep_research"] = True
        token = self._set_web_request(model, thinking_level, learning_mode)
        evidence_token = _candidate_evidence.set({})
        try:
            self._apply_native_thinking_level(kwargs, thinking_level)
            args, kwargs = self._with_learning_prompt(args, kwargs, learning_mode)
            if model is None:
                stream = super().generate_content_stream(*args, **kwargs)
            else:
                stream = super().generate_content_stream(*args, model=model, **kwargs)
            async for output in stream:
                evidence = _candidate_evidence.get() or {}
                candidates = getattr(output, "candidates", ())
                if evidence and isinstance(candidates, (list, tuple)):
                    for candidate in candidates:
                        rcid = getattr(candidate, "rcid", None)
                        if isinstance(rcid, str) and rcid in evidence:
                            object.__setattr__(candidate, "_retrieved_sources", evidence.pop(rcid))
                yield output
        finally:
            _candidate_evidence.reset(evidence_token)
            _web_request.reset(token)

    @staticmethod
    def _apply_native_thinking_level(kwargs: dict[str, Any], thinking_level: str | None) -> None:
        """Keep the SDK model-header selector aligned with the active project level."""
        options = _web_request.get()
        level = resolve_thinking_level_id(thinking_level) if thinking_level is not None else (
            options.thinking_level_id if options else None
        )
        if level is not None:
            kwargs["extended_thinking"] = level == 2

__all__ = ['_ThinkingModelsMixin']

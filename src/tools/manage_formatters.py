"""Pure Markdown and human-readable status formatters for account/history manage tools."""

from __future__ import annotations

from typing import Any, Callable, Iterable

from ..domain import DomainResult

MODEL_CATALOG_HEADER = """🤖 Gemini Web 模型目录:

1. hydrogen → gemini-4-hydrogen (4 Hydrogen, 默认)
   - 日常对话、网页检索、多模态理解与分析

2. neon → gemini-neon (4 Neon)
   - 更深入的分析与复杂推理

3. carbon → gemini-carbon (4 Carbon)
   - 代码与高复杂度工程工作

4. auto → gemini-自动
   - 由 Gemini Web 自动匹配响应模型

5. thinking_level 思考强度: low / medium (默认) / high

多模态与异步工具:
- `ask-gemini` (对话与图像/文件/URL 多模态分析)、`generate-image`、`generate-video`、`generate-music`、`run-research`、`run-task`、`get-operation`、`check-quota`

---

运行时模型:
"""


def summarize_scan_sources(source_blocks: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    source_diagnostics = [
        {
            "name": block.get("name"),
            "rpcid": block.get("rpcid"),
            "fetched_count": len(block.get("items", [])),
            "diagnostic": block.get("diagnostic", {}),
        }
        else_unused if False else {
            "name": block.get("name"),
            "rpcid": block.get("rpcid"),
            "fetched_count": len(block.get("items", [])),
            "diagnostic": block.get("diagnostic", {}),
        }
        for block in source_blocks
    ] if False else [
        {
            "name": block.get("name"),
            "rpcid": block.get("rpcid"),
            "fetched_count": len(block.get("items", [])),
            "diagnostic": block.get("diagnostic", {}),
        }
        for block in source_blocks
    ]
    coverage_warnings = []
    for block in source_diagnostics:
        stopped_reason = block.get("diagnostic", {}).get("stopped_reason")
        if stopped_reason in {"max_items", "max_pages"}:
            coverage_warnings.append(
                {
                    "source": block.get("name"),
                    "stopped_reason": stopped_reason,
                    "message": "This source may have more remote items than this scan fetched.",
                }
            )
    return source_diagnostics, coverage_warnings


def format_scan_history_markdown(payload: dict[str, Any], page: list[dict[str, Any]]) -> str:
    lines = [
        "## Gemini 历史对话深度扫描",
        f"合并唯一对话: {payload['total_count']}；当前 offset={payload['offset']} count={payload['count']}",
        "",
        "### 来源计数",
    ]
    for name, count in payload["source_counts"].items():
        lines.append(f"- {name}: {count}")
    if payload["coverage_warnings"]:
        lines.extend(["", "### 覆盖警告"])
        for warning in payload["coverage_warnings"]:
            lines.append(f"- {warning['source']}: {warning['stopped_reason']}")
    lines.extend(["", "### 当前页"])
    for idx, item in enumerate(page, payload["offset"] + 1):
        pin = " 📌" if item.get("is_pinned") else ""
        time_text = f" · {item['time']}" if item.get("time") else ""
        sources = ", ".join(item.get("sources", []))
        lines.append(f"{idx}. {item.get('title') or '(untitled)'}{pin} (ID: {item.get('id', '')}){time_text}")
        if sources:
            lines.append(f"   sources: {sources}")
        if item.get("project_id"):
            lines.append(f"   project_id: {item['project_id']}")
    if payload["has_more"]:
        lines.append(f"\n下一页: offset={payload['next_offset']}")
    return "\n".join(lines)


def format_chat_list_markdown(payload: dict[str, Any], page: list[dict[str, Any]]) -> str:
    lines = [
        "## 📜 历史对话",
        f"共 {payload['total_count']} 条；当前 {payload['offset']}..{payload['offset'] + payload['count'] - 1}",
    ]
    for idx, chat in enumerate(page, payload["offset"] + 1):
        pin = " 📌" if chat["is_pinned"] else ""
        time_text = f" · {chat['time']}" if chat["time"] else ""
        lines.append(f"{idx}. {chat['title']}{pin} (ID: {chat['id']}){time_text}")
    if payload["has_more"]:
        lines.append(f"\n下一页: offset={payload['next_offset']}")
    return "\n".join(lines)


def format_chat_read_markdown(payload: dict[str, Any]) -> str:
    lines = [f"## 💬 聊天记录: {payload['chat_id']}", f"返回 {payload['count']} 条 turn"]
    for idx, turn in enumerate(payload["turns"], 1):
        lines.extend(["", f"### {idx}. {turn['role']}", turn["text"]])
    return "\n".join(lines)


def format_chat_search_markdown(payload: dict[str, Any], *, needle: str, scan_turns: bool) -> str:
    matches = payload["matches"]
    lines = [
        "## Gemini 历史搜索",
        f"Query: {needle}",
        f"Scanned: {payload['scanned_count']}/{payload['total_count']} · Matches: {payload['match_count']}",
    ]
    if not matches:
        lines.append("未在当前页找到匹配项。")
    for idx, match in enumerate(matches, 1):
        fields_str = ", ".join(match["matched_fields"])
        time_text = f" · {match['time']}" if match.get("time") else ""
        lines.append(f"{idx}. {match['title']} (ID: {match['id']}) · fields={fields_str}{time_text}")
        for snippet in match.get("snippets", []):
            if snippet.get("error"):
                lines.append(f"   - read error: {snippet['error']}")
            else:
                text = snippet.get("text", "").replace("\n", " ")
                lines.append(f"   - turn {snippet.get('turn_index')} {snippet.get('role')}: {text}")
    if payload["has_more"]:
        lines.append(f"\n下一页: offset={payload['next_offset']}")
    if not scan_turns:
        lines.append("\n说明: 当前只搜索标题/ID；如需正文匹配，传入 scan_turns=true。")
    return "\n".join(lines)


def format_delete_chat_outcome(result: DomainResult[Any]) -> tuple[str, bool]:
    """Return ``(message, use_result_data)`` for ``gemini_delete_chat``."""
    if not result.ok:
        if result.error_code == "AUTH_REQUIRED":
            return "Gemini account changed or is unavailable.", False
        if result.error_code == "INVALID_ARGUMENT":
            return "❌ 删除聊天需要提供 chat_id。", False
        if result.error_code == "CAPABILITY_UNAVAILABLE":
            return "❌ 当前 gemini-webapi 不支持 delete_chat。", False
        assert result.data is not None
        status = result.data["verification"]["status"]
        if status == "still_present":
            return f"删除未验证：聊天 {result.data['chat_id']} 仍可读取。", True
        return f"已请求删除聊天 {result.data['chat_id']}，但回读验证失败。", True
    assert result.data is not None
    if result.data["deleted"] is True:
        return f"已删除并回读确认聊天不存在: {result.data['chat_id']}", True
    return f"已请求删除聊天 {result.data['chat_id']}；当前客户端无法独立回读验证。", True


def format_account_inspection_markdown(sanitized: dict[str, Any]) -> str:
    summary = sanitized.get("summary", {})
    lines = ["## Gemini 账号能力状态"]
    if summary:
        for key, value in summary.items():
            lines.append(f"- {key}: {value}")
    rpc = sanitized.get("rpc", {})
    if rpc:
        lines.extend(["", "## Web RPC 探测"])
        for name, payload in rpc.items():
            ok = "可用" if payload.get("ok") else "不可用"
            status_code = payload.get("status_code")
            reject_code = payload.get("reject_code")
            suffix = f" HTTP {status_code}" if status_code else ""
            if reject_code:
                suffix += f" reject={reject_code}"
            lines.append(f"- {name}: {ok}{suffix}")
    return "\n".join(lines)


def format_feature_probes_markdown(payload: dict[str, Any], surface: str) -> str:
    results = payload["results"]
    lines = [
        "## Gemini Web 功能探测",
        f"范围: {surface}",
        f"可用: {payload['ok_count']}/{payload['count']}",
    ]
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in results:
        grouped.setdefault(item["surface"], []).append(item)
    for group_name, items in grouped.items():
        lines.extend(["", f"### {group_name}"])
        for item in items:
            status = "可达" if item.get("ok") else "不可达"
            reject = item.get("reject_code")
            suffix = f", reject={reject}" if reject is not None else ""
            if item.get("error_code"):
                suffix += f", error={item['error_code']} ({item.get('error_type', 'Exception')})"
            lines.append(f"- {item['name']} ({item['rpcid']}): {status}{suffix}")
    lines.append("\n说明: 输出已省略原始响应正文和账号内容。")
    return "\n".join(lines)


def format_public_links_markdown(payload: dict[str, Any], links: list[dict[str, Any]]) -> str:
    if not links:
        return "暂无公开链接。"
    lines = [
        "## Gemini 公开链接",
        f"共 {payload['total_count']} 条；当前 offset={payload['offset']} count={payload['count']}",
    ]
    for idx, link in enumerate(links, payload["offset"] + 1):
        title = link.get("title") or "(untitled)"
        disabled = "禁用" if link.get("disabled") else "启用"
        url = link.get("url") or "(no url)"
        lines.append(f"{idx}. {title} [{disabled}]\n   ID: {link.get('id', '')}\n   URL: {url}")
    if payload["has_more"]:
        lines.append(f"\n下一页: offset={payload['next_offset']}")
    return "\n".join(lines)


def format_usage_limits_markdown(
    scope: str,
    results: list[dict[str, Any]],
    usage_info: dict[str, Any] | None,
    quota_formatter: Callable[[dict[str, Any]], str] | None = None,
) -> str:
    lines = ["## Gemini 用量限额", f"范围: {scope}"]
    if usage_info is not None and quota_formatter is not None:
        lines.extend(["", quota_formatter(usage_info)])
    for result in results:
        lines.extend(["", f"### {result['name']}"])
        if not result["entries"]:
            lines.append("- 暂无条目")
            continue
        for item in result["entries"]:
            reset = f", reset={item['reset_time']}" if item.get("reset_time") else ""
            lines.append(
                "- key={key}, status={status}, tier={tier}, limit={limit}, remaining={remaining}{reset}".format(
                    key=item.get("key"),
                    status=item.get("status"),
                    tier=item.get("tier"),
                    limit=item.get("limit_value"),
                    remaining=item.get("remaining_value"),
                    reset=reset,
                )
            )
    return "\n".join(lines)


def format_library_capabilities_markdown(payload: dict[str, Any], page: list[dict[str, Any]]) -> str:
    if not page:
        return "暂无 Library 能力条目。"
    lines = [
        "## Gemini Library 能力",
        f"共 {payload['total_count']} 条；当前 offset={payload['offset']} count={payload['count']}",
    ]
    for idx, item in enumerate(page, payload["offset"] + 1):
        aliases = ", ".join(item.get("aliases", []))
        details = f"\n   {item['details']}" if item.get("details") else ""
        lines.append(f"{idx}. {item.get('name') or aliases}\n   {item.get('description', '')}{details}")
    if payload["has_more"]:
        lines.append(f"\n下一页: offset={payload['next_offset']}")
    return "\n".join(lines)


def format_native_notebooks_markdown(payload: dict[str, Any], page: list[dict[str, Any]]) -> str:
    if not page:
        return "暂无 Gemini 原生笔记本。"
    lines = [
        "## Gemini 原生笔记本",
        f"共 {payload['total_count']} 个；当前 offset={payload['offset']} count={payload['count']}",
    ]
    for idx, item in enumerate(page, payload["offset"] + 1):
        emoji = f"{item['emoji']} " if item.get("emoji") else ""
        sources = f" · sources={item['source_count']}" if item.get("source_count") is not None else ""
        lines.append(f"{idx}. {emoji}{item.get('title') or '(untitled)'}{sources}\n   ID: {item.get('id', '')}")
    if payload["has_more"]:
        lines.append(f"\n下一页: offset={payload['next_offset']}")
    return "\n".join(lines)


def format_notebook_chats_markdown(
    notebook: dict[str, Any], payload: dict[str, Any], items: list[dict[str, Any]],
) -> str:
    lines = [
        f"## Notebook Chats: {notebook.get('title') or notebook['id']}",
        f"当前 offset={payload['offset']} count={payload['count']}；fetched={payload['diagnostic']['fetched_count']}",
    ]
    if not items:
        lines.append("- 暂无最近对话。")
    for idx, item in enumerate(items, payload["offset"] + 1):
        time_text = f" · {item['time']}" if item.get("time") else ""
        lines.append(f"{idx}. {item.get('title') or '(untitled)'} (ID: {item.get('id', '')}){time_text}")
    if payload["has_more"]:
        lines.append(f"\n下一页: offset={payload['next_offset']}")
    return "\n".join(lines)


def format_move_chat_to_notebook_text(clean_chat_id: str, payload: dict[str, Any]) -> str:
    notebook = payload.get("notebook") or {}
    if payload["ok"] and payload["verified_in_target_notebook"]:
        return f"✅ 已移动聊天 {clean_chat_id} 到笔记本: {notebook.get('title')} ({notebook.get('id')})"
    if payload.get("accepted"):
        return (
            f"⚠️ Gemini 接受了移动请求，但目标笔记本最近对话列表未验证到 {clean_chat_id}。"
            "请稍后用 gemini_list_notebook_chats 复查。"
        )
    if payload.get("status_code") == 200:
        return (
            f"⚠️ 移动请求未获确认: {clean_chat_id}；"
            f"RPC 解析状态: {payload['parser_status']}，读回状态: {payload['verification_status']}。"
            "请用 gemini_list_notebook_chats 复查。"
        )
    return f"❌ 移动聊天失败: {clean_chat_id}"


def _enabled_label(enabled: Any) -> str:
    return "enabled" if enabled is True else "disabled" if enabled is False else "unknown"


def format_scheduled_list_markdown(scope: str, result: dict[str, Any], diagnostic: dict[str, Any]) -> str:
    lines = ["## Gemini 定时操作", f"范围: {scope}", "", f"### {result['name']}"]
    if not result["items"]:
        lines.append("- 暂无条目")
        if diagnostic.get("empty_hint"):
            lines.append(f"- 诊断: {diagnostic['empty_hint']}")
    for item in result["items"]:
        enabled_text = _enabled_label(item.get("enabled"))
        label = f", label={item['schedule_label']}" if item.get("schedule_label") else ""
        hour_text = f", hour={item['hour']}" if item.get("hour") is not None else ""
        timezone_text = f", timezone={item['timezone_name']}" if item.get("timezone_name") else ""
        lines.append(
            f"- {item.get('title') or '(untitled)'} ({item.get('id', '')}) [{enabled_text}]{label}{hour_text}{timezone_text}"
        )
    if result["has_more"] and result.get("next_offset") is not None:
        lines.append(f"- 下一页: offset={result['next_offset']}")
    return "\n".join(lines)


def format_scheduled_get_markdown(clean_id: str, item: dict[str, Any] | None, diagnostic: dict[str, Any]) -> str:
    if not item:
        hint = f" {diagnostic['empty_hint']}" if diagnostic.get("empty_hint") else ""
        return f"未读取到定时操作: {clean_id}.{hint}"
    enabled_text = _enabled_label(item.get("enabled"))
    label = f"\n计划: {item['schedule_label']}" if item.get("schedule_label") else ""
    hour_text = f"\n小时: {item['hour']}" if item.get("hour") is not None else ""
    timezone_text = f"\n时区: {item['timezone_name']}" if item.get("timezone_name") else ""
    return (
        f"## Gemini 定时操作\n"
        f"ID: {item.get('id', clean_id)}\n"
        f"标题: {item.get('title') or '(untitled)'}\n"
        f"状态: {enabled_text}{label}{hour_text}{timezone_text}"
    )


def format_scheduled_create_text(payload: dict[str, Any]) -> str:
    if payload["ok"]:
        label = f" ({payload['schedule_label']})" if payload.get("schedule_label") else ""
        if payload["visible_in_registry"]:
            return f"✅ 已创建 Gemini 定时操作: {payload['title']} [{payload['id']}]{label}"
        if payload["readable_by_id_after_create"]:
            return (
                f"✅ 已创建 Gemini 定时操作: {payload['title']} [{payload['id']}]{label}；"
                "按 ID 可读取，但当前 registry 未显示，请核对 Gemini 账号/profile 上下文。"
            )
        return (
            f"⚠️ 创建请求返回定时操作 ID {payload['id']}，但读回尚未证实创建；"
            f"校验状态: {payload['verification_status']}。"
            "请用 gemini_list_scheduled_actions 核对 cookie/session 的账号上下文。"
        )
    return (
        "⚠️ 创建请求未获确认；"
        + ("未在响应中解析到定时操作 id。" if not payload["id"] else f"响应中返回 ID {payload['id']}。")
        + "请用 gemini_list_scheduled_actions 核对。"
    )


def format_scheduled_delete_text(clean_id: str, payload: dict[str, Any]) -> str:
    if payload["ok"]:
        if payload["deleted_by_id_after_delete"] is True:
            return f"✅ 已删除 Gemini 定时操作: {clean_id}；按 ID 校验状态为 deleted。"
        if payload["verification_status"] == "not_visible_not_readable_by_id":
            return f"✅ 已删除 Gemini 定时操作: {clean_id}；列表和按 ID 读回均未找到。"
        if payload["readable_by_id_after_delete"] is True:
            return (
                f"⚠️ 删除 RPC 已被 Gemini 接受: {clean_id}；"
                f"但按 ID 仍可读取，校验状态: {payload['verification_status']}。请在 Gemini UI 中核对。"
            )
        if payload["verification_status"] in {"registry_empty_unverified", "registry_empty_not_readable_by_id"}:
            return f"⚠️ 删除请求已被 Gemini 接受: {clean_id}；当前 registry 为空，按 ID 校验状态: {payload['verification_status']}。"
        return f"⚠️ 删除请求已被 Gemini 接受: {clean_id}；校验状态: {payload['verification_status']}"
    return f"⚠️ 删除请求已发送，但响应无法确认: {clean_id}；校验状态: {payload['verification_status']}"


def format_tool_modes_markdown(payload: dict[str, Any], page: list[dict[str, Any]], leading_enabled: Any) -> str:
    if not page:
        return "暂无工具模式状态条目。"
    lines = [
        "## Gemini 工具/模式状态",
        f"共 {payload['total_count']} 条；当前 offset={payload['offset']} count={payload['count']}；leading_enabled={leading_enabled}",
    ]
    for item in page:
        lines.append(
            "- mode_id={mode_id}, available={available}, quota={quota}, used={used}, state={state}".format(
                mode_id=item.get("mode_id"),
                available=item.get("available"),
                quota=item.get("quota_value"),
                used=item.get("used_value"),
                state=item.get("state"),
            )
        )
    if payload["has_more"]:
        lines.append(f"\n下一页: offset={payload['next_offset']}")
    lines.append("\n说明: mode_id 是 Gemini Web 内部枚举，语义可能漂移。")
    return "\n".join(lines)


def format_runtime_models_markdown(models: Iterable[Any] | None) -> str:
    model_items = list(models) if models else []
    if not model_items:
        return MODEL_CATALOG_HEADER + "- 暂无运行时模型注册表；请确认 Cookie 和账户状态后重试。"
    lines = [MODEL_CATALOG_HEADER]
    for model in model_items:
        display_name = getattr(model, "display_name", "") or "Unnamed"
        model_name = getattr(model, "model_name", "") or "unknown"
        available = "可用" if getattr(model, "is_available", True) else "不可用"
        description = getattr(model, "description", "") or "无描述"
        lines.append(f"- {display_name}: {model_name} ({available})\n  {description}")
    return "\n".join(lines)


def format_gems_list_markdown(gems: Iterable[Any]) -> str:
    lines = ["## 💎 Gems 列表"]
    for idx, gem in enumerate(gems, 1):
        gem_name = getattr(gem, "name", "Untitled")
        gem_id_val = getattr(gem, "id", "")
        gem_desc = getattr(gem, "description", "")[:30]
        lines.append(f"{idx}. {gem_name} (ID: {gem_id_val})\n   {gem_desc}")
    return "\n".join(lines)

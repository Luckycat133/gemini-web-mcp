"""
预设提示词库 MCP 工具
支持提示词的 CRUD 操作和分类管理
"""

import logging
import threading
from dataclasses import dataclass
from typing import Literal, Optional

from ..adapters.mcp_sdk import MCPServer, TextContent
from ..adapters.prompt_text import primary_prompt_detail, prompt_label, prompt_summary, prompt_text

from .annotations import DESTRUCTIVE_LOCAL
from ..services.prompt_catalog import PrimaryPromptManager, prompt_error_message

logger = logging.getLogger(__name__)

DEFAULT_PROMPTS_FILE = "prompts.json"


class PromptManager(PrimaryPromptManager):
    """Keep the primary catalog's existing default path and UUID interface."""

    def __init__(self, file_path: str = DEFAULT_PROMPTS_FILE):
        super().__init__(file_path)


_prompt_manager: Optional[PromptManager] = None
_prompt_manager_lock = threading.Lock()


def get_prompt_manager() -> PromptManager:
    global _prompt_manager
    with _prompt_manager_lock:
        if _prompt_manager is None:
            _prompt_manager = PromptManager()
        return _prompt_manager



@dataclass(frozen=True)
class _PromptFields:
    """Optional prompt attributes shared by the create/update actions."""

    name: Optional[str]
    content: Optional[str]
    category: Optional[str]
    description: Optional[str]


def _prompt_list_text(manager: PromptManager, category: Optional[str]) -> list[TextContent]:
    prompts = manager.list_prompts(category=category)
    metadata = {"ok": True, "action": "list", "category": category, "count": len(prompts),
                "items": [prompt_summary(item) for item in prompts]}
    if not prompts:
        cat_text = f" (分类: {prompt_label(category or '未分类')})" if category is not None else ""
        return [prompt_text(f"暂无提示词{cat_text}。", **metadata)]

    prompt_list = ["## 📝 预设提示词"]
    if category is not None:
        prompt_list.append(f"**分类**: {prompt_label(category or '未分类')}")
    prompt_list.append("")
    for i, item in enumerate(prompts, 1):
        prompt_list.append(f"{i}. {prompt_label(item['name'])} (ID: {prompt_label(item['id'])})")
        prompt_list.append(f"   分类: {prompt_label(item.get('category') or '未分类')}")
        if item.get("description"):
            prompt_list.append(f"   描述: {prompt_label(item['description'])}")
        prompt_list.append("")
    return [prompt_text("\n".join(prompt_list), **metadata)]


def _prompt_categories_text(manager: PromptManager) -> list[TextContent]:
    counts = manager.category_counts()
    metadata = {"ok": True, "action": "list_categories", "count": len(counts),
                "items": [{"category": category, "count": count} for category, count in counts.items()]}
    if not counts:
        return [prompt_text("暂无分类。", **metadata)]
    category_list = ["## 🏷️ 提示词分类"]
    for i, (cat, count) in enumerate(counts.items(), 1):
        category_list.append(f"{i}. {prompt_label(cat or '未分类')} ({count} 个提示词)")
    return [prompt_text("\n".join(category_list), **metadata)]


def _prompt_get_text(manager: PromptManager, prompt_id: Optional[str]) -> list[TextContent]:
    if not prompt_id:
        return [TextContent(type="text", text="❌ 需要提供 prompt_id。")]
    prompt = manager.get_prompt(prompt_id)
    if not prompt:
        return [TextContent(type="text", text=f"❌ 未找到 ID 为 {prompt_label(prompt_id)} 的提示词。")]
    return primary_prompt_detail(prompt)


def _prompt_create_text(manager: PromptManager, fields: _PromptFields) -> list[TextContent]:
    if not fields.name or not fields.content:
        return [TextContent(type="text", text="❌ 创建提示词需要提供 name 和 content。")]
    
    category = fields.category if fields.category is not None else "通用"
    prompt_id = manager.create_prompt(
        name=fields.name, content=fields.content, category=category, description=fields.description or "",
    )
    text = (f"✅ 提示词创建成功！\nID: {prompt_label(prompt_id)}"
            f"\n名称: {prompt_label(fields.name)}\n分类: {prompt_label(category or '未分类')}")
    return [prompt_text(text, ok=True, action="create", prompt_id=prompt_id, name=fields.name,
                        category=category, outcome="created")]


def _prompt_update_text(manager: PromptManager, prompt_id: Optional[str], fields: _PromptFields) -> list[TextContent]:
    if not prompt_id:
        return [TextContent(type="text", text="❌ 更新提示词需要提供 prompt_id。")]
    
    saved = manager.update_receipt(
        prompt_id=prompt_id,
        name=fields.name,
        content=fields.content,
        category=fields.category,
        description=fields.description
    )
    if saved is None:
        return [TextContent(type="text", text=f"❌ 未找到 ID 为 {prompt_label(prompt_id)} 的提示词。")]
    suffix = "（无需更改）" if saved.outcome == "unchanged" else ""
    return [prompt_text(f"✅ 提示词 {prompt_label(saved.prompt_id)} 更新成功{suffix}。",
                        ok=True, action="update", prompt_id=saved.prompt_id, name=saved.name,
                        category=saved.category, outcome=saved.outcome)]


def _prompt_delete_text(manager: PromptManager, prompt_id: Optional[str]) -> list[TextContent]:
    if not prompt_id:
        return [TextContent(type="text", text="❌ 删除提示词需要提供 prompt_id。")]
    
    saved = manager.delete_receipt(prompt_id)
    if saved is None:
        return [TextContent(type="text", text=f"❌ 未找到 ID 为 {prompt_label(prompt_id)} 的提示词。")]
    return [prompt_text(f"✅ 提示词 {prompt_label(saved.prompt_id)} 删除成功。",
                        ok=True, action="delete", prompt_id=saved.prompt_id, name=saved.name,
                        category=saved.category, outcome=saved.outcome)]


def register_prompts_tools(mcp: MCPServer):

    @mcp.tool(annotations=DESTRUCTIVE_LOCAL)
    async def gemini_manage_prompts(
        action: Literal["list", "list_categories", "get", "create", "update", "delete"],
        prompt_id: Optional[str] = None,
        name: Optional[str] = None,
        content: Optional[str] = None,
        category: Optional[str] = None,
        description: Optional[str] = None,
    ) -> list[TextContent]:
        """
        管理预设提示词库。
        
        参数:
        - action: list, list_categories, get, create, update, delete
        - prompt_id: 提示词 ID（get/update/delete 时需要）
        - name: 提示词名称（create/update 时需要）
        - content: 提示词内容（create/update 时需要）
        - category: 分类（可选，默认"通用"）
        - description: 描述（可选）
        """
        try:
            manager = get_prompt_manager()
            if action == "list":
                return _prompt_list_text(manager, category)
            if action == "list_categories":
                return _prompt_categories_text(manager)
            if action == "get":
                return _prompt_get_text(manager, prompt_id)
            if action == "create":
                return _prompt_create_text(manager, _PromptFields(name=name, content=content, category=category, description=description))
            if action == "update":
                return _prompt_update_text(manager, prompt_id, _PromptFields(name=name, content=content, category=category, description=description))
            if action == "delete":
                return _prompt_delete_text(manager, prompt_id)

            return [TextContent(type="text", text="❌ 无效的 action。")]

        except Exception as e:
            logger.error("提示词操作失败 error_type=%s", type(e).__name__)
            return [TextContent(type="text", text=f"❌ 失败: {prompt_error_message(e)}")]

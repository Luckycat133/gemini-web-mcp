"""Observed Gemini Web Pro UI capability snapshot and probe registry."""

from gemini_web_core.infrastructure.rpc_contracts import WEB_FEATURE_PROBES as RPC_WEB_FEATURE_PROBES

WEB_UI_CAPABILITIES = {
    "observed_at": "2026-11-01",
    "account_tier": "Gemini Web Pro",
    "locale": "zh-CN",
    "models": [
        {
            "alias": "flash-lite",
            "display_name": "3.5 Flash-Lite",
            "description": "极速回答",
            "thinking_mode_id": 6,
            "advanced_only": False,
        },
        {
            "alias": "flash",
            "display_name": "3.8 Flash",
            "description": "全方位帮助",
            "thinking_mode_id": 1,
            "advanced_only": False,
        },
        {
            "alias": "pro",
            "display_name": "3.1 Pro",
            "description": "高级推理",
            "thinking_mode_id": 3,
            "advanced_only": True,
        },
        {
            "alias": "argon",
            "display_name": "4 Argon",
            "description": "写作、创意与特别困难的推理；依运行时注册表解析",
            "thinking_mode_id": None,
            "advanced_only": None,
        },
    ],
    "thinking_levels": [
        {
            "id": "low",
            "display_name": "低",
            "description": "快速高效；standard 是兼容别名",
            "level_id": 1,
        },
        {
            "id": "medium",
            "display_name": "中",
            "description": "深度适中",
            "level_id": 4,
        },
        {
            "id": "high",
            "display_name": "高",
            "description": "超级详尽；extended 是兼容别名",
            "level_id": 2,
        },
    ],
    "tool_menu": [
        {"name": "upload_file", "label": "上传文件", "coverage": "gemini_upload_file"},
        {"name": "google_drive", "label": "从云端硬盘添加", "coverage": "ui_only"},
        {"name": "import_code", "label": "导入代码", "coverage": "local_file_only"},
        {"name": "create_image", "label": "图片", "coverage": "gemini_generate_media"},
        {"name": "create_video", "label": "视频", "coverage": "implemented"},
        {"name": "canvas", "label": "Canvas", "coverage": "library_capability"},
        {"name": "deep_research", "label": "Deep Research", "coverage": "gemini_deep_research"},
        {"name": "create_music", "label": "音乐", "coverage": "gemini_generate_music"},
        {"name": "guided_learning", "label": "学习辅导", "coverage": "library_capability"},
        {"name": "personalization_labs", "label": "个性化 / Labs", "coverage": "probe_only"},
    ],
    "settings_menu": [
        {"name": "activity", "label": "活动记录", "coverage": "external_google_activity"},
        {"name": "personalization", "label": "个性化智能服务", "coverage": "probe_only"},
        {"name": "memory_import", "label": "将记忆导入 Gemini", "coverage": "probe_only"},
        {"name": "usage_limits", "label": "用量限额", "coverage": "gemini_get_usage_limits"},
        {
            "name": "scheduled_actions",
            "label": "定时操作",
            "coverage": "gemini_list_scheduled_actions / gemini_get_scheduled_action / gemini_create_scheduled_action / gemini_delete_scheduled_action",
        },
        {"name": "gems", "label": "Gem", "coverage": "gemini_manage_gems"},
        {"name": "public_links", "label": "你的公开链接", "coverage": "gemini_list_public_links"},
        {"name": "theme", "label": "主题", "coverage": "ui_only"},
        {"name": "subscription", "label": "管理订阅", "coverage": "external_google_one"},
        {"name": "ultra_upsell", "label": "升级到 Google AI Ultra", "coverage": "external_google_one"},
        {"name": "notebooklm", "label": "NotebookLM", "coverage": "gemini_notebooks / gemini_manage_notebook"},
        {"name": "feedback", "label": "发送反馈", "coverage": "ui_only"},
        {"name": "help", "label": "帮助", "coverage": "ui_only"},
        {"name": "location", "label": "位置", "coverage": "ui_only"},
    ],
    "notes": [
        "The four-model picker and music duration options were rechecked in a signed-in Chrome session on 2026-10-31; other menu and settings entries retain older evidence.",
        "Runtime model registry is still preferred when available.",
        "Argon aliases resolve only to an exactly discovered family; no static model ID or numeric selector is asserted.",
        "Flash defaults search and multimodal work; Flash-Lite requires fresh same-account basic Flash quota exhaustion evidence and uses fixed, non-selectable thinking.",
        "Authorized bootstrap and public frontend confirm low/medium/high map to 1/4/2; request body and model header stay aligned. standard/extended remain compatible aliases; Lite thinking remains locked.",
        "Task browser and action-permission preferences use gemini_preferences. Read-back proves stored_preference only; effective behavior is unknown and native confirmation may still appear.",
        "Local code-file understanding is available; native repository import, Drive pickers, link mutation and memory import are not covered by that file-upload path.",
        "Chat scheduled actions support daily create and explicit delete. Task has separate six-frequency schedule actions; event triggers and notification preferences are not covered.",
        "Notebook picker and project metadata are two views of Gemini Notebook. gemini_manage_notebook supports plaintext, web URLs and UTF-8 .txt sources with independent read-back.",
        "gemini_manage_gems lists a strictly verified custom Gem catalog, excluding SDK presets; missing custom-list evidence cannot prove an empty list or deletion.",
        "Probe tools intentionally omit raw response bodies and private account content.",
    ],
}

# Compatibility export backed by the executable RPC registry.
WEB_FEATURE_PROBES = list(RPC_WEB_FEATURE_PROBES)

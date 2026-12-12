"""The native AX backend preserves the local card context needed for safe approvals."""

from types import SimpleNamespace

from src.infrastructure.macos_ax import _NativeAXRuntime
from src.services.web_task_approvals import _find_local_mac_app_approval_button


def _runtime():
    nodes = {
        1: {"AXRole": "AXWindow", "AXTitle": "Gemini - Scheduled"},
        2: {"AXRole": "AXButton", "AXDescription": "“Scheduled”，需要注意",
            "AXIdentifier": "sidebar.conversation.c_scheduled"},
        3: {"AXRole": "AXGroup", "AXDescription": "要运行“Run Script”吗？"},
        4: {"AXRole": "AXStaticText", "AXValue": "Allow Gemini to run Run Script on your machine?"},
        5: {"AXRole": "AXButton", "AXDescription": "取消", "AXIdentifier": "tab_stop_取消"},
        6: {"AXRole": "AXButton", "AXDescription": "允许", "AXIdentifier": "tab_stop_允许"},
    }
    arrays = {200: [1], 1001: [2, 3], 1003: [4, 5, 6]}
    runtime = _NativeAXRuntime.__new__(_NativeAXRuntime)
    runtime._cf_arr_tid = 1
    runtime._asvc = SimpleNamespace(AXUIElementCreateApplication=lambda _pid: 100)
    runtime._cf = SimpleNamespace(
        CFGetTypeID=lambda _ref: 1,
        CFArrayGetCount=lambda ref: len(arrays[ref.value]),
        CFArrayGetValueAtIndex=lambda ref, index: arrays[ref.value][index],
    )
    runtime._ax_attr = lambda elem, attr: (200 if elem == 100 else None) if attr == "AXWindows" else (
        1000 + elem if attr == "AXChildren" and 1000 + elem in arrays else None
    )
    runtime._ax_str = lambda elem, attr: nodes.get(elem, {}).get(attr, "")
    runtime._ax_bool = lambda *_: True
    runtime._ax_supports_press = lambda *_: True
    runtime._retain = lambda elem: elem
    runtime._release = lambda _elem: None
    snapshots = {}

    def store(elements):
        snapshots.update(elements)
        return "native-snapshot"

    runtime._store_snapshot = store
    return runtime, snapshots


def test_native_ax_keeps_local_group_text_and_buttons_bound_to_snapshot():
    runtime, elements = _runtime()
    result = runtime.get_window_state(pid=1, window_id=0, query="允许|取消|Allow|sidebar.conversation.")
    assert result["truncated"] is False
    found = _find_local_mac_app_approval_button(result["tree_markdown"], result["snapshot_id"])
    assert found is not None and found[1] == "允许"
    row = int(found[0].split(":")[-1])
    assert elements[row] == 6


def test_native_ax_reports_truncation_instead_of_implying_card_disappeared():
    runtime, _elements = _runtime()
    result = runtime.get_window_state(pid=1, window_id=0, query="允许|取消|Allow", max_elements=2)
    assert result["truncated"] is True


def test_native_ax_extracts_child_static_text_when_button_title_and_description_are_empty():
    runtime, elements = _runtime()
    nodes = {
        1: {"AXRole": "AXWindow", "AXTitle": "Gemini - ChildText"},
        2: {"AXRole": "AXGroup", "AXDescription": "要允许“GitHub MCP Server”吗？"},
        3: {"AXRole": "AXButton"},
        4: {"AXRole": "AXStaticText", "AXValue": "不允许"},
        5: {"AXRole": "AXButton"},
        6: {"AXRole": "AXStaticText", "AXValue": "始终允许"},
    }
    arrays = {200: [1], 1001: [2], 1002: [3, 5], 1003: [4], 1005: [6]}
    runtime._cf = SimpleNamespace(
        CFGetTypeID=lambda _ref: 1,
        CFArrayGetCount=lambda ref: len(arrays[ref.value]),
        CFArrayGetValueAtIndex=lambda ref, index: arrays[ref.value][index],
    )
    runtime._ax_attr = lambda elem, attr: (200 if elem == 100 else None) if attr == "AXWindows" else (
        1000 + elem if attr == "AXChildren" and 1000 + elem in arrays else None
    )
    runtime._ax_str = lambda elem, attr: nodes.get(elem, {}).get(attr, "")
    result = runtime.get_window_state(pid=1, window_id=0, query="始终允许|不允许")
    assert result["truncated"] is False
    assert "(始终允许)" in result["tree_markdown"]
    assert "(不允许)" in result["tree_markdown"]
    assert set(elements.values()) == {3, 5}

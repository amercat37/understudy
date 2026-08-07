import json

from understudy import db
from understudy.mcp_server import PROTOCOL_VERSION, dispatch, handle_message


def test_initialize(settings):
    resp = handle_message(settings, {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert resp["result"]["protocolVersion"] == PROTOCOL_VERSION
    assert resp["result"]["serverInfo"]["name"] == "understudy-control"


def test_tools_list_exposes_control_verbs(settings):
    resp = handle_message(settings, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = {t["name"] for t in resp["result"]["tools"]}
    assert {"list_tasks", "pause_task", "resume_task", "delete_task", "run_task_now"} <= names


def test_dispatch_list_and_pause(settings, synced_task):
    tasks = dispatch(settings, "list_tasks", {})
    assert tasks[0]["name"] == "ebay-messages"
    res = dispatch(settings, "pause_task", {"name": "ebay-messages"})
    assert res["enabled"] is False
    assert db.get_task(settings.db_path, "ebay-messages").enabled is False


def test_tools_call_returns_text_content(settings, synced_task):
    msg = {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
           "params": {"name": "list_tasks", "arguments": {}}}
    resp = handle_message(settings, msg)
    content = resp["result"]["content"][0]
    assert content["type"] == "text"
    parsed = json.loads(content["text"])
    assert parsed[0]["name"] == "ebay-messages"


def test_tools_call_unknown_tool_is_error(settings):
    msg = {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
           "params": {"name": "nope", "arguments": {}}}
    resp = handle_message(settings, msg)
    assert resp["result"]["isError"] is True


def test_notification_initialized_returns_none(settings):
    assert handle_message(settings, {"jsonrpc": "2.0", "method": "notifications/initialized"}) is None

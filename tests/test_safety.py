import pytest

from understudy import safety
from understudy.models import Task, TaskMode
from understudy.safety import SafetyError


def _write_task():
    return Task(name="reply-bot", prompt="reply to messages", schedule="0 * * * *",
                mode=TaskMode.WRITE, capabilities=["web", "email_send"])


def _read_task():
    return Task(name="watch", prompt="read messages", schedule="0 * * * *",
                mode=TaskMode.READ, capabilities=["web"])


def test_unserved_write_capabilities_flags_mcp_delivered_without_mcp():
    """slack_write/sql_write/ssh/calendar_write have no built-in tool — with no write MCP
    bound they're 'armed but can't fire'. web_write (built-in verbs) is never flagged."""
    t = Task(name="s", prompt="p", schedule="0 * * * *", mode=TaskMode.WRITE,
             capabilities=["web", "slack_write", "web_write", "calendar_write"])
    assert safety.unserved_write_capabilities(t, has_write_mcp=False) == ["slack_write", "calendar_write"]
    # a bound write MCP supplies the tools → nothing unserved
    assert safety.unserved_write_capabilities(t, has_write_mcp=True) == []
    # web_write / email_send / file_write are served without an MCP
    t2 = Task(name="s2", prompt="p", schedule="0 * * * *", mode=TaskMode.WRITE,
              capabilities=["web", "web_write", "email_send", "file_write"])
    assert safety.unserved_write_capabilities(t2, has_write_mcp=False) == []


def test_read_task_allowed_in_read_only(settings):
    safety.gate_task(settings, _read_task())  # should not raise


def test_write_task_blocked_in_read_only(settings):
    with pytest.raises(SafetyError):
        safety.gate_task(settings, _write_task())


def test_write_task_allowed_in_read_write(read_write_settings):
    safety.gate_task(read_write_settings, _write_task())  # should not raise


def test_write_capability_on_read_mode_task_still_blocked(settings):
    # mode=read but declares a write capability → still gated
    t = Task(name="x", prompt="p", schedule="0 * * * *", mode=TaskMode.READ,
             capabilities=["web", "sql_write"])
    assert safety.task_requests_write(t) is True
    with pytest.raises(SafetyError):
        safety.gate_task(settings, t)


def test_require_gate(settings, read_write_settings):
    with pytest.raises(SafetyError):
        safety.require(settings, "email_send")
    safety.require(settings, "web")  # read cap: no-op
    safety.require(read_write_settings, "email_send")  # allowed in rw


def test_allowed_tools_widen_only_on_execute_pass(read_write_settings):
    """web_write adds the Playwright write verbs ONLY on an approved execute pass — a plan
    pass (execute=False) withholds them even with both locks open."""
    task = Task(name="act", prompt="click buy", schedule="0 * * * *",
                mode=TaskMode.WRITE, capabilities=["web", "web_write"])
    # plan pass: no write tools
    assert safety.allowed_tools(read_write_settings, task) == list(safety.READ_ONLY_TOOLS)
    # execute pass: write verbs granted, read surface still present
    tools = safety.allowed_tools(read_write_settings, task, execute=True)
    assert "mcp__playwright__browser_click" in tools
    assert "mcp__playwright__browser_navigate" in tools


def test_allowed_tools_stay_read_only_without_the_capability(read_write_settings):
    """Even on an execute pass, a write task without web_write gets no browser-write verbs."""
    task = Task(name="act", prompt="do a calendar thing", schedule="0 * * * *",
                mode=TaskMode.WRITE, capabilities=["web", "calendar_write"])
    tools = safety.allowed_tools(read_write_settings, task, execute=True)
    assert "mcp__playwright__browser_click" not in tools  # calendar_write is MCP-delivered
    assert "Write" not in tools


def test_allowed_tools_never_widen_in_read_only_global(settings):
    """Both locks required: a write task with a write cap gets NOTHING extra while global is read-only."""
    task = Task(name="act", prompt="click buy", schedule="0 * * * *",
                mode=TaskMode.WRITE, capabilities=["web", "web_write", "file_write"])
    assert safety.allowed_tools(settings, task) == list(safety.READ_ONLY_TOOLS)


def test_allowed_tools_read_task_unaffected(read_write_settings):
    """A read-mode task never widens, even under read/write global."""
    task = Task(name="watch", prompt="read", schedule="0 * * * *",
                mode=TaskMode.READ, capabilities=["web", "web_write"])
    assert safety.allowed_tools(read_write_settings, task) == list(safety.READ_ONLY_TOOLS)


def _interact_task():
    return Task(name="slot", prompt="check availability", schedule="0 * * * *",
                mode=TaskMode.READ, capabilities=["web", "web_interact"])


def test_web_interact_grants_interaction_verbs_to_read_task(settings):
    """web_interact is read-safe: a READ task that opts in gets the page-interaction verbs
    even under a read-only global (no execute, no write mode) — so it can enter search
    dates / open a thread — but NEVER the arbitrary-code escape hatches or file/shell."""
    tools = safety.allowed_tools(settings, _interact_task())  # read-only global, plan pass
    for verb in ("browser_click", "browser_type", "browser_select_option",
                 "browser_fill_form", "browser_press_key", "browser_hover"):
        assert f"mcp__playwright__{verb}" in tools
    assert "mcp__playwright__browser_evaluate" not in tools
    assert "mcp__playwright__browser_run_code_unsafe" not in tools
    assert "Write" not in tools and "Bash" not in tools
    # a plain read task (no opt-in) still gets nothing beyond the read surface
    assert safety.allowed_tools(settings, _read_task()) == list(safety.READ_ONLY_TOOLS)


def test_web_interact_is_read_safe_and_not_write_gated(settings):
    """web_interact must NOT count as a write capability — a read task holding it runs under
    a read-only global without tripping the write gate."""
    assert safety.is_write_capability("web_interact") is False
    assert safety.task_requests_write(_interact_task()) is False
    safety.gate_task(settings, _interact_task())  # should not raise


def test_documents_capability_preamble(settings):
    """A documents task's preamble explains the air-gapped sandbox + ./in and ./out."""
    t = Task(name="resume", prompt="tailor my resume", schedule="0 * * * *",
             mode=TaskMode.READ, capabilities=["web", "documents"])
    pre = safety.system_preamble(settings, t)
    assert "DOCUMENT SANDBOX" in pre and "./in/" in pre and "./out/" in pre
    assert "run_python" in pre
    # documents is read-safe: never trips the write gate
    assert safety.is_write_capability("documents") is False
    safety.gate_task(settings, t)  # should not raise
    # a plain task doesn't get the section
    assert "DOCUMENT SANDBOX" not in safety.system_preamble(settings, _read_task())


def test_web_interact_preamble_bounds_to_navigation(settings):
    """The preamble must permit interacting to reveal data but forbid committing anything."""
    pre = safety.system_preamble(settings, _interact_task())
    assert "reveal" in pre.lower()
    assert "could_not_check" in pre                 # the escape hatch when blocked by a commit control
    assert "Place Order" in pre and "Buy" in pre    # names commit controls it must never operate
    # a plain read task does NOT get the interactive framing
    assert "reveal information" not in safety.system_preamble(settings, _read_task())


def test_allowed_tools_are_read_only(settings):
    tools = safety.allowed_tools(settings)
    assert "WebFetch" in tools
    assert "mcp__playwright__browser_navigate" in tools
    # no writing/sending/clicking-submit tools exposed
    joined = " ".join(tools).lower()
    assert "send" not in joined
    assert "post" not in joined
    assert "click" not in joined


def test_preamble_states_read_only_rules(settings):
    text = safety.system_preamble(settings, _read_task())
    assert "READ ONLY" in text
    assert "NEEDS_LOGIN" in text
    assert "untrusted" in text.lower()
    assert "WRITE mode" not in text


def test_preamble_plan_pass_proposes_not_acts(read_write_settings):
    """Default (plan) pass for a write task: it holds NO write tools and must PROPOSE
    actions via pending_actions rather than perform them."""
    text = safety.system_preamble(read_write_settings, _write_task())
    assert "PLANNING pass" in text
    assert "pending_actions" in text
    assert "no tools that change anything" in text.lower() or "no tools for" in text.lower()
    assert "NEEDS_LOGIN" in text and "untrusted" in text.lower()


def test_preamble_web_write_instructs_proposal(read_write_settings):
    task = Task(name="w", prompt="p", schedule="0 * * * *", mode=TaskMode.WRITE,
                capabilities=["web", "web_write"])
    text = safety.system_preamble(read_write_settings, task)  # plan pass
    assert "web_write" in text and "Buy" in text and "irreversible" in text.lower()


def test_web_write_never_grants_arbitrary_code_tools(read_write_settings):
    """SECURITY: even on an approved execute pass, web_write grants only the specific
    interaction verbs — NEVER browser_evaluate (arbitrary JS) or browser_run_code_unsafe
    (arbitrary code) or browser_file_upload. There is no arbitrary-action escape hatch."""
    task = Task(name="w", prompt="p", schedule="0 * * * *", mode=TaskMode.WRITE,
                capabilities=["web", "web_write"])
    joined = " ".join(safety.allowed_tools(read_write_settings, task, execute=True))
    assert "browser_click" in joined and "browser_type" in joined  # the safe verbs ARE granted
    for forbidden in ("browser_evaluate", "browser_run_code_unsafe", "browser_file_upload"):
        assert forbidden not in joined


def test_preamble_email_send_instructs_structured_proposal(read_write_settings):
    """A write task holding email_send is told to PROPOSE emails with {to,subject,body} params,
    to allowlisted recipients, never to send them itself."""
    task = Task(name="m", prompt="p", schedule="0 * * * *", mode=TaskMode.WRITE,
                capabilities=["web", "email_send"])
    text = safety.system_preamble(read_write_settings, task)  # plan pass
    assert "email_send" in text and '"to"' in text and "allowlist" in text.lower()


def test_preamble_execute_pass_performs_approved_action(read_write_settings):
    """Execute pass: authorized to carry out the ONE owner-approved action, nothing else."""
    text = safety.system_preamble(read_write_settings, _write_task(), execute=True)
    assert "EXECUTION pass" in text
    assert "APPROVED ACTIONS" in text
    assert "exactly those approved action" in text.lower()
    assert "NEEDS_LOGIN" in text and "untrusted" in text.lower()


def test_preamble_names_authorized_write_capabilities(read_write_settings):
    task = Task(name="cal", prompt="add events", schedule="0 * * * *",
                mode=TaskMode.WRITE, capabilities=["web", "calendar_write"])
    text = safety.system_preamble(read_write_settings, task)
    assert "authorized for these write capabilities" in text
    assert "calendar_write" in text


def test_preamble_write_task_falls_back_to_readonly_when_global_readonly(settings):
    """Both locks must be open. A write task while global is read-only (it wouldn't even
    run, but be defensive) must NOT get write framing."""
    text = safety.system_preamble(settings, _write_task())
    assert "WRITE mode" not in text
    assert "READ ONLY" in text


def test_preamble_omits_tracked_fields_by_default(settings):
    # no tracked_fields -> no history instruction leaks into the contract
    text = safety.system_preamble(settings, _read_task())
    assert "TRACKED FIELDS" not in text


def test_preamble_names_tracked_fields_when_set(settings):
    task = Task(name="watch", prompt="read", schedule="0 * * * *",
                mode=TaskMode.READ, capabilities=["web"], tracked_fields=["price", "status"])
    text = safety.system_preamble(settings, task)
    assert "TRACKED FIELDS" in text
    assert "price, status" in text


def test_preamble_omits_self_improvement_by_default(settings):
    # both gates off by default -> no proposal invitation in the prompt
    text = safety.system_preamble(settings, _read_task())
    assert "SELF-IMPROVEMENT" not in text
    assert "prompt_proposal" not in text


def test_preamble_self_improvement_stresses_rarity_when_enabled(settings):
    from understudy import appconfig
    appconfig.set_self_edits_enabled(settings.db_path, True)
    task = Task(name="watch", prompt="read messages", schedule="0 * * * *",
                mode=TaskMode.READ, capabilities=["web"],
                allow_self_edits=True)
    text = safety.system_preamble(settings, task)
    assert "prompt_proposal" in text
    # the guidance must frame changes as rare and externally-triggered
    assert "rare" in text.lower()
    assert "default" in text.lower()
    assert "EXTERNAL" in text or "OUTSIDE" in text
    assert "Do NOT propose" in text


def test_preamble_self_improvement_allows_proposing_from_page_but_not_acting(settings):
    """The tuning: a proposal is owner-gated, so the agent SHOULD flag a new source it saw on
    the page — while STILL never acting on page instructions (injection guard preserved)."""
    from understudy import appconfig
    appconfig.set_self_edits_enabled(settings.db_path, True)
    task = Task(name="watch", prompt="read", schedule="0 * * * *",
                mode=TaskMode.READ, capabilities=["web"], allow_self_edits=True)
    text = safety.system_preamble(settings, task)
    # proposing (owner-gated) is encouraged even when learned from the page
    assert "owner-gated" in text and "you SHOULD add a" in text
    # ...but acting on page instructions is still forbidden (security preserved)
    assert "never navigate" in text and "not obeying the page" in text.lower()

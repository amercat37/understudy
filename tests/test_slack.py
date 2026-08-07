from understudy.models import PendingAction, Run, RunStatus, Task, TaskMode
from understudy.slack import (SlackClient, build_action_blocks, build_approved_blocks,
                              notify_pending_actions, notify_run)


class FakePoster:
    def __init__(self, ok=True):
        self.calls = []
        self.ok = ok

    def __call__(self, url, payload, headers):
        self.calls.append((url, payload, headers))
        return (200 if self.ok else 500), {"ok": self.ok, "error": None if self.ok else "boom"}


def test_post_success(settings):
    poster = FakePoster(ok=True)
    client = SlackClient(settings, post_fn=poster)
    assert client.post("hello") is True
    assert poster.calls[0][1]["channel"] == settings.slack_channel
    assert "Bearer" in poster.calls[0][2]["Authorization"]


def test_post_failure_returns_false(settings):
    client = SlackClient(settings, post_fn=FakePoster(ok=False))
    assert client.post("hi") is False


def test_post_skipped_when_unconfigured():
    from understudy.config import Settings
    client = SlackClient(Settings(), post_fn=FakePoster())
    assert client.post("hi") is False


def test_notify_run_ok_stays_quiet(settings):
    # change notifications go via notify.notify_result, not notify_run — an OK run
    # produces no STATUS warning here.
    poster = FakePoster()
    client = SlackClient(settings, post_fn=poster)
    run = Run(task_id=1, run_id="r1", status=RunStatus.OK, new_findings=1)
    assert notify_run(client, "watch", "ebay", run) is False
    assert poster.calls == []


def test_notify_run_no_change_stays_quiet(settings):
    poster = FakePoster()
    client = SlackClient(settings, post_fn=poster)
    run = Run(task_id=1, run_id="r1", status=RunStatus.NO_CHANGE, new_findings=0)
    assert notify_run(client, "watch", "ebay", run) is False
    assert poster.calls == []


def test_notify_run_needs_login_alerts(settings):
    poster = FakePoster()
    client = SlackClient(settings, post_fn=poster)
    run = Run(task_id=1, run_id="r1", status=RunStatus.NEEDS_LOGIN)
    assert notify_run(client, "watch", "ebay", run) is True
    assert "re-login" in poster.calls[0][1]["text"]


def test_notify_run_could_not_check_alerts(settings):
    poster = FakePoster()
    client = SlackClient(settings, post_fn=poster)
    run = Run(task_id=1, run_id="r1", status=RunStatus.COULD_NOT_CHECK, error="503")
    assert notify_run(client, "watch", "ebay", run) is True
    assert "couldn't check" in poster.calls[0][1]["text"].lower()


def test_slack_escape_neutralizes_mentions_and_links():
    from understudy.slack import slack_escape
    out = slack_escape("New: <!channel> ping <@U1> & masked <http://evil|click>")
    assert "<!channel>" not in out and "<@U1>" not in out and "<http://evil|click>" not in out
    assert out == "New: &lt;!channel&gt; ping &lt;@U1&gt; &amp; masked &lt;http://evil|click&gt;"


def test_notify_run_escapes_agent_supplied_error(settings):
    """run.error can carry page/agent content — a status alert must not let it
    inject a Slack @channel mention."""
    poster = FakePoster()
    client = SlackClient(settings, post_fn=poster)
    run = Run(task_id=1, run_id="r1", status=RunStatus.ERROR, error="<!channel> everyone")
    notify_run(client, "watch", "ebay", run)
    assert "<!channel>" not in poster.calls[0][1]["text"]


# --- write-action approvals (build_action_blocks / build_approved_blocks / notify) ---
def _pa(desc, cap="slack_write", irreversible=True):
    return PendingAction(task_id=1, run_id="r", capability=cap, description=desc,
                         irreversible=irreversible)


def _wtask(name="qa-slack-write"):
    return Task(name=name, prompt="p", schedule="0 * * * *", mode=TaskMode.WRITE,
                capabilities=["slack_write"])


def test_build_action_blocks_has_approve_decline_with_task_value():
    _text, blocks = build_action_blocks("qa-slack-write", [_pa("post a message")])
    actions = [b for b in blocks if b["type"] == "actions"][0]
    ids = {e["action_id"]: e["value"] for e in actions["elements"]}
    assert ids == {"actions_approve": "qa-slack-write", "actions_decline": "qa-slack-write"}
    # Approve carries a confirm dialog (deliberate step); Decline is styled danger.
    approve = [e for e in actions["elements"] if e["action_id"] == "actions_approve"][0]
    assert approve.get("confirm") and approve["style"] == "primary"


def test_build_action_blocks_escapes_and_truncates():
    many = [_pa(f"do <thing> {i}") for i in range(12)]
    _text, blocks = build_action_blocks("t", many)
    body = blocks[1]["text"]["text"]
    assert "&lt;thing&gt;" in body        # untrusted description escaped for Slack
    assert "and 4 more" in body           # 12 actions -> 8 shown + "…and 4 more."


def test_build_approved_blocks_offers_run_with_confirm():
    _text, blocks = build_approved_blocks("t", 3, who=" by <@U1>")
    el = [b for b in blocks if b["type"] == "actions"][0]["elements"][0]
    assert el["action_id"] == "actions_run" and el["value"] == "t"
    assert el.get("confirm")   # running is the deliberate, irreversible second step


def test_notify_pending_actions_interactive_posts_buttons(settings):
    poster = FakePoster()
    notify_pending_actions(SlackClient(settings, post_fn=poster), _wtask(), [_pa("x")],
                           interactive=True)
    payload = poster.calls[0][1]
    assert any(b["type"] == "actions" for b in payload["blocks"])


def test_notify_pending_actions_plain_when_not_interactive(settings):
    poster = FakePoster()
    notify_pending_actions(SlackClient(settings, post_fn=poster), _wtask(), [_pa("x")],
                           interactive=False, plain_text="PLAIN TEXT")
    payload = poster.calls[0][1]
    assert "blocks" not in payload and payload["text"] == "PLAIN TEXT"


def test_notify_pending_actions_no_actions_falls_back_to_text(settings):
    poster = FakePoster()
    # interactive=True but empty list -> nothing to build buttons for; plain text
    notify_pending_actions(SlackClient(settings, post_fn=poster), _wtask(), [],
                           interactive=True, plain_text="NONE")
    payload = poster.calls[0][1]
    assert "blocks" not in payload

from understudy.config import Settings


def test_read_only_is_default():
    assert Settings().read_only is True
    assert Settings(safety_mode="read_write").read_only is False


def test_redact_masks_known_tokens():
    assert Settings.redact("sk-ant-oat01-abcdefghijkl") == "sk-ant-…ijkl"
    assert Settings.redact("xoxb-1234-5678-secretpart") == "xoxb-…part"
    assert Settings.redact("") == "(unset)"
    assert Settings.redact("shortsecret").startswith("sho")


def test_status_never_leaks_full_secrets(settings):
    status = settings.status()
    blob = str(status)
    assert "sk-ant-oat01-TESTONLYtoken1234" not in blob
    assert "xoxb-TEST-bot-token-abcd" not in blob
    # but it should report configured-ness
    assert status["claude_configured"] is True
    assert status["slack_configured"] is True
    assert status["read_only"] is True


def test_configured_helpers(settings):
    assert settings.claude_configured()
    assert settings.slack_configured()

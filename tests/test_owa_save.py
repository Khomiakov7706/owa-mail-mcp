from owa_mail_mcp.config import Settings
from owa_mail_mcp.setup import SetupApp


def test_saving_owa_mode_is_kept_and_shown(tmp_path, monkeypatch):
    monkeypatch.setenv("OWA_MAIL_CONFIG_DIR", str(tmp_path))
    app = SetupApp(backend_factory=lambda s: None)
    status, answer = app.save_account({"server": "owa.corp.test", "email": "ivan@corp.test", "username": "CORP\\ivan",
                                       "auth_type": "owa", "password": "p"})
    assert answer["ok"], answer
    assert Settings.load().backend == "owa"
    assert app.state()["account"]["auth_type"] == "owa"
    app.save_access({"allow_send": True})
    assert Settings.load().backend == "owa"

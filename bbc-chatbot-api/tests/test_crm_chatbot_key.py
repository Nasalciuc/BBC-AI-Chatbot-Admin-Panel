from app.services import crm


def test_key_header_sent_when_configured(monkeypatch):
    monkeypatch.setattr(crm.settings, "crm_chatbot_key", "k" * 40)
    assert crm._chatbot_key_header() == {"X-Chatbot-Key": "k" * 40}


def test_no_header_without_key(monkeypatch):
    monkeypatch.setattr(crm.settings, "crm_chatbot_key", "")
    assert crm._chatbot_key_header() == {}

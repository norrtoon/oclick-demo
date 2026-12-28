import pytest

import app.llm


@pytest.fixture(autouse=True)
def no_retry_pause(monkeypatch):
    monkeypatch.setattr(app.llm, "RETRY_PAUSE", 0)

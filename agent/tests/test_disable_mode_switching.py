"""DISABLE_MODE_SWITCHING reaches the root agent (#221)."""
import importlib

import pytest


@pytest.fixture
def reload_agent(monkeypatch):
    import dak_agent.agent as agent_module

    def _reload(value):
        if value is None:
            monkeypatch.delenv("DISABLE_MODE_SWITCHING", raising=False)
        else:
            monkeypatch.setenv("DISABLE_MODE_SWITCHING", value)
        return importlib.reload(agent_module).root_agent

    yield _reload
    monkeypatch.delenv("DISABLE_MODE_SWITCHING", raising=False)
    importlib.reload(agent_module)  # leave the module as the default env builds it


@pytest.mark.parametrize("value, expected", [(None, False), ("false", False), ("true", True), ("TRUE", True)])
def test_env_sets_disable_mode_switching(reload_agent, value, expected):
    assert reload_agent(value)._disable_mode_switching is expected

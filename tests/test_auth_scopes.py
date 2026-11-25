"""Équivalences de scopes du hub (rpg_gm_agents/auth.py) : tests unitaires purs, JAMAIS conditionnés à la présence de rpg-hub."""
import pytest


def test_hub_scope_vocabulary_is_accepted_for_users_only():
    from rpg_gm_agents.auth import Principal
    from rpg_gm_agents.errors import Forbidden

    def principal(use, *scope):
        return Principal({"sub": "user/x" if use == "user" else "service/x", "token_use": use, "scope": list(scope), "campaigns": {}})

    user = principal("user", "gm-agents:read", "gm-agents:write", "gm-agents:run")  # ce que le hub émet réellement
    for needed in ("gm-agents:turn", "gm-agents:consult", "gm-agents:generate", "gm-agents:run"):
        user.require_scope(needed)
    with pytest.raises(Forbidden):
        principal("user", "gm-agents:read").require_scope("gm-agents:turn")
    with pytest.raises(Forbidden):
        principal("user", "gm-agents:run").require_scope("gm-agents:generate")  # run n'ouvre pas la génération
    with pytest.raises(Forbidden):
        principal("service", "gm-agents:run").require_scope("gm-agents:turn")  # jamais pour un jeton machine
    principal("user", "gm-agents:turn").require_scope("gm-agents:turn")  # l'ancien scope reste accepté

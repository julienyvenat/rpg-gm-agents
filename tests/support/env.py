"""Environnement de test complet : service + faux modèle scripté + faux MCP + émetteur JWT."""
import json
import uuid

from fastapi.testclient import TestClient

from rpg_gm_agents.api.app import create_app
from rpg_gm_agents.auth import Authenticator, StaticMembership, make_jwks_cache
from rpg_gm_agents.config import Limits, Settings
from rpg_gm_agents.db import make_engine
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.fake import FakeProvider
from rpg_gm_agents.mcp_clients.backend import CallableBackend, ToolResult
from rpg_gm_agents.mcp_clients.tokens import StaticTokenProvider
from rpg_gm_agents.services import build_services
from rpg_gm_agents.mcp_clients.tokens import unverified_claims
from tests.support.identity import ISSUER, TestIssuer
from tests.support.world import World, calls

CAMPAIGN = "campaign/demo"


def parse_sse(text: str) -> list[dict]:
    out = []
    for block in text.strip().split("\n\n"):
        block = "\n".join(line for line in block.split("\n") if not line.startswith(":"))  # signe de vie
        if not block.strip():
            continue
        fields = dict(line.split(": ", 1) for line in block.split("\n"))
        out.append({"id": int(fields["id"]), "event": fields["event"], "data": json.loads(fields["data"])})
    return out


def intent(kind="action", summary="attack", target="gobelin", action_type="attack"):
    return {"intent": kind, "summary": summary, "target": target, "action_type": action_type}


def arbiter_out(pc, amount_roll="r1", **kw):
    base = {"action_type": "attack", "mechanical": True, "success": True, "summary": "hit", "roll_ids": ["r0", "r1"],
            "rule_refs": ["rules:equipment/longsword"], "refusal": None,
            "effects": [{"kind": "damage", "target_kind": "pc", "target": pc, "roll_ids": [amount_roll], "fraction": "full",
                         "damage_type": "slashing", "pool": None, "level": None, "condition": None,
                         "rule_refs": ["rules:equipment/longsword"], "note": ""}]}
    base.update(kw)
    return base


def action_script(pc, narration="Elarion encaisse le coup."):
    return [intent(),
            calls(("get_entity", {"type": "equipment", "slug_or_name": "longsword"}),
                  ("roll_dice", {"expression": "1d20+5", "reason": "attack"}),
                  ("roll_dice", {"expression": "1d8+3", "reason": "damage"})),
            "done", arbiter_out(pc), narration]


class Env:
    def __init__(self, tmp_path, script=None, *, delay=0.0, limits=None, env="dev", members=None, settings_over=None, planned=False,
                 provider=None, **svc_kw):
        self.issuer = TestIssuer()
        self.jwks_file = self.issuer.write_jwks(tmp_path / "jwks.json")
        self.world = World()
        self.pc = self.world.characters.add_pc(name="Elarion", hp=20)
        self.pc2 = self.world.characters.add_pc(name="Borin", hp=30)
        self.provider = provider or FakeProvider(script or [], delay=delay)
        self.settings = Settings(provider="fake", env=env if env == "dev" else "dev",
                                 limits=limits or Limits(max_tokens_per_turn=100_000, max_tokens_per_session=1_000_000,
                                                         max_eur_per_turn=1.0, max_eur_per_session=10.0),
                                 **({"media_watch_delays": (), "architect_portrait_delays": (0.0, 0.01, 0.01)}
                                    | (settings_over or {})))  # suivi des jobs media : opt-in par test ; portraits : attente brève
        table = members if members is not None else {("user/mj", CAMPAIGN): "gm", ("user/ana", CAMPAIGN): "player",
                                                     ("user/bob", CAMPAIGN): "player"}
        self.membership = StaticMembership(table)
        handler = self.world.characters.handler

        def characters(tool, args, token):
            if token != "T" and unverified_claims(token).get("sub") != "user/ana":  # seule Ana possède le PJ
                return {"id": f"character/{args['ident']}", "name": "Elarion"}  # vue publique : ni derived ni state
            return handler(tool, args, token)

        self.world.chars = CallableBackend(characters)
        backends = {"rules": self.world.rules, "characters": self.world.chars, "codex": self.world.codex,
                    "media": self.world.media}
        tokens = StaticTokenProvider({"rpg-rules": "T", "rpg-characters": "T", "rpg-codex": "T", "rpg-codex:player": "TP",
                                      "rpg-media": "T"})
        self.services = build_services(
            settings=self.settings, llm=LLMClient(self.provider, self.settings), backends=backends, tokens=tokens,
            membership=self.membership, engine=svc_kw.pop("engine", None) or make_engine("sqlite://"), enable_planned=planned,
            auth=Authenticator(make_jwks_cache(file=self.jwks_file, development=True), issuer=ISSUER), **svc_kw)
        self.app = create_app(self.services)
        self.client = TestClient(self.app)
        self.client.__enter__()  # boucle persistante : les tâches de fond (médias) survivent entre les requêtes

    def drain(self) -> None:
        """Attend les tâches de fond du service."""
        self.client.portal.call(self.services.turns.drain)
        if self.services.architect is not None:
            self.client.portal.call(self.services.architect.drain)

    def token(self, who="mj", scope=("gm-agents:turn",), **kw):
        sub = f"user/{who}"
        role = {"mj": "gm"}.get(who, "player")
        campaigns = kw.pop("campaigns", {CAMPAIGN: role})
        return self.issuer.mint(sub=sub, campaigns=campaigns, scope=scope, **kw)

    def ctoken(self, who="ana") -> str:
        """JWT d'audience rpg-characters du même utilisateur (en-tête X-Characters-Token)."""
        return self.issuer.mint(sub=f"user/{who}", aud="rpg-characters", scope=("characters:read",),
                                campaigns={CAMPAIGN: "player"})

    def h(self, who="mj", **kw):
        return {"Authorization": f"Bearer {self.token(who, **kw)}"}

    def create_session(self, who="mj", **over):
        body = {"campaign_ref": CAMPAIGN, "universe_ref": "codex:universe/aria", "edition_id": "dnd5e-srd-5.2.1", "lang": "fr",
                "character_refs": [f"characters:character/{self.pc}", f"characters:character/{self.pc2}"]}
        body.update(over)
        return self.client.post("/api/v1/sessions", json=body, headers=self.h(who))

    def turn(self, session_id, text="Je tire sur le gobelin", who="mj", pc=None, op=None, mode="ai_gm", extra=None, **over):
        body = {"actor": {"character_ref": f"characters:character/{pc or self.pc}", "name": "Elarion"}, "text": text,
                "mode": mode, "operation_id": op or str(uuid.uuid4())}
        body.update(over)
        return self.client.post(f"/api/v1/sessions/{session_id}/turns", json=body, headers={**self.h(who), **(extra or {})})

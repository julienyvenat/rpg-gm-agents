"""Harnais : joue une partie scriptée de bout en bout (routeur → arbitre → effets → narrateur) sans HTTP ni identité.

Modes : `--fake` (modèle et MCP factices, sans réseau : non-régression) ; sinon vrais MCP (RULES_MCP_URL, …) et vrai
modèle (LLM_PROVIDER, clés). Le script est un JSON :
  {"universe_ref", "edition_id", "lang", "seed", "characters": [{"name": ..., "ref"?}], "turns": [{"actor": 0, "text": "…"}],
   "llm": [... réponses du faux modèle, pour --fake ; absent : fournisseur réactif, qui répond seul ...],
   "summary"?, "memory"?: [{"role", "text"}] (séance déjà commencée : résumé et messages publics de départ)}
"""
from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any, Mapping

from sqlmodel import Session

from rpg_gm_agents.db import GameSession, make_engine
from rpg_gm_agents.errors import ValidationFailed
from rpg_gm_agents.logging_utils import CONTEXT, begin
from rpg_gm_agents.refs import normalize_universe_ref
from rpg_gm_agents.turns import TurnRequest, character_id


async def play_script(script: dict[str, Any], services, character_ids: list[str], names: list[str]) -> list[dict[str, Any]]:
    """Joue `script["turns"]` dans une nouvelle session ; retourne la transcription (événements vus par le MJ)."""
    if not script.get("turns"):
        raise ValidationFailed("The script has no turns")
    try:  # même règle que l'API : forme inter-services stockée, forme courte acceptée et normalisée
        universe_ref = normalize_universe_ref(script.get("universe_ref", "codex:universe/harness"))
    except ValueError as exc:
        raise ValidationFailed(str(exc)) from None
    with Session(services.engine) as s:
        g = GameSession(campaign_ref=script.get("campaign_ref", "campaign/harness"),
                        universe_ref=universe_ref,
                        edition_id=script.get("edition_id", "dnd5e-srd-5.2.1"), owner_sub="user/harness",
                        lang=script.get("lang", "en"),
                        budget_tokens=services.settings.limits.max_tokens_per_session,
                        budget_eur=services.settings.limits.max_eur_per_session, character_ids=character_ids,
                        character_names=dict(zip(character_ids, names)))
        if script.get("seed"):
            g.seed = str(script["seed"])
        s.add(g)
        s.commit()
        sid = g.id
        if script.get("table_session_id"):
            # Partie liée à une table (double en mémoire) : jets de la table, jets cachés du MJ IA.
            from rpg_gm_agents.table_dice import TableLink
            s.add(TableLink(session_id=sid, table_session_id=script["table_session_id"], campaign_ref=g.campaign_ref))
            s.commit()
        if script.get("summary"):
            from rpg_gm_agents.db import MemorySummary
            s.add(MemorySummary(session_id=sid, scope="all", text=script["summary"]))
            s.commit()
    for message in script.get("memory") or []:  # séance déjà commencée (cas du banc tiré d'une correction)
        services.memory.append(sid, message["role"], message["text"], visibility="all")
    transcript: list[dict[str, Any]] = []
    for i, turn in enumerate(script["turns"]):
        if callable(turn.get("before")):
            turn["before"]()  # ex. le joueur lance le jet demandé sur son téléphone (banc)
        actor = character_ids[int(turn.get("actor", 0))]
        req = TurnRequest(session_id=sid, actor_ref=f"characters:character/{actor}", actor_name=names[int(turn.get("actor", 0))],
                          text=turn["text"], lang=script.get("lang", "en"), mode=turn.get("mode", "ai_gm"),
                          operation_id=str(uuid.uuid4()), request_id=str(uuid.uuid4()), trigger=turn.get("trigger", ""),
                          x_card=bool(turn.get("x_card")), range_request_id=turn.get("range_request_id", ""),
                          route_id=turn.get("route_id", ""))
        context = begin(req.request_id)  # un tour joué hors HTTP : une action, son request_id dans journaux et appels
        try:
            events = [{"seq": ev.seq, "event": ev.event, "visibility": ev.visibility, "data": ev.data}
                      async for ev in await services.turns.start(req, "gm")]
            await services.turns.drain()  # le directeur de scène tourne en tâche de fond : on l'attend avant le tour suivant
        finally:
            CONTEXT.reset(context)
        transcript.append({"turn": i + 1, "text": turn["text"], "events": events})
    return transcript


def render(transcript: list[dict[str, Any]]) -> str:
    lines = []
    for t in transcript:
        lines.append(f"== Tour {t['turn']} : {t['text']}")
        for e in t["events"]:
            d = e["data"]
            if e["event"] == "narration":
                lines.append(f"  MJ : {d['text']}")
            elif e["event"] == "roll":
                lines.append(f"  dé  {d['expression']} ({d['reason']}) = {d['total']}")
            elif e["event"] == "rule.cited":
                lines.append(f"  règle {d['ref']}")
            elif e["event"] in ("effect.applied", "effect.rejected", "effect.proposed", "resolution.refused", "error"):
                lines.append(f"  {e['event']} {json.dumps(d, ensure_ascii=False)}")
    return "\n".join(lines)


def run_fake(script: dict[str, Any], env: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    """Partie entièrement en mémoire : faux modèle (script["llm"]) + faux rules/characters.

    Comme le service (`Settings.from_env`), refuse le fournisseur factice si GM_AGENTS_ENV=production
    (`fake_in_production`) et valide GM_AGENTS_ENV ; `env` : défaut os.environ.
    """
    from rpg_gm_agents.config import Limits, Settings
    import os
    e = os.environ if env is None else env
    Settings.from_env({"LLM_PROVIDER": "fake", "GM_AGENTS_ENV": e.get("GM_AGENTS_ENV", "dev")})
    from rpg_gm_agents.llm.client import LLMClient
    from rpg_gm_agents.mcp_clients.tokens import StaticTokenProvider
    from rpg_gm_agents.services import build_services
    from rpg_gm_agents.testing.world import World

    world = World()
    chars = script.get("characters") or [{"name": "Elarion"}]
    ids = [world.characters.add_pc(name=c["name"], hp=c.get("hp", 20), ac=c.get("ac", 15)) for c in chars]
    settings = Settings(provider="fake", limits=Limits(max_tokens_per_turn=100_000, max_tokens_per_session=1_000_000,
                                                      max_eur_per_turn=1.0, max_eur_per_session=10.0))
    svc = build_services(settings=settings, llm=LLMClient(_fake_provider(script, ids), settings),
                         backends={"rules": world.rules, "characters": world.chars, "codex": world.codex, "media": world.media},
                         tokens=StaticTokenProvider({a: "T" for a in ("rpg-rules", "rpg-characters", "rpg-codex", "rpg-media")}),
                         engine=make_engine("sqlite://"), enable_planned=False)
    return asyncio.run(play_script(script, svc, ids, [c["name"] for c in chars]))


def _fake_provider(script: dict[str, Any], ids: list[str]):
    """Script `llm` présent : FakeProvider qui le rejoue ; absent : fournisseur réactif (jouer sans rien scripter)."""
    from rpg_gm_agents.llm.fake import FakeProvider
    from rpg_gm_agents.llm.reactive import ReactiveFakeProvider

    if "llm" not in script:
        return ReactiveFakeProvider()
    return FakeProvider([_resolve(item, ids) for item in script["llm"]])


def _resolve(item: Any, ids: list[str]) -> Any:
    """Remplace `{{pc0}}`, `{{pc1}}`… par l'UUID réel du PJ dans les réponses scriptées (un élément calculé reste tel quel)."""
    if callable(item):
        return item
    text = json.dumps(item)
    for i, cid in enumerate(ids):
        text = text.replace("{{pc%d}}" % i, cid)
    return json.loads(text)


def real_services(script: dict[str, Any], env: Mapping[str, str] | None = None):
    """Services branchés sur les vrais MCP (`*_MCP_URL`, hub) ; retourne (services, ids des PJ, noms).

    Le modèle est celui de `LLM_PROVIDER` ; avec `fake`, il rejoue `script["llm"]`, ou répond seul (réactif) si la clé est
    absente (le monde, lui, reste réel).
    `characters[i].ref` (characters:character/<uuid>) doit exister chez characters.
    """
    from rpg_gm_agents.config import Settings
    from rpg_gm_agents.llm.client import LLMClient
    from rpg_gm_agents.services import build_services

    refs = [c.get("ref", "") for c in script.get("characters", [])]
    ids = [character_id(r) for r in refs]
    if not ids or any(i is None for i in ids):
        raise ValidationFailed("Real mode needs characters[].ref = characters:character/<uuid>")
    settings = Settings.from_env(env)
    llm = None
    if settings.provider == "fake":
        llm = LLMClient(_fake_provider(script, ids), settings)
    names = [c.get("name", "Character") for c in script["characters"]]
    return build_services(env=env, settings=settings, llm=llm), ids, names


def run_real(script: dict[str, Any], env: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    """Partie contre les vrais MCP (voir `real_services`) ; `env` : variables d'environnement (défaut : os.environ)."""
    svc, ids, names = real_services(script, env)
    return asyncio.run(play_script(script, svc, ids, names))

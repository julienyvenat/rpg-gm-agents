"""Démarrage d'un combat sur la table par le MOTEUR, jamais par un joueur ni directement par un LLM.

rpg-table expose le MCP `start_combat(session_id, operation_id, expected_version, token_ids)` (scope `table:write`, MJ courant :
l'identité de service du MJ IA). Il tire lui-même les initiatives (dés autoritaires, reçus journalisés) depuis les fiches/stat
blocks réels : gm-agents ne fournit que la liste de jetons déjà posés sur la carte. Le modèle (arbitre) ne fait que DÉCLARER
`starts_combat` + des noms de PNJ ; le code relit l'état de la table, résout les noms vers de vrais jetons et appelle la table.
Voir docs/table-combat.md pour le contrat, les garde-fous et ce qui manque côté table.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from uuid import NAMESPACE_URL, uuid5

from rpg_gm_agents.errors import Conflict, GMError, UpstreamUnavailable, ValidationFailed
from rpg_gm_agents.logging_utils import log_event
from rpg_gm_agents.table_dice import TableDice

MAX_COMBATANTS = 200  # borne de la table (token_ids max_length)
MAX_NPC_NAMES = 12
TOKEN_ID = re.compile(r"token/[0-9a-f-]{36}\Z")
SAFE_CODE = re.compile(r"[a-z0-9_.:-]{1,64}\Z")


def norm(name: str) -> str:
    return " ".join(str(name).casefold().split())


def display_name(value, lang='en') -> str:
    if isinstance(value, dict):
        value = value.get(lang) or value.get('en') or value.get('fr')
    return value[:200] if isinstance(value, str) else ''


@dataclass
class CombatPlan:
    token_ids: list[str]
    npc_names: list[str]  # noms résolus (jetons PNJ publics)
    unresolved: list[str]
    error: str | None = None  # code : pourquoi aucun combat ne peut démarrer


def plan(snapshot: dict, actor_id: str, pc_ids: frozenset[str] | set[str], wanted: list[str], lang: str = 'en') -> CombatPlan:
    """Choisit les jetons du combat à partir de l'état RÉEL de la table (jamais d'un identifiant donné par le modèle) :
    les PJ de la session qui ont un jeton, plus les jetons PNJ/monstre PUBLICS dont le nom a été déclaré."""
    if snapshot.get("combat"):
        return CombatPlan([], [], [], "combat_in_progress")
    tokens = [t for t in snapshot.get("tokens", []) if isinstance(t, dict) and TOKEN_ID.fullmatch(str(t.get("id", "")))]
    pc_refs = {f"characters:character/{i}" for i in pc_ids}
    pcs = [t for t in tokens if t.get("source_ref") in pc_refs]
    if f"characters:character/{actor_id}" not in {t["source_ref"] for t in pcs}:
        return CombatPlan([], [], [], "actor_token_missing")  # le PJ qui agit n'a pas de jeton : rien à engager
    by_name: dict[str, list[dict]] = {}
    for t in tokens:
        if str(t.get("source_ref", "")).startswith("codex:") and t.get("visibility") == "public":
            value = t.get('name', '')
            aliases = [display_name(value, lang)]
            if isinstance(value, dict):
                aliases += [display_name(value, code) for code in ('en','fr')]
            for alias in dict.fromkeys(aliases):
                if alias:
                    by_name.setdefault(norm(alias), []).append(t)
    chosen, names, unresolved = [], [], []
    for raw in dict.fromkeys(norm(w) for w in wanted[:MAX_NPC_NAMES] if isinstance(w, str) and w.strip()):
        found = by_name.get(raw)
        if not found:
            unresolved.append(raw[:60])
            continue
        chosen.extend(found)  # plusieurs jetons de même nom (ex. « gobelin ») : tous engagés
        names.append(display_name(found[0].get('name'), lang))
    if not chosen:
        return CombatPlan([], [], unresolved, "no_npc_token")  # aucun adversaire posé sur la carte (la table ne sait pas en créer ici)
    order = {t["id"]: i for i, t in enumerate(tokens)}
    ids = sorted({t["id"] for t in (*pcs, *chosen)}, key=order.__getitem__)[:MAX_COMBATANTS]
    return CombatPlan(ids, names, unresolved)


def scene_facts(snapshot: dict | None, lang: str = 'en', vision: dict | None = None) -> str:
    """Bounded public facts for the arbiter/narrator; malformed snapshots provide no facts. On a map with walls
    (`vision`, MV-29), a creature no character sees clearly is counted, never named; if the vision of a map with walls
    cannot be read, no creature is named."""
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get('tokens'), list):
        return ""
    hidden = unperceived(vision)
    table = snapshot.get('vision') if isinstance(snapshot.get('vision'), dict) else {}
    walled = bool(table.get('walls')) or table.get('status') == 'failed'  # computation failed at the table: walls
    if walled and not (isinstance(vision, dict) and vision.get('walls') is True):  # vision unreadable: fail closed
        hidden = {t.get('id') for t in snapshot['tokens'] if isinstance(t, dict)}
    unclear = sum(1 for t in snapshot['tokens'] if isinstance(t, dict) and t.get('id') in hidden
                  and str(t.get("source_ref", "")).startswith("codex:") and t.get("visibility") == "public")
    if hidden:
        snapshot = {**snapshot, 'tokens': [t | {'visibility': 'gm'} if isinstance(t, dict) and t.get('id') in hidden else t
                                           for t in snapshot['tokens']]}
    combat = snapshot.get("combat")
    if combat is not None:
        if (not isinstance(combat, dict) or type(combat.get('round')) is not int or combat['round'] < 1):
            return ""
        return " ".join(filter(None, [f"Table: a combat is IN PROGRESS (round {combat.get('round')}): never declare starts_combat.",
                                      condition_facts(snapshot, lang)]))
    npcs = sorted({display_name(t.get("name"), lang)[:60] for t in snapshot.get("tokens", []) if isinstance(t, dict)
                   and str(t.get("source_ref", "")).startswith("codex:") and t.get("visibility") == "public"})[:30]
    shapes = f" {unclear} creature(s) no character sees clearly are on the map (never name them)." if unclear else ""
    if not npcs and not unclear:
        facts = "Table: no combat in progress and no NPC/monster token on the map: never declare starts_combat."
    elif not npcs:
        facts = "Table: no combat in progress." + shapes
    else:
        facts = "Table: no combat in progress. NPC/monster tokens on the map: " + "; ".join(npcs) + "." + shapes
    return " ".join(filter(None, [facts, condition_facts(snapshot, lang)]))


def condition_facts(snapshot: dict, lang: str = 'en') -> str:
    """Conditions on the tokens (CDC États, ET-15) for the narrator, who speaks to the players: those on public tokens
    that are not hidden, and the durations of an hour or more that ran out, which the AI GM must decide on. A secret one
    (hidden condition or GM-only token) is only counted, never named: the AI GM reads it with list_due_conditions."""
    shown, due, secret_due = [], [], 0
    for token in snapshot.get("tokens", []):
        if not isinstance(token, dict) or not isinstance(token.get("rules"), dict):
            continue
        rules, name = token["rules"], display_name(token.get("name"), lang)[:60]
        ident = token.get("id") if isinstance(token.get("id"), str) and TOKEN_ID.fullmatch(token["id"]) else None
        meta = rules.get("condition_meta") if isinstance(rules.get("condition_meta"), dict) else {}
        for condition in rules.get("conditions") or []:
            if not isinstance(condition, dict) or not isinstance(condition.get("id"), str) or condition.get("parent"):
                continue
            key = condition.get("instance") or f"{condition['id']}#{condition.get('source') or ''}"
            info = meta.get(key) if isinstance(meta.get(key), dict) else {}
            secret = info.get("visibility") == "hidden" or token.get("visibility") != "public"
            if info.get("due") is not None:
                if secret or ident is None or len(key) > 400:
                    secret_due += 1
                else:
                    due.append(f"{condition['id'][:80]} on {name} (token_id {ident}, instance {key})")
            elif not secret:
                shown.append(f"{name}: {condition['id'][:80]}")
    parts = []
    if shown:
        parts.append("Conditions on public tokens (players see them when they see the token): " + "; ".join(shown[:20]) + ".")
    if due:
        parts.append("Durations of an hour or more have run out, the table did not end them: decide for each whether it "
                     "ends (remove_condition) and reflect it in the narration: " + "; ".join(due[:10]) + ".")
    if secret_due:
        parts.append(f"{secret_due} secret duration(s) have run out: read list_due_conditions and decide, without telling the players.")
    return " ".join(parts)


def unperceived(vision: dict | None) -> set:
    """Tokens of the creatures no character sees clearly (out of sight, a silhouette, or seen but not identified)."""
    if not isinstance(vision, dict) or vision.get('walls') is not True or not isinstance(vision.get('creatures'), list):
        return set()
    return {c.get('token_id') for c in vision['creatures'] if isinstance(c, dict)
            and not (c.get('perceived') == 'seen' and c.get('identified', True) is not False)}


def vision_facts(vision: dict | None, lang: str = 'en') -> str:
    """MV-29 (CDC Murs, portes, vision et éclairage): what each character perceives, for the narrator who speaks to
    the players. Bounded; a map without walls or a malformed answer gives nothing (everything visible as before)."""
    if not isinstance(vision, dict) or vision.get('walls') is not True or not isinstance(vision.get('characters'), list):
        return ""
    parts = []
    for character in vision['characters'][:10]:
        if not isinstance(character, dict):
            continue
        creatures = [c for c in character.get('creatures') or [] if isinstance(c, dict)][:20]
        # A creature seen but not identified (CB-DA-4) is, for the players, an unknown shape: never named either.
        clear = [c for c in creatures if c.get('perception') == 'seen' and c.get('identified', True) is not False]
        seen = [display_name(c.get('name'), lang)[:60] for c in clear]
        spotted = len(creatures) - len(clear)
        doors = [str(d.get('door')) for d in character.get('doors') or [] if isinstance(d, dict)][:10]
        text = f"{display_name(character.get('name'), lang)[:60]} (light {str(character.get('light'))[:10]}) sees " + (
            ", ".join(seen) if seen else "no creature")
        if spotted:
            text += f", makes out {spotted} unclear shape(s) (never name them)"
        if doors:
            text += f", knows {len(doors)} door(s) ({', '.join(doors)})"
        parts.append(text)
    # Counted, never named: hidden creatures stay out of the narrator's context (as in scene_facts).
    unseen = sum(1 for c in vision.get('creatures') or [] if isinstance(c, dict) and c.get('perceived') is None)
    facts = "Vision (narrate only what the characters perceive): " + "; ".join(parts) + "." if parts else ""
    if unseen:
        facts += f" {unseen} creature(s) on the map are perceived by no character: never describe them nor what they do."
    return facts.strip()


class TableCombat:
    def __init__(self, table: TableDice):
        self.table = table

    async def vision(self, session_id: str) -> dict | None:
        """Vision par personnage de la table (MV-29) ; None si la partie n'est pas liée ou la table muette."""
        if self.table.linked(session_id) is None:
            return None
        try:
            data = await self.table.party_vision(session_id)
        except Exception:  # noqa: BLE001 - vision illisible (table ancienne, panne) : jamais de blocage du tour
            return None
        return data if isinstance(data, dict) else None

    def linked(self, session_id: str) -> bool:
        return self.table.linked(session_id) is not None

    async def snapshot(self, session_id: str) -> dict | None:
        """État courant de la table (lecture seule, aucun LLM) ; None si la partie n'est pas liée ou la table indisponible."""
        link = self.table.linked(session_id)
        if link is None:
            return None
        try:
            data = await self.table.call("get_table_state", {"session_id": link.table_session_id})
        except GMError:
            return None
        return data if isinstance(data.get("tokens"), list) and type(data.get("version")) is int else None

    async def start(self, *, session_id: str, turn_id: str, actor_id: str, pc_ids: frozenset[str], wanted: list[str],
                    authorize=None, lang: str = 'en') -> dict:
        """Une tentative par tour, idempotente (operation_id déterministe : un rejeu rend le même reçu sans nouveau dé).
        Retourne `{"started": True, ...}` ou `{"started": False, "reason": code, "unresolved": [...]}` ; ne lève pas pour un
        refus de la table (non bloquant pour le tour). Une garde d'autorité qui échoue se propage (tour annulé)."""
        link = self.table.linked(session_id)
        if link is None:
            return {"started": False, "reason": "table_not_linked", "unresolved": []}
        if authorize:
            await authorize()
        snap = await self.snapshot(session_id)
        if snap is None:
            return {"started": False, "reason": "table_state_unavailable", "unresolved": []}
        chosen = plan(snap, actor_id, pc_ids, wanted, lang)
        if chosen.error:
            return {"started": False, "reason": chosen.error, "unresolved": chosen.unresolved}
        op = str(uuid5(NAMESPACE_URL, f"rpg-table:combat.start:{session_id}:{turn_id}"))
        args = {"session_id": link.table_session_id, "operation_id": op, "expected_version": snap["version"],
                "token_ids": chosen.token_ids}
        try:
            data = await self.table.call("start_combat", args, write=True, retry=True)
        except (UpstreamUnavailable, Conflict, ValidationFailed) as e:
            code = e.reason if e.reason and SAFE_CODE.fullmatch(e.reason) else "table_refused"
            log_event("combat.start", ok=False, error_code=code, session_id=session_id, turn_id=turn_id)
            return {"started": False, "reason": code, "unresolved": chosen.unresolved}
        log_event("combat.start", ok=True, session_id=session_id, turn_id=turn_id)
        return {"started": True, "operation_id": op, "combatants": len(chosen.token_ids), "npcs": chosen.npc_names,
                "table_version": data.get("version") if isinstance(data, dict) else None}

"""Arbitre : résout une action mécanique d'un PJ avec les règles réelles (rules MCP), cite ses sources, propose des effets.

Le LLM ne tire aucun dé (outil `roll_dice` local, journalisé, un jet par raison) et ne fixe aucun montant : un effet
de dégâts/soins référence des jets réels, le code calcule le montant. Le LLM ne modifie aucun état : il propose,
le code valide puis applique (effects.py).
"""
from __future__ import annotations

import inspect

import json
import re
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from rpg_gm_agents import rules_system
from rpg_gm_agents.agents.models import (CONDITION_REF, EFFECT_KINDS, MAX_AMOUNT, RULE_REF, ArbiterOutput, Effect,
                                         Event, Resolution)
from rpg_gm_agents.dice import DiceRoller
from rpg_gm_agents.errors import BudgetExceeded, GMError, InvalidModelOutput, ValidationFailed
from rpg_gm_agents.llm.budget import TurnBudget
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.types import Message
from rpg_gm_agents.mcp_clients.backend import ToolResult
from rpg_gm_agents.mcp_clients.registry import ENGINE, CallContext, ToolDef, ToolRegistry, _obj, compact_result

MAX_SHEET_CHARS = 6000
EXCERPT_CHARS = 280
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")

SYSTEM = """Tu es l'ARBITRE d'un jeu de rôle sur table (édition de règles : {edition}). Réponds en {lang}.
Tu résous UNE action mécanique d'un personnage joueur (PJ) avec les règles réelles, jamais de mémoire.
Tu ne résous pas les attaques des monstres/PNJ contre les PJ (hors périmètre) : refuse-les (`refusal`).

PROCÉDURE
1. Lis la fiche (valeurs dérivées, état, conditions). N'invente aucune statistique ni ressource : si une donnée nécessaire manque
   (sort inconnu, plus d'emplacement, cible ambiguë ou absente, objet/munition non confirmé), refuse avec `refusal` et n'émets aucun effet.
2. Lis les règles avec get_entity / get_section (get_character_mechanics au besoin) pour tout ce que tu appliques : arme, sort, état, DD.
   Une simple recherche (search_rules) ne compte pas comme une lecture. Types : arme/armure/équipement = `equipment` (jamais `weapon`),
   sort = `spell`, monstre = `monster`, objet magique = `magic_item`, état = `condition`. Les slugs sont en anglais (longsword).
   Si une lecture échoue (not_found), ce n'est PAS une raison de refuser : relis avec le bon type et le slug anglais, ou passe par
   search_rules puis relis l'id trouvé avec get_entity. Ne refuse qu'après avoir réellement essayé.
3. Tout jet passe par roll_dice, avec une `reason` unique (« attaque », « dégâts épée », « sauvegarde DEX de Gobelin 2 »). Jamais de
   nombre inventé, JAMAIS de relance : un seul jet par raison. Un jet par cible pour une sauvegarde.
4. Attaque et test : dé de test + modificateurs de la fiche contre la cible donnée par le SYSTÈME DE RÈGLES (CA, DD). Modes de
   jet, résultats naturels, critiques et degrés de réussite : UNIQUEMENT ceux du bloc SYSTÈME DE RÈGLES, jamais ceux d'un autre
   jeu. Un mode autre que normal seulement si une règle lue ou un état de la fiche/cible l'impose.
5. Sauvegarde : jet du sauveur contre le DD du lanceur lu sur la fiche ; absent, le DD que fixe une règle lue (jamais une formule
   de mémoire). Réussite : demi-dégâts si la règle le dit (fraction "half", arrondi inférieur, appliqué par le code).
   Si le système a des degrés de réussite, donne `degree` (un des degrés listés) ; `success` suit ce degré.
6. Effets (damage, heal, spend_slot, add_condition), un par cible et par composante de dégâts (un type de dégâts = un effet = ses
   propres jets). damage/heal : donne `roll_ids` (le code additionne les totaux) ; ne donne JAMAIS de montant. Un sort à emplacement
   émet aussi un spend_slot (niveau réel). Pour un PJ : target_kind = "pc" et target = l'UUID du personnage agissant
   (jamais « self » ni son nom). Pour un PNJ/monstre, target_kind = "npc" (non appliqué). Chaque effet cite ses règles
   (rule_refs, lues) ; add_condition : `condition` = id lu (condition/<slug>).
7. Cite UNIQUEMENT des règles réellement lues : rules:<type>/<slug> (entité, ex. rules:equipment/longsword) ou rules:section/<id>
   (section), TOUJOURS avec le préfixe `rules:`.
8. Emplacement de sort : avant tout jet, vérifie `state.spell_slots` de la fiche pour le niveau requis ; à 0 ou absent, refuse tout de suite
   avec `refusal` (aucun jet, aucun effet, pas de recherche de règle inutile).
9. Combat : seulement si l'action ouvre un affrontement (le PJ attaque ou menace un adversaire hostile) ET que « Scene facts » indique
   qu'aucun combat n'est en cours et liste des jetons PNJ/monstre, mets `starts_combat` à true et `combatants` aux noms EXACTS de ces
   jetons qui participent. Sinon false et []. Tu ne tires JAMAIS l'initiative et ne démarres rien toi-même : le code s'en charge.
10. Les résistances, vulnérabilités, PV temporaires, jets de mort, concentration et objets consommés ne sont pas gérés par le service :
   mentionne-les dans `summary` mais n'invente aucun effet pour eux.
11. Jets cachés (partie liée à une table) : quand l'issue doit rester secrète (un PNJ se cache, un piège à repérer, une réaction),
   utilise `hidden_roll` au lieu de roll_dice. La difficulté vient d'une règle lue (l'échelle des difficultés du SYSTÈME DE
   RÈGLES, rules:module/resolution, ou le sort / la créature) : cite-la dans `rule_ref`.
   kind=secret : ton propre jet ; kind=requested : le PJ concerné lance (character_id) ; kind=group : plusieurs PJ, chacun avec
   l'expression de sa fiche. N'écris jamais la difficulté dans `summary` : le narrateur racontera l'issue, en fiction.

EFFICACITÉ (tu as au plus 8 tours d'outils, ensuite le tour échoue)
- Appelle plusieurs outils dans le MÊME tour quand ils sont indépendants (ex. get_entity du sort, get_character_mechanics, roll_dice).
- Commence par get_entity avec le slug ANGLAIS (fireball, cure-wounds, longsword), pas par le nom français ni par une recherche.
- Ne répète JAMAIS un appel identique (même outil, mêmes arguments) : le résultat sera le même. Après deux recherches sans résultat
  utile, refuse (`refusal`) au lieu de boucler.
- Les effets (damage, heal, spend_slot, add_condition) ne sont PAS des outils : ils se déclarent uniquement dans la sortie JSON finale.
- Une section se cite rules:section/<id>, une entité rules:<type>/<slug>, l'échelle des difficultés rules:module/resolution.

Ne décris pas la scène : un narrateur s'en charge. Sois factuel et chiffré dans `summary`."""


def register_dice_tool(registry: ToolRegistry) -> None:
    """Outil local `roll_dice` : le tirage appartient au DiceRoller du contexte de tour."""

    async def handler(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
        if ctx.roller is None:
            raise GMError("No dice roller in this context")
        rules_system.check_mode(await rules_system.load(registry, ctx), args.get("expression"))
        try:
            value = ctx.roller.roll(args["expression"], args.get("reason", ""))
            value = await value if inspect.isawaitable(value) else value
        except ValidationFailed as exc:
            if exc.reason == "duplicate_roll_reason":  # jamais de relance : on rend le jet déjà fait au lieu d'une erreur muette
                prior = next((r for r in ctx.roller.rolls if r.reason == (args.get("reason") or "").strip()[:200]), None)
                if prior is not None:
                    return {"error": {"code": "validation_error", "reason": "duplicate_roll_reason"},
                            "message": "Already rolled for this reason: use this roll_id and total, never re-roll.",
                            "previous_roll": prior.event_data()}
            raise
        return value.event_data()

    registry.register_local(ToolDef(
        "roll_dice", "local", "local:roll",
        "Roll dice. Expression NdM[+K|-K], optionally ' adv' or ' dis' on 1d20 only when the game's rules system has that "
        "mode. `reason` is required and unique per turn (no re-rolls). Returns the total, every die and the natural d20.",
        _obj({"expression": {"type": "string", "maxLength": 20},
              "reason": {"type": "string", "minLength": 1, "maxLength": 200}}, ["expression", "reason"]),
        ("arbiter",)), handler)


# Champs de `data.creation` (fiche characters) utiles à l'arbitre : caractéristiques (les modificateurs ne sont pas dérivés
# par le service), classe/niveau, maîtrises, sorts et équipement. Le reste (choix, provenance, validation) est du bruit.
CREATION_KEYS = ("abilities", "class_ref", "species_ref", "background_ref", "level", "skill_proficiencies", "spells",
                 "equipment", "feats", "tool_proficiencies", "languages", "class_granted_spells", "origin_spells")


DERIVED_NOISE = frozenset({"provenance", "validation"})  # empreintes et drapeaux de validation du service characters


def creation_essentials(data: Any, keys: tuple[str, ...]) -> dict[str, Any] | None:
    creation = data.get("creation") if isinstance(data, dict) else None
    if not isinstance(creation, dict):
        return None
    return {"creation": {k: creation[k] for k in keys if k in creation}}


@dataclass
class ArbiterRequest:
    actor_id: str  # UUID du PJ
    text: str  # action du joueur
    summary: str = ""
    target: str | None = None
    lang: str = "en"
    scene_context: str = ""  # faits de scène tenus par le code (ex. PV restants des PNJ) : le service ne les persiste pas
    action_index: int = 0  # rang de la résolution dans le tour (ids d'effets uniques)


@dataclass
class Consulted:
    """Ce que l'arbitre a réellement LU ce tour (get_entity/get_section) : seules ces références sont citables."""

    refs: dict[str, dict[str, Any]]

    def note(self, ref: str, meta: dict[str, Any], excerpt: str = "") -> None:
        self.refs.setdefault(ref, {**{k: meta[k] for k in ("license", "attribution", "sources") if k in meta},
                                   "excerpt": excerpt})


def _text(value: Any, lang: str) -> str:
    if isinstance(value, dict):
        value = value.get(lang) or value.get("en") or ""
    return value if isinstance(value, str) else ""


def collect_refs(tool: str, args: dict[str, Any], res: ToolResult, consulted: Consulted, lang: str = "en") -> None:
    if not res.ok or not isinstance(res.data.get("data"), dict):
        return
    data = res.data["data"]
    if tool == "get_entity":
        ident = data.get("id")
        if isinstance(ident, str) and "/" in ident:
            consulted.note(f"rules:{ident}", res.data, _text(data.get("text_md") or data.get("name"), lang)[:EXCERPT_CHARS])
    elif tool == "get_section":
        ident = data.get("id") or args.get("section_id")
        if isinstance(ident, str):
            consulted.note(f"rules:section/{ident}", res.data,
                           _text(data.get("text_md") or data.get("body_md") or data.get("title"), lang)[:EXCERPT_CHARS])


class Arbiter:
    def __init__(self, llm: LLMClient, registry: ToolRegistry, *, max_rounds: int = 8):
        self.llm, self.registry, self.max_rounds = llm, registry, max_rounds

    async def resolve(self, req: ArbiterRequest, ctx: CallContext, budget: TurnBudget, roller: DiceRoller
                      ) -> tuple[Resolution, list[Event]]:
        ctx.roller = roller
        sheet = await self.registry.call(ENGINE, "get_character", {"ident": req.actor_id}, ctx)
        prompt = self._user_prompt(req, sheet.data) if sheet.ok else None
        if prompt is None:
            res = Resolution("unknown", False, None, "", refused="insufficient_data")
            return res, self.events(res)
        module = await rules_system.load(self.registry, ctx)
        consulted = Consulted({})
        consulted.note(rules_system.MODULE_REF, rules_system.module_meta(module))

        async def execute(name: str, args: dict[str, Any]) -> str:
            try:
                out = await self.registry.call("arbiter", name, args, ctx)
            except BudgetExceeded:
                raise
            except GMError as e:
                return self.registry.error_for_llm(e)
            collect_refs(name, args, out, consulted, ctx.lang)
            return self.registry.render_for_llm("arbiter", name, out)

        system = SYSTEM.format(edition=ctx.edition_id, lang=req.lang) + "\n\n" + rules_system.brief(module)
        msgs = [Message("system", system), Message("user", prompt)]
        try:
            candidate, msgs = await self.llm.run_tools("arbiter", msgs, self.registry.specs_for("arbiter"), execute, budget,
                                               max_rounds=self.max_rounds, max_tokens=1500)
        except InvalidModelOutput as exc:
            if exc.reason != 'tool_no_progress':
                raise
            if getattr(roller, 'failed', False):
                from rpg_gm_agents.errors import UpstreamUnavailable
                raise UpstreamUnavailable('Authoritative dice unavailable', reason='table_roll_uncertain') from None
            res = Resolution('unknown', False, None, '', refused='tool_arguments_invalid')
            return res, self.events(res)
        if getattr(roller, "failed", False):
            from rpg_gm_agents.errors import UpstreamUnavailable
            raise UpstreamUnavailable("Authoritative dice unavailable", reason="table_roll_uncertain")
        # Some providers already return the final JSON when they stop calling
        # tools. Validate it exactly as the structured path before asking again.
        try:
            out = ArbiterOutput.model_validate_json(candidate.content or "")
        except ValidationError:
            out = await self.llm.structured(
                "arbiter", msgs + [Message("user", "Now output your final resolution as JSON.")], ArbiterOutput, budget,
                max_tokens=1500)
        res = validate(out, roller, consulted, ctx, req.action_index)
        return res, self.events(res)

    @staticmethod
    def _user_prompt(req: ArbiterRequest, sheet: dict[str, Any]) -> str | None:
        """Fiche compacte par sections, jamais tronquée en plein JSON : trop grande pour l'essentiel → refus."""
        derived = sheet.get("derived")
        if isinstance(derived, dict):
            derived = {k: v for k, v in derived.items() if k not in DERIVED_NOISE}
        parts: dict[str, Any] = {"id": sheet.get("id"), "name": sheet.get("name"), "derived": derived, "state": sheet.get("state")}
        base = json.dumps(parts, ensure_ascii=False)
        if len(base) > MAX_SHEET_CHARS:
            return None
        data = json.dumps(sheet.get("data"), ensure_ascii=False)
        if len(base) + len(data) <= MAX_SHEET_CHARS:
            parts["data"] = sheet.get("data")
        else:  # vraie fiche (characters) : `data` embarque choix, journaux et provenance ; on n'en garde que l'utile au jeu
            for keys in (CREATION_KEYS, CREATION_KEYS[:6]):
                essentials = creation_essentials(sheet.get("data"), keys)
                if essentials is not None and len(base) + len(json.dumps(essentials, ensure_ascii=False)) <= MAX_SHEET_CHARS:
                    parts["data"] = essentials
                    break
        scene = f"\nScene facts (kept by the game, authoritative):\n{req.scene_context[:1500]}" if req.scene_context else ""
        return (f"Acting character (UUID {req.actor_id}) sheet:\n{json.dumps(parts, ensure_ascii=False)}{scene}\n\n"
                f"Player action: {req.text}\nClassified as: {req.summary or 'n/a'}; target: {req.target or 'none'}.")

    @staticmethod
    def events(res: Resolution) -> list[Event]:
        evs = [Event("roll", r.event_data()) for r in res.rolls]  # tous les jets du tour, cités ou non
        if res.refused:
            return evs + [Event("resolution.refused", {"code": res.refused})]
        evs += [Event("rule.cited", c) for c in res.citations]
        evs += [Event("effect.proposed", e.proposed_event()) for e in res.effects]
        if res.suspect:
            evs.append(Event("resolution.warning", {"code": "effects_dropped",
                                                    "count": sum(d.startswith("effect:") for d in res.dropped)}, "gm"))
        return evs


def validate(out: ArbiterOutput, roller: DiceRoller, consulted: Consulted, ctx: CallContext, action_index: int = 0
             ) -> Resolution:
    """Le LLM est non fiable : on ne garde que des références lues, des montants issus de jets réels, des effets bien formés."""
    res = Resolution(out.action_type[:60], out.mechanical, out.success, out.summary[:1000])
    res.rolls = list(roller.rolls)  # journal complet : un jet tiré ne disparaît jamais
    if out.refusal:
        res.refused, res.success = "insufficient_data", None
        return res
    real = {r.roll_id: r for r in roller.rolls}
    used = {i for d in out.effects for i in d.roll_ids} | set(out.roll_ids)
    res.dropped += [f"roll:{i}" for i in dict.fromkeys(out.roll_ids) if i not in real]
    res.dropped += [f"roll_uncited:{i}" for i in real if i not in used]
    cited = _valid_refs(out.rule_refs, consulted, res)
    mechanical = out.mechanical or bool(roller.rolls) or bool(out.effects)
    if mechanical and not cited:
        res.refused, res.success = "rule_citation_missing", None
        return res
    res.citations = [{"ref": r, "edition_id": ctx.edition_id, **consulted.refs[r]} for r in cited]
    _degree(out.degree, ctx, res)
    if out.starts_combat:  # simple déclaration : bornée ici, résolue et validée par le moteur contre l'état réel de la table
        res.starts_combat = True
        res.combatants = [" ".join(c.split())[:60] for c in out.combatants[:12] if isinstance(c, str) and c.strip()]
    seen: dict[str, Any] = {"pairs": set(), "kinds": {}, "slots": set()}  # anti-réutilisation d'un même jet
    for i, d in enumerate(out.effects):
        e = _effect(f"a{action_index}.e{i}", d, real, consulted, res, ctx, seen)
        if e:
            res.effects.append(e)
    return res


def _degree(degree: str | None, ctx: CallContext, res: Resolution) -> None:
    """Degré de réussite du module de la partie (SR-3) : un degré absent du module est écarté ; `success` le suit."""
    if not degree:
        return
    degrees = rules_system.degrees(ctx.rules_system)
    if degree not in degrees:
        res.dropped.append(f"degree:{degree[:40]}")
        return
    res.degree = degree
    if "success" in degrees:
        res.success = degrees.index(degree) >= degrees.index("success")


def norm_ref(ref: str) -> str:
    """Un modèle oublie parfois le préfixe (`equipment/longsword`) : forme canonique avant contrôle. La référence doit de toute
    façon avoir été réellement lue ce tour (`consulted`) : la normalisation ne rend rien citable qui ne l'était pas."""
    return "rules:" + ref if isinstance(ref, str) and re.fullmatch(r"[a-z0-9]+(?:[_-][a-z0-9]+)*/[a-z0-9/_-]+", ref) else ref


def _valid_refs(refs: list[str], consulted: Consulted, res: Resolution) -> list[str]:
    out = []
    for r in dict.fromkeys(norm_ref(x) for x in refs):
        if RULE_REF.fullmatch(r) and r in consulted.refs:
            out.append(r)
        else:
            res.dropped.append(f"ref:{r[:80]}")
    return out


def _effect(eid: str, d, real: dict[str, Any], consulted: Consulted, res: Resolution, ctx: CallContext,
            seen: dict[str, Any]) -> Effect | None:
    def drop(why: str) -> None:
        res.dropped.append(f"effect:{eid}:{why}")

    refs = [r for r in dict.fromkeys(norm_ref(x) for x in d.rule_refs) if RULE_REF.fullmatch(r) and r in consulted.refs]
    if not refs or d.kind not in EFFECT_KINDS:
        drop("no_rule")
        return None
    params: dict[str, Any] = {}
    roll_ids: list[str] = []
    if d.kind in ("damage", "heal"):
        roll_ids = list(dict.fromkeys(d.roll_ids))
        if not roll_ids or any(i not in real for i in roll_ids):
            drop("no_real_roll")  # un montant sans jet réel n'existe pas
            return None
        # un jet d'attaque/sauvegarde (d20) n'est pas un jet de dégâts ; un jet ne sert qu'à un seul type d'effet ;
        # le même jet peut frapper plusieurs cibles (zone) mais pas deux fois la même cible
        if any(real[i].natural is not None for i in roll_ids) or any(
                seen["kinds"].setdefault(i, d.kind) != d.kind for i in roll_ids) or any(
                (i, d.target) in seen["pairs"] for i in roll_ids):
            drop("roll_reused")
            return None
        total = sum(real[i].total for i in roll_ids)
        amount = total // 2 if d.fraction == "half" else total
        if not 1 <= amount <= MAX_AMOUNT:
            drop("bad_amount")
            return None
        params = {"amount": amount}
        seen["pairs"].update((i, d.target) for i in roll_ids)
    elif d.kind == "spend_slot":
        if d.pool not in ("spellcasting", "pact") or not isinstance(d.level, int) or not 1 <= d.level <= 9:
            drop("bad_slot")
            return None
        if d.target in seen["slots"]:
            drop("duplicate_slot")  # une résolution = au plus un emplacement par lanceur
            return None
        seen["slots"].add(d.target)
        params = {"pool": d.pool, "level": d.level}
    else:
        m = CONDITION_REF.fullmatch(d.condition or "")
        if not m or f"rules:{m.group(1)}" not in consulted.refs:
            drop("condition_not_read")  # on n'inflige qu'un état réellement lu
            return None
        params = {"ref": m.group(1)}  # clé du catalogue characters : condition/<slug>, sans préfixe rules:
    kw = dict(roll_ids=roll_ids, fraction=d.fraction, damage_type=(d.damage_type or "")[:30] or None)
    if d.target_kind == "pc":
        if d.target not in (ctx.character_ids or ()) or not UUID_RE.fullmatch(d.target):
            drop("target_not_in_session")
            return None
        return Effect(eid, d.kind, "pc", d.target, params, refs, True, d.note[:300], **kw)
    return Effect(eid, d.kind, "npc", d.target[:100], params, refs, False, d.note[:300], **kw)

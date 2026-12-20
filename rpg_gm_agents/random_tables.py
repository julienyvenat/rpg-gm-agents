"""Tables aléatoires, lot 2 (CDC « Tables aléatoires » v1.0 : TA-6, TA-7, TA-8) : le MJ IA et la préparation tirent.

- Hors scénario, le MJ IA tire seul dans une table de l'univers (codex, vue MJ) ou de base (rpg-rules) : nom d'un PNJ
  improvisé, rencontre en route. rpg-rules tire (action `roll_table`) ; chaque dé demandé est lancé **par la table**,
  visibilité MJ : il est au journal de la partie et les joueurs n'en voient que « le MJ lance un dé ». Le résultat ne
  revient qu'au modèle et au journal MJ du MJ IA (mémoire `gm`), jamais aux joueurs (TA-11).
- Un tirage n'écrit rien dans l'univers : ce que le MJ IA en garde, il l'enregistre comme toute improvisation
  (`improvise_element`, `improvise_loot` : PS-13). Un tirage non utilisé n'est donc jamais réintégré.
- Table vide ou entièrement écartée par le niveau du groupe : rpg-rules le dit (`table_empty`, `table_filtered`), rien
  n'est tiré et le modèle est prévenu.
- Lot 4 (TA-9) : les thèmes sur la ligne d'un joueur ou retirés du scénario partent à rpg-rules dans `lines`, qui écarte
  avant le tirage les lignes marquées de l'un d'eux (renvois compris). Limites illisibles : rien n'est tiré.
- Avant la partie, la préparation tire un objet du butin de chaque rencontre (et du lieu) dans la table de base « trésor
  selon le niveau », au niveau conseillé par les créatures de la scène, avec une graine prise dans l'empreinte du butin :
  même rencontre, même tirage. Le créateur corrige ensuite le butin dans le Studio (TA-7) ; un butin corrigé n'est jamais
  retiré.
"""
from __future__ import annotations

import dataclasses
import hashlib
import inspect
import json
import math
import re

from rpg_gm_agents.errors import GMError, UpstreamUnavailable, ValidationFailed
from rpg_gm_agents.logging_utils import log_event
from rpg_gm_agents.mcp_clients.registry import ENGINE
from rpg_gm_agents.safety import line_themes, scenario_themes
from rpg_gm_agents.table_dice import travel_summary

SLUG = r'[a-z0-9]+(?:-[a-z0-9]+)*'
UNIVERSE_TABLE = re.compile(rf'^random-table/{SLUG}$')
BASE_TABLE = re.compile(rf'^(?:rules:)?(random_table/{SLUG})$')
MAX_STEPS = 6  # une table et 5 renvois au plus (rpg-rules refuse au-delà)
MAX_LISTED = 50
TREASURE = 'random_table/treasure'
# rpg-rules exige une créature dans tout contexte ; un tirage de table n'en lit aucune.
CONTEXT = {'phase': 'out_of_combat', 'creatures': [{'id': 'gm'}]}
MAGIC_ITEM = re.compile(rf'^magic_item/{SLUG}$')
UNKNOWN = {'fr': 'Objet magique inconnu', 'en': 'Unknown magic item'}


def gm(ctx):
    """Les tables se lisent en vue MJ (jeton de service du MJ IA), même pendant la narration destinée aux joueurs."""
    return dataclasses.replace(ctx, view='gm')


def body(res):
    """Réponse d'un outil de rpg-rules : son enveloppe `data`."""
    data = res.data if isinstance(res.data, dict) else {}
    return data.get('data') if isinstance(data.get('data'), dict) else data


async def _call(registry, name, args, ctx):
    res = await registry.call(ENGINE, name, args, ctx)
    if not res.ok:
        if res.error_code in ('upstream_unavailable', 'upstream_not_configured', 'service_unavailable', 'timeout'):
            raise UpstreamUnavailable(reason=res.error_code)
        raise GMError('Random table refused', reason=res.error_code or 'upstream_error')
    return res


async def action_for(registry, ctx, table):
    """Action `roll_table` : une table de base par son id ; une table de l'univers et ses renvois, lus au codex."""
    base = BASE_TABLE.match(table) if isinstance(table, str) else None
    if base:
        return {'kind': 'roll_table', 'table': base.group(1)}
    if not isinstance(table, str) or not UNIVERSE_TABLE.match(table):
        raise ValidationFailed('Unknown random table', reason='invalid_random_table')
    data = (await _call(registry, 'get_random_table_rules_context', {'table_id': table}, gm(ctx))).data or {}
    if not isinstance(data.get('table'), dict):
        raise GMError('Random table refused', reason='invalid_random_table')
    return {'kind': 'roll_table', 'table': data['table'], 'tables': data.get('tables') or []}


async def party(registry, ctx):
    """Niveau (moyenne arrondie au plus proche) et taille du groupe, lus sur les fiches des PJ de la session ; None sans fiche lisible."""
    levels = []
    for ident in sorted(ctx.character_ids or ()):
        res = await registry.call(ENGINE, 'get_character', {'ident': ident}, ctx)
        level = ((res.data or {}).get('derived') or {}).get('total_level') if res.ok and isinstance(res.data, dict) else None
        if type(level) is int and 1 <= level <= 20:
            levels.append(level)
    if not levels:
        return None
    return {'level': max(1, min(20, int(sum(levels) / len(levels) + 0.5))), 'size': len(levels)}  # moyenne, demi au-dessus


async def resolve(registry, ctx, action, die):
    """Tire avec rpg-rules : `die(roll)` rend la face de chaque dé demandé (`table_roll:<n>`). Rend l'effet
    `outcome.table_roll`, ou le renvoi au MJ de rpg-rules (table vide, filtrée, contexte insuffisant)."""
    rolls = []
    for _ in range(MAX_STEPS + 1):
        request = {'contract_version': '1', 'context': CONTEXT, 'action': action, 'rolls': rolls}
        data = body(await _call(registry, 'resolve_action', {'request': request}, ctx))
        if data.get('outcome') == 'roll_required':
            for roll in data.get('rolls') or []:
                faces = (roll.get('dice') or {}).get('faces') if isinstance(roll, dict) else None
                if type(faces) is not int or not 1 <= faces <= 1000 or not str(roll.get('id', '')).startswith('table_roll:'):
                    raise GMError('Unexpected roll for a random table', reason='invalid_table_roll')
                # Une seule ligne possible (« d1 ») : rien à tirer au hasard, aucun dé n'est lancé.
                rolls.append({'id': roll['id'], 'dice': [1 if faces == 1 else await die(roll, faces)]})
            continue
        if data.get('outcome') == 'effects':
            effect = next((e for e in data.get('effects') or [] if isinstance(e, dict)
                           and e.get('brick') == 'outcome.table_roll'), None)
            if effect is None:
                raise GMError('No table roll in the answer', reason='invalid_table_roll')
            return effect, None
        referral = data.get('referral') if isinstance(data.get('referral'), dict) else {}
        return None, {k: referral[k] for k in ('reason', 'table', 'missing') if k in referral} or {'reason': 'gm_referral'}
    raise GMError('Too many table rolls', reason='invalid_table_roll')


def drawn(effect):
    """Ce que voit le modèle d'un tirage : la ligne finale et le chemin des renvois (sans dé ni poids)."""
    result = effect.get('result') or {}
    out = {'drawn': True, 'table': effect.get('table'), 'name': effect.get('name'), 'category': effect.get('category'),
           'result': {k: result[k] for k in ('label', 'ref', 'count') if result.get(k) is not None},
           'steps': [{'table': s.get('name'), 'row': (s.get('row') or {}).get('label')} for s in effect.get('steps') or []]}
    if (effect.get('context') or {}).get('party'):
        out['party'] = effect['context']['party']
    return out


def register_random_table_tools(registry, table, memory, safety):
    """Outils locaux du narrateur du MJ IA, pendant la partie seulement : une consultation du MJ humain ne tire rien
    (il a son propre bouton à la table, lot 3)."""
    from rpg_gm_agents.mcp_clients.registry import ToolDef, _obj

    def live(ctx):
        if ctx.view != 'player':
            raise GMError('Random tables are rolled during the live narration', reason='random_table_not_allowed')

    async def listing(args, ctx):
        live(ctx)
        wanted = {'category': args['category']} if args.get('category') else {}
        try:
            universe = (await _call(registry, 'list_universe_random_tables', {**wanted, 'limit': MAX_LISTED}, gm(ctx))).data or {}
        except GMError:  # codex muet ou sans univers : les tables de base restent tirables
            universe = {}
        base = body(await _call(registry, 'list_base_random_tables', wanted, ctx))
        lang = ctx.lang
        return {'universe': [{'id': t.get('id'), 'name': (t.get('name') or {}).get(lang) or next(iter((t.get('name') or {}).values()), ''),
                              'category': t.get('category'), 'rows': len(t.get('rows') or [])}
                             for t in (universe.get('items') or [])[:MAX_LISTED] if isinstance(t, dict)],
                'base': [{'id': 'rules:' + str(t.get('id')), 'name': t.get('name'), 'category': t.get('category'),
                          'rows': t.get('rows')} for t in (base.get('tables') or [])[:MAX_LISTED] if isinstance(t, dict)]}

    async def roll(args, ctx):
        live(ctx)
        # Lues par le tour avec le scénario ; sinon, celles des joueurs seules.
        lines = ctx.table_lines if ctx.table_lines is not None else await safety.lines(ctx, None)
        if lines is None:
            log_event('random_table.refused', reason='limits_unavailable', session_id=ctx.session_id, turn_id=ctx.turn_id)
            return {'drawn': False, 'reason': 'limits_unavailable',
                    'note': "Nothing was drawn: the table limits cannot be read. Improvise without it."}
        action = await action_for(registry, ctx, args['table'])
        group = await party(registry, ctx)
        if group:
            action['party'] = group
        if lines:
            action['lines'] = lines
        digest = hashlib.sha256(json.dumps(args, sort_keys=True).encode()).hexdigest()[:16]
        count = ctx.random_table_rolls.count(digest)
        ctx.random_table_rolls.append(digest)
        # Dés de la table, visibilité MJ ; l'opération vient du tour et de la demande : un tour relancé relit le même dé.
        roller = table.roller(ctx.session_id, digest, count, f'{ctx.turn_id}:random-table:{digest}:{count}', 'gm', ctx.lang)
        if getattr(ctx, 'authorize', None):
            roller.authorize = ctx.authorize  # un tour qui a perdu la main ne lance plus de dé
        label = str(args['table'])[:120]

        async def die(spec, faces):
            value = roller.roll(f'1d{faces}', f'{label} · {spec["id"]}')
            value = await value if inspect.isawaitable(value) else value  # lanceur synchrone hors ligne (dev)
            return value.total

        effect, referral = await resolve(registry, gm(ctx), action, die)
        if effect is None:
            log_event('random_table.refused', reason=referral.get('reason'), session_id=ctx.session_id, turn_id=ctx.turn_id)
            return {'drawn': False, **referral,
                    'note': "Nothing was drawn (empty table, or no row fits the party or the players' limits). "
                            'Improvise without it.'}
        out = drawn(effect)
        # Journal MJ du MJ IA : jamais relu par une narration destinée aux joueurs.
        memory.append(ctx.session_id, 'system', f"[random table, GM only] {out['name']}: {out['result'].get('label', '')}",
                      visibility='gm', turn_id=ctx.turn_id)
        log_event('random_table.rolled', session_id=ctx.session_id, turn_id=ctx.turn_id)
        return out | {'note': 'GM only. Use it or not; what you keep (an NPC name, a place) is recorded with '
                              'improvise_element, loot with improvise_loot.'}

    async def encounter(args, ctx):
        """Carte du monde, lot 3 (MO-10) : tirage d'une table de rencontres pour une étape du voyage ; une rencontre tirée
        arrête le voyage sur la carte à son moment de la journée. Le résultat reste au MJ IA."""
        live(ctx)
        journey = await table.travel(ctx.session_id) or {}
        status = (journey.get('route') or {}).get('status')
        if status == 'halted':  # une rencontre est en cours (tour relancé compris) : la jouer, puis resume_travel
            return {'drawn': False, 'reason': 'journey_halted', 'journey': travel_summary(journey),
                    'note': 'The journey is already stopped on an encounter: play it, then resume_travel.'}
        if status != 'validated':
            return {'drawn': False, 'reason': 'no_journey', 'note': 'No journey under way: nothing was drawn.'}
        out = await roll({'table': args['table']}, ctx)
        if not out.get('drawn'):
            return out | {'note': 'No encounter this stage: call advance_travel.'}
        label = str(out['result'].get('label') or out.get('name') or '')[:300]
        halted = await table.halt_travel(ctx.session_id, args.get('at', 0.5), label=label or None,
                                         ref=out['result'].get('ref'), lang=ctx.lang)
        return out | {'journey': halted, 'note': 'GM only. The journey stopped on the map at the encounter: play the scene '
                                                 'now, then resume_travel and advance_travel.'}

    tools = (
        ('list_random_tables', 'local:random_tables_list',
         "List the random tables you may roll (GM only): the universe's own tables (names, rumors, encounters, loot...) "
         "and the base tables of the rules (encounters by environment, treasure by party level, trinkets, magic items).",
         _obj({'category': {'type': 'string', 'enum': ['encounter', 'loot', 'name', 'rumor', 'event', 'other']}}, []),
         listing),
        ('roll_random_table', 'local:random_table_roll',
         "Off the scenario, roll on a random table instead of inventing: the name of an improvised NPC, an encounter on "
         "the road, a rumor. The rules engine draws, the table rolls the die for the GM only, the party level is applied. "
         "The result is for you only: use it or not.",
         _obj({'table': {'type': 'string', 'maxLength': 200,
                         'description': 'random-table/<slug> (universe) or rules:random_table/<slug> (base), from list_random_tables'}},
              ['table']), roll),
        ('roll_travel_encounter', 'local:random_table_travel',
         "During a validated journey, before a day of travel, roll an encounter table for that stage (e.g. the universe's "
         "road encounters, from list_random_tables). A row drawn stops the journey on the map at time `at` of the day "
         "(default midday): the clock stops at the encounter time and the scene begins. The result is for you only.",
         _obj({'table': {'type': 'string', 'maxLength': 200,
                         'description': 'random-table/<slug> (universe) or rules:random_table/<slug> (base)'},
               'at': {'type': 'number', 'exclusiveMinimum': 0, 'exclusiveMaximum': 1}}, ['table']), encounter),
    )
    for name, scope, description, parameters, handler in tools:
        registry.register_local(ToolDef(name, 'local', scope, description, parameters, ('narrator',)), handler)


# ---------- Préparation du scénario (TA-7) ----------

async def challenge(registry, ctx, ref):
    """Facteur de puissance d'un monstre de rpg-rules (`cr_value`), None s'il n'est pas lisible."""
    match = re.fullmatch(rf'(?:rules:)?monster/({SLUG})', ref or '')
    if match is None:
        return None
    res = await registry.call(ENGINE, 'get_entity', {'type': 'monster', 'slug_or_name': match.group(1)}, ctx)
    value = ((body(res).get('data') or {}).get('cr_value')) if res.ok else None
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0 else None


async def encounter_level(registry, ctx, encounters):
    """Niveau conseillé, comme le tableau de bord du codex : le plus grand facteur de puissance des créatures, arrondi
    au supérieur (1 à 20). None si aucune créature n'est lisible."""
    values = []
    for encounter in encounters:
        for creature in ((encounter or {}).get('data') or {}).get('creatures') or []:
            ref = ((creature or {}).get('rules_ref') or {}).get('ref') if isinstance(creature, dict) else None
            value = await challenge(registry, ctx, ref)
            if value is not None:
                values.append(value)
    return max(1, min(20, math.ceil(max(values)))) if values else None


def treasure_item(result, lang):
    """Ligne tirée → objet du butin du codex : un objet magique du SRD, inconnu des joueurs (nom générique, vrai nom dans
    `properties`, côté serveur), ou une babiole nommée."""
    label = str(result.get('label') or '').strip()[:200]
    ref = result.get('ref')
    if isinstance(ref, str) and MAGIC_ITEM.match(ref.removeprefix('rules:')):
        return {'ref': 'rules:' + ref.removeprefix('rules:'), 'name': {lang: UNKNOWN.get(lang, UNKNOWN['en'])}, 'quantity': 1,
                'identified': False, 'properties': {'true_name': label or ref}}
    return {'name': {lang: label}, 'quantity': 1} if label else None


async def draw_treasure(registry, ctx, material, elements, lang):
    """Ajoute à chaque butin préparé (prêt, ni corrigé ni improvisé) un objet tiré dans la table de base « trésor selon
    le niveau ». Sans niveau lisible ou sans rpg-rules, le butin reste celui du modèle : la préparation n'échoue jamais
    pour un tirage. Avant toute table, pas de ligne de joueur : seuls les thèmes retirés du scénario sont écartés
    (lot 4). Rend les tirages faits (pour le compte rendu)."""
    loot = [e for e in elements if e.get('kind') == 'loot' and e.get('status') == 'ready' and isinstance(e.get('data'), dict)]
    edition = (material.get('universe') or {}).get('edition_id')
    if not loot or not edition:
        return []
    ctx = dataclasses.replace(ctx, edition_id=edition, lang=lang)
    lines = line_themes(None, scenario_themes(material.get('scenario')))
    encounters = {e.get('id'): e for e in material.get('encounters') or [] if isinstance(e, dict)}
    rolls = []
    for element in loot:
        try:
            source = [encounters[element['key']]] if element['key'] in encounters else list(encounters.values())
            level = await encounter_level(registry, ctx, source)
            if level is None:
                continue
            # Graine prise dans la clé et l'empreinte du butin : mêmes entrées, même tirage (repréparer ne retire rien de neuf).
            seed = int(hashlib.sha256(f"treasure:{element['key']}:{element.get('source_hash')}".encode()).hexdigest()[:12], 16)
            action = {'kind': 'roll_table', 'table': TREASURE, 'party': {'level': level}, 'seed': seed,
                      **({'lines': lines} if lines else {})}

            async def no_die(spec, faces):
                raise GMError('A seeded roll needs no die', reason='invalid_table_roll')
            effect, referral = await resolve(registry, ctx, action, no_die)
        except GMError as error:
            log_event('preparer.treasure', reason=error.reason or error.code, session_id=ctx.session_id)
            continue
        except Exception:  # réponse inattendue : la préparation n'échoue jamais pour un tirage
            log_event('preparer.treasure', reason='invalid_table_roll', session_id=ctx.session_id)
            continue
        item = treasure_item((effect or {}).get('result') or {}, lang) if effect else None
        if item is None:
            continue
        element['data'] = {**element['data'], 'items': [*(element['data'].get('items') or []), item][:100]}
        rolls.append({'key': element['key'], 'level': level, 'seed': seed, 'table': TREASURE,
                      'row': ((effect.get('result') or {}).get('row')), 'ref': item.get('ref')})
        log_event('preparer.treasure', reason='drawn', session_id=ctx.session_id)
    return rolls

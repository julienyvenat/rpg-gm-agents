"""Butin, lot 2 (CDC « Butin, inventaire de groupe et commerce » v1.0 : BU-8, BU-9) : le MJ IA distribue le butin.

- Le butin **préparé** d'une scène (élément `loot` du codex : rencontre, lieu, cachette) se lit en vue MJ ; le modèle n'y
  voit jamais les propriétés d'un objet inconnu, seulement le nom montré aux joueurs.
- Le donner le pose dans l'inventaire du groupe de rpg-characters, **trouvé** : il devient visible des joueurs et chaque
  mouvement est au journal. L'opération dérive de la campagne et de l'élément : un même butin n'est donné qu'une fois,
  même après une coupure ou un tour relancé.
- Le butin **improvisé** est d'abord noté dans la version de la campagne par la table (le MJ IA n'a que la lecture sur
  le codex), puis donné de la même façon. Table ou codex indisponibles : il est donné quand même, sans trace codex
  (`traced: false`), pour ne jamais bloquer le tour.
- Partager un butin trouvé envoie ses objets au sac commun et ses pièces à la caisse commune.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from uuid import NAMESPACE_URL, uuid5

from rpg_gm_agents.errors import GMError, UpstreamUnavailable, ValidationFailed

SCENE = re.compile(r'^scene/[a-z0-9]+(?:[_-][a-z0-9]+)*$')
ELEMENT = re.compile(r'^prepared/[a-z0-9]+(?:[_-][a-z0-9]+)*$')
LOOT = re.compile(r'^loot/([0-9a-f-]{36})$')
MAX_LOOT = 50  # plafond d'une page du codex


def pick(value, lang):
    """Texte localisé ({fr, en}) dans la langue de la partie, sinon l'autre."""
    if isinstance(value, str):
        return value
    if not isinstance(value, dict):
        return ''
    return value.get(lang) or value.get('fr' if lang == 'en' else 'en') or ''


def gm(ctx):
    """Le butin se lit et se donne en vue MJ (jeton de service du MJ IA), même pendant la narration destinée aux joueurs."""
    return dataclasses.replace(ctx, view='gm')


def operation(*parts):
    return str(uuid5(NAMESPACE_URL, 'rpg-gm-agents:loot:' + ':'.join(parts)))


def summary(element, lang):
    """Ce que voit le modèle d'un butin préparé : jamais les propriétés d'un objet inconnu, ni sa référence au SRD."""
    data = element.get('data') if isinstance(element.get('data'), dict) else {}
    items = []
    for item in (data.get('items') or [])[:100]:
        known = item.get('identified', True) is not False
        entry = {'name': pick(item.get('name'), lang) or (item.get('ref') if known else ''), 'quantity': item.get('quantity', 1)}
        entry |= {'ref': item['ref']} if known and item.get('ref') else {'unknown': True} if not known else {}
        items.append(entry)
    return {'id': element.get('id'), 'source': element.get('key'), 'title': pick(data.get('title'), lang),
            'discovery': pick(data.get('discovery'), lang), 'items': items, 'coins': data.get('coins') or {},
            'improvised': bool(element.get('improvised'))}


def unknown_hidden(value):
    """Propriétés et référence des objets inconnus retirées, à toute profondeur (inventaire lu en vue MJ pour un modèle)."""
    if isinstance(value, list):
        return [unknown_hidden(child) for child in value]
    if not isinstance(value, dict):
        return value
    hidden = ('properties', 'ref', 'price') if value.get('identified') is False else ()
    return {key: unknown_hidden(child) for key, child in value.items() if key not in hidden}


def for_characters(data, lang):
    """Butin du codex → corps de `prepare_loot` de rpg-characters (noms dans la langue de la partie)."""
    items = []
    for item in data.get('items') or []:
        value = {key: item[key] for key in ('quantity', 'weight_lb', 'price', 'ref', 'identified', 'properties') if key in item}
        if pick(item.get('name'), lang):
            value['name'] = pick(item.get('name'), lang)[:200]
        if pick(item.get('description'), lang):
            value['description'] = pick(item.get('description'), lang)[:2000]
        items.append(value)
    return {'title': pick(data.get('title'), lang)[:200] or 'Butin', 'items': items, 'coins': data.get('coins') or {}}


async def _call(registry, name, args, ctx):
    from rpg_gm_agents.mcp_clients.registry import ENGINE
    res = await registry.call(ENGINE, name, args, ctx)
    if not res.ok:
        if res.error_code in ('upstream_unavailable', 'service_unavailable', 'timeout'):
            raise UpstreamUnavailable(reason=res.error_code)
        raise GMError('Loot refused', reason=res.error_code or 'upstream_error')
    return res.data if isinstance(res.data, dict) else {}


async def given_sources(registry, ctx):
    """Butins déjà dans l'inventaire du groupe, par élément du codex (source_ref)."""
    inventory = await _call(registry, 'get_party_inventory', {}, gm(ctx))
    return {loot.get('source_ref'): loot for loot in inventory.get('loots') or [] if loot.get('source_ref')}


async def scene_loot(registry, ctx, scene_id):
    """Butin préparé ou improvisé (prêt) d'une scène, et s'il a déjà été donné."""
    if not isinstance(scene_id, str) or not SCENE.match(scene_id):
        raise ValidationFailed('Unknown scene', reason='invalid_scene')
    page = await _call(registry, 'list_loot_elements', {'owner_id': scene_id, 'kind': 'loot', 'status': 'ready',
                                                        'limit': MAX_LOOT}, gm(ctx))
    try:
        given = await given_sources(registry, ctx)
    except GMError:
        given = {}  # inventaire indisponible : la liste reste utile, le don reste unique par son opération
    loot = []
    for element in (page.get('items') or [])[:MAX_LOOT]:
        data = element.get('data') if isinstance(element, dict) else None
        if isinstance(data, dict) and not data.get('items') and not any((data.get('coins') or {}).values()):
            continue  # rien à prendre ici (lieu sans butin)
        if isinstance(element, dict) and element.get('kind') == 'loot':
            loot.append(summary(element, ctx.lang) | {'given': 'codex:' + str(element.get('id')) in given})
    return {'scene_id': scene_id, 'loot': loot}


async def give(registry, ctx, body, source_ref, op):
    """Pose un butin, trouvé, dans l'inventaire du groupe ; le même `op` rejoue la même réponse (aucun doublon)."""
    args = body | {'operation_id': op, 'status': 'found'} | ({'source_ref': source_ref} if source_ref else {})
    data = await _call(registry, 'prepare_loot', args, gm(ctx))
    loot = data.get('loot') if isinstance(data.get('loot'), dict) else data
    return {'applied': True, 'loot_id': loot.get('id'), 'title': body['title'], 'items': len(body['items']),
            'coins': body['coins']}


async def give_prepared(registry, ctx, scene_id, element_id):
    if not isinstance(element_id, str) or not ELEMENT.match(element_id):
        raise ValidationFailed('Unknown loot', reason='invalid_loot')
    page = await _call(registry, 'list_loot_elements', {'owner_id': scene_id, 'kind': 'loot', 'status': 'ready',
                                                        'limit': MAX_LOOT}, gm(ctx))
    element = next((e for e in page.get('items') or [] if isinstance(e, dict) and e.get('id') == element_id), None)
    if element is None or element.get('kind') != 'loot':
        raise ValidationFailed('Unknown loot', reason='invalid_loot')
    body = for_characters(element.get('data') or {}, ctx.lang)
    try:
        return await give(registry, ctx, body, 'codex:' + element_id, operation(str(ctx.campaign_ref), element_id))
    except GMError as error:
        if error.reason in ('operation_conflict', 'conflict'):  # déjà donné (puis corrigé par le créateur) : jamais deux fois
            return {'applied': False, 'reason': 'already_given'}
        raise


async def give_improvised(registry, ctx, args, trace, op):
    """`trace(body)` note le butin dans la version de la campagne (table) et rend l'élément du codex. `op` ne dépend que
    de la demande (jamais de l'issue de la trace) : une trace qui échoue puis réussit au renvoi ne donne pas deux fois."""
    loot = {'title': args['title'][:200], 'items': args.get('items') or [], 'coins': args.get('coins') or {}}
    try:
        element_id = (await trace(loot | {'discovery': args.get('discovery', ''), 'lang': ctx.lang})).get('element_id')
    except (GMError, UpstreamUnavailable):
        element_id = None  # table ou codex indisponibles : le butin est donné quand même, sans trace codex
    try:
        result = await give(registry, ctx, loot, 'codex:' + element_id if element_id else None, op)
    except GMError as error:
        if error.reason in ('operation_conflict', 'conflict'):  # déjà donné au premier envoi (trace alors absente)
            return {'applied': False, 'reason': 'already_given', 'traced': bool(element_id)}
        raise
    return result | {'traced': bool(element_id)}


async def share(registry, ctx, loot_id):
    match = LOOT.match(loot_id or '') if isinstance(loot_id, str) else None
    if match is None:
        raise ValidationFailed('Unknown loot', reason='invalid_loot')
    data = await _call(registry, 'share_party_loot', {'loot': match.group(1), 'operation_id': operation('share', loot_id)}, gm(ctx))
    return {'applied': True, 'loot_id': loot_id} | {k: data[k] for k in ('moved', 'purse') if k in data}


ITEM = {'type': 'object', 'additionalProperties': False, 'properties': {
    'name': {'type': 'string', 'maxLength': 200, 'description': 'name shown to the players (required for an unknown item)'},
    'description': {'type': 'string', 'maxLength': 2000},
    'quantity': {'type': 'integer', 'minimum': 1, 'maximum': 10000},
    'ref': {'type': 'string', 'pattern': r'^rules:(equipment|magic_item)/[a-z0-9]+(?:-[a-z0-9]+)*$',
            'description': 'SRD item: name, weight and price come from the rules engine'},
    'weight_lb': {'type': 'number', 'minimum': 0}, 'price': {'type': 'object'},
    'identified': {'type': 'boolean', 'description': 'false: unknown item, its properties stay hidden from the players'},
    'properties': {'type': 'object', 'description': 'GM only until identified'}}}
COINS = {'type': 'object', 'description': 'coins by currency, e.g. {"gp": 12}',
         'additionalProperties': {'type': 'integer', 'minimum': 0}}
IMPROVISE = {'title': {'type': 'string', 'minLength': 1, 'maxLength': 200},
             'discovery': {'type': 'string', 'maxLength': 2000}, 'items': {'type': 'array', 'maxItems': 100, 'items': ITEM},
             'coins': COINS}


def register_loot_tools(registry, scenes):
    """Outils locaux du narrateur du MJ IA, pendant la partie seulement (une consultation du MJ humain ne donne rien)."""
    from rpg_gm_agents.mcp_clients.registry import ToolDef, _obj

    def live(ctx):
        if ctx.view != 'player':
            raise GMError('Loot is given during the live narration', reason='loot_not_allowed')

    async def current(ctx, value):
        if value:
            return value
        overview = await scenes.overview(ctx.session_id, ctx.lang) or {}
        scene = (overview.get('current') or {}).get('scene_id')
        if not scene:
            raise ValidationFailed('No current scene', reason='no_current_scene')
        return scene

    async def listing(args, ctx):
        live(ctx)
        return await scene_loot(registry, ctx, await current(ctx, args.get('scene_id')))

    async def reveal(args, ctx):
        live(ctx)
        return await give_prepared(registry, ctx, await current(ctx, args.get('scene_id')), args['element_id'])

    async def improvise(args, ctx):
        live(ctx)
        digest = hashlib.sha256(json.dumps(args, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

        async def trace(body):
            return await scenes.command(ctx.session_id, 'improvise_loot', body, ctx.turn_id)
        return await give_improvised(registry, ctx, args, trace, operation(ctx.session_id, ctx.turn_id, digest))

    async def pool(args, ctx):
        live(ctx)
        return await share(registry, ctx, args['loot_id'])

    tools = (
        ('list_scene_loot', 'local:loot_list',
         "Read the loot of a scene (GM only, not yet found by the players): encounters, the place, hiding spots, with how "
         "to find it and whether it was already given. Unknown items show only the name the players will see.",
         _obj({'scene_id': {'type': 'string', 'description': 'scene/<slug>; default: the current scene'}}, []), listing),
        ('give_prepared_loot', 'local:loot_give',
         "The players FIND a prepared loot (they searched the body, opened the chest...): it goes into the party "
         "inventory, visible to all, logged. Given once only; narrate what they find without revealing hidden properties.",
         _obj({'element_id': {'type': 'string', 'description': 'prepared/<slug> from list_scene_loot'},
               'scene_id': {'type': 'string', 'description': 'scene/<slug>; default: the current scene'}}, ['element_id']),
         reveal),
        ('improvise_loot', 'local:loot_improvise',
         "The players find loot that was not prepared: invent it modestly (SRD items by ref when possible) and give it; "
         "it is kept in the campaign's version of the universe.", _obj(IMPROVISE, ['title']), improvise),
        ('share_loot', 'local:loot_share',
         "Only when the players agree to pool a found loot: its items go to the shared bag, its coins to the shared purse.",
         _obj({'loot_id': {'type': 'string', 'description': 'loot/<uuid> returned when the loot was given'}}, ['loot_id']),
         pool),
    )
    for name, scope, description, parameters, handler in tools:
        registry.register_local(ToolDef(name, 'local', scope, description, parameters, ('narrator',)), handler)

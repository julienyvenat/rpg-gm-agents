"""Contenu préparé du scénario pour le MJ IA (CDC « Préparation du scénario en amont » v1.0, lot 5).

- PS-11 : le MJ IA reçoit la liste du contenu préparé de la scène et le déclenche par outil ; il ne le regénère jamais.
- PS-12 : il ajoute en direct un texte ou une réplique quand rien de préparé ne convient.
- PS-13, PS-16 : hors scénario, il improvise (PNJ, lieu, scène réintégrés dans l'univers, marqués « improvisé »)...
- PS-16, PS-17 : ... puis, une fois le délai réglé par l'hôte écoulé, il ramène les joueurs au scénario principal par un
  événement narratif (`return_to_scenario` dans les faits du tour, calculé par le code depuis la table).
- PS-18 : il signale lui-même le hors scénario par outil ; le MJ humain est alors prévenu par la table.

Tout passe par les outils MCP de rpg-table (`get_prepared_scenes`, `launch_prepared_scene`…), avec l'identité de service
du MJ IA : la table garde la diffusion « MJ seul », les fichiers, l'usage du scénario et l'écriture dans le codex.
"""
from __future__ import annotations

import hashlib
import json
import re
from uuid import NAMESPACE_URL, uuid5

from rpg_gm_agents.errors import GMError, UpstreamUnavailable, ValidationFailed

SCENE = re.compile(r'^scene/[a-z0-9]+(?:[_-][a-z0-9]+)*$')
MAX_ELEMENTS = 30


class TableScenes:
    def __init__(self, table):
        self.table = table

    async def overview(self, session_id, lang='fr'):
        """Scènes du scénario, scène en cours et hors scénario ; None sans table liée (dev hors ligne)."""
        table_id = self.table._table_id(session_id)
        if table_id is None:
            return None
        return await self.table.call('get_prepared_scenes', {'session_id': table_id, 'lang': lang})

    async def content(self, session_id, scene_id, lang='fr'):
        table_id = self.table._table_id(session_id)
        if table_id is None:
            return {'scene_id': scene_id, 'elements': [], 'reason': 'no_table_binding'}
        data = await self.table.call('get_prepared_scene', {'session_id': table_id, 'scene_id': scene_id, 'lang': lang})
        return {'scene_id': data.get('scene_id'), 'title': data.get('title'),
                'elements': [{k: e.get(k) for k in ('id', 'kind', 'npc_id', 'text', 'played')}
                             for e in (data.get('elements') or [])[:MAX_ELEMENTS] if isinstance(e, dict)]}

    async def command(self, session_id, tool, body, turn_id):
        """Commande MJ de la table ; l'opération vient du tour et de la demande : un tour relancé ne diffuse rien deux fois."""
        table_id = self.table._table_id(session_id)
        if table_id is None:
            return {'applied': False, 'reason': 'no_table_binding'}
        digest = hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        operation = str(uuid5(NAMESPACE_URL, f'rpg-table-{tool}:{table_id}:{turn_id}:{digest}'))
        data = await self.table.call(tool, {'session_id': table_id, 'operation_id': operation, **body}, write=True, retry=True)
        return {'applied': True} | {k: data.get(k) for k in ('scene_id', 'resource_id', 'element_id', 'reintegrated', 'off_script', 'event_id',
                                                             'voice', 'wait_ms', 'private', 'text') if k in data}


def scenario_facts(overview, lang='fr'):
    """Faits du tour (code, jamais le modèle) : scène en cours, scènes prévues et, délai atteint, le retour au scénario."""
    if not isinstance(overview, dict) or not overview.get('scenario_id'):
        return None
    current = overview.get('current') if isinstance(overview.get('current'), dict) else None
    scenes = [{'id': s.get('id'), 'title': s.get('title')} for s in (overview.get('scenes') or [])[:20] if isinstance(s, dict)]
    off = overview.get('off_script') if isinstance(overview.get('off_script'), dict) else {}
    facts = {'current_scene': {'id': current.get('scene_id'), 'title': current.get('title')} if current else None,
             'scenes': scenes,
             'off_script': {'active': bool(off.get('active')), 'minutes': off.get('minutes'),
                            'return_delay_minutes': off.get('return_delay_minutes')}}
    if off.get('active') and off.get('due'):
        target = facts['current_scene'] or (scenes[0] if scenes else None)
        facts['return_to_scenario'] = {'due': True, 'scene_id': (target or {}).get('id'), 'title': (target or {}).get('title')}
    return facts


def register_scene_tools(registry, scenes):
    """Outils locaux du narrateur du MJ IA ; une consultation du MJ humain ne déclenche rien à la table."""
    from rpg_gm_agents.mcp_clients.registry import ToolDef, _obj

    def player(ctx):
        if ctx.view != 'player':
            raise GMError('Prepared content belongs to the player-facing narration', reason='prepared_content_not_allowed')

    def scene_id(value):
        if not isinstance(value, str) or not SCENE.match(value):
            raise ValidationFailed('Unknown scene', reason='invalid_scene')
        return value

    async def listing(args, ctx):
        player(ctx)
        overview = await scenes.overview(ctx.session_id, ctx.lang)
        if overview is None:
            return {'scenes': [], 'reason': 'no_table_binding'}
        wanted = args.get('scene_id') or (overview.get('current') or {}).get('scene_id')
        result = {'current_scene': overview.get('current'), 'scenes': overview.get('scenes', [])[:20],
                  'off_script': overview.get('off_script')}
        if wanted:
            result['content'] = await scenes.content(ctx.session_id, scene_id(wanted), ctx.lang)
        return result

    async def launch(args, ctx):
        player(ctx)
        return await scenes.command(ctx.session_id, 'launch_prepared_scene', {'scene_id': scene_id(args['scene_id']),
                                                                             'lang': ctx.lang}, ctx.turn_id)

    async def play(args, ctx):
        player(ctx)
        return await scenes.command(ctx.session_id, 'play_prepared_element', {'element_id': args['element_id'],
                                                                             'lang': ctx.lang}, ctx.turn_id)

    async def live(args, ctx):
        player(ctx)
        body = {'kind': args['kind'], 'text': args['text'], 'lang': ctx.lang}
        if args.get('npc_id'):
            body['npc_id'] = args['npc_id']
        return await scenes.command(ctx.session_id, 'add_live_content', body, ctx.turn_id)

    async def improvise(args, ctx):
        player(ctx)
        return await scenes.command(ctx.session_id, 'improvise_element', {'type': args['type'], 'name': args['name'],
                                    'description': args.get('description', ''), 'lang': ctx.lang}, ctx.turn_id)

    async def flag(args, ctx):
        player(ctx)
        return await scenes.command(ctx.session_id, 'set_off_script', {'off_script': True}, ctx.turn_id)

    async def back(args, ctx):
        """Retour au scénario principal : fin du hors scénario, puis la scène indiquée joue son contenu préparé."""
        player(ctx)
        target = scene_id(args['scene_id']) if args.get('scene_id') else None
        result = await scenes.command(ctx.session_id, 'set_off_script', {'off_script': False}, ctx.turn_id)
        current = ((await scenes.overview(ctx.session_id, ctx.lang) or {}).get('current') or {}).get('scene_id')
        if target and target == current:
            # Les joueurs reviennent à la scène en cours : sa narration préparée a déjà été jouée, rien n'est rejoué.
            result |= {'scene': {'applied': False, 'reason': 'already_current'}}
        elif target:
            try:
                result |= {'scene': await scenes.command(ctx.session_id, 'launch_prepared_scene',
                                                         {'scene_id': target, 'lang': ctx.lang}, ctx.turn_id)}
            except UpstreamUnavailable as error:  # rien de préparé ou scène inconnue : le récit ramène quand même
                result |= {'scene': {'applied': False, 'reason': error.reason}}
        return result

    tools = (
        ('list_prepared_content', 'local:prepared_list',
         "Read what is PREPARED for the scenario (GM only, never told as such): the current scene, the scenes of the "
         "scenario and the ready content of a scene (narration, image, music, NPC lines) with their ids. Read it before "
         "inventing a scene's description or an NPC's line that may already exist.",
         _obj({'scene_id': {'type': 'string', 'description': 'scene/<slug>; default: the current scene'}}, []), listing),
        ('launch_prepared_scene', 'local:prepared_launch',
         "The players reach a planned scene: the table plays its prepared narration, image and music at once (no "
         "generation). Then narrate briefly what is new, without repeating the prepared narration. TABLE LIMITS win over "
         "prepared content: when the table has limits, read the scene with list_prepared_content first; if its "
         "narration shows a line or describes a veiled theme, do not launch it and narrate the scene yourself.",
         _obj({'scene_id': {'type': 'string'}}, ['scene_id']), launch),
        ('play_prepared_content', 'local:prepared_play',
         "Play one prepared element (an NPC line, a narration, an image or the music) of the current scene; never rewrite it. TABLE "
         "LIMITS win: never play an element that shows a line or describes a veiled theme.",
         _obj({'element_id': {'type': 'string', 'description': 'prepared/<slug> from list_prepared_content'}}, ['element_id']), play),
        ('add_live_content', 'local:prepared_live',
         "Add live a short narration or a line of an NPC present when nothing prepared fits; it is kept in the universe.",
         _obj({'kind': {'type': 'string', 'enum': ['narration', 'npc_line']}, 'text': {'type': 'string', 'maxLength': 4000},
               'npc_id': {'type': 'string', 'description': 'npc/<slug>, required for an npc_line'}}, ['kind', 'text']), live),
        ('improvise_element', 'local:prepared_improvise',
         "The players went off the scenario and you invent an NPC, a place or a scene: record it in the universe "
         "(marked 'improvised in play'). Name it and describe it in one or two sentences, GM only.",
         _obj({'type': {'type': 'string', 'enum': ['npc', 'location', 'scene']},
               'name': {'type': 'string', 'maxLength': 200}, 'description': {'type': 'string', 'maxLength': 4000}},
              ['type', 'name']), improvise),
        ('flag_off_scenario', 'local:prepared_off_script',
         "Call ONCE when the players clearly leave the planned scenario: the table warns the human GM and starts the "
         "return delay. Then improvise.", _obj({}, []), flag),
        ('return_to_scenario', 'local:prepared_return',
         "Only when the facts carry `return_to_scenario`: after narrating an event that brings the players back to the "
         "main scenario, end the off-scenario and launch the given scene.",
         _obj({'scene_id': {'type': 'string', 'description': 'scene/<slug> given by return_to_scenario'}}, []), back),
    )
    for name, scope, description, parameters, handler in tools:
        registry.register_local(ToolDef(name, 'local', scope, description, parameters, ('narrator',)), handler)

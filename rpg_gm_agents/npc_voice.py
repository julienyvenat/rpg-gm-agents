"""Le MJ IA fait parler un PNJ avec son portrait et sa voix (CDC « Identité visuelle et sonore des PNJ », lot 5).

Outil local du narrateur `npc_speaks` -> outil `say_npc_line` de rpg-table : la table diffuse la réplique tout de
suite (texte, portrait ; audio pré-généré d'une réplique fétiche, S-2 ; cri d'une créature muette, S-5 ; message privé
avec `character_id`, S-6). Pour une réplique improvisée d'un PNJ à la voix confirmée, la table répond `voice: live` :
ce module fait alors cloner la réplique par rpg-media (S-3), en tâche de fond, et la rattache à la table
(`attach_npc_voice`) si elle arrive avant `wait_ms`. Sinon la table a déjà lu la réplique avec la voix du narrateur
(S-4). Le tour n'attend jamais cette voix.

Le bloc identité (extrait de référence, transcription) est lu en vue MJ par le code, jamais montré au modèle. Sans GPU
local, media retombe sur une voix générique (repli OpenAI / OpenRouter, ID-7) : elle est acceptée ici, en direct.
"""
from __future__ import annotations

import asyncio
import re
import time
from uuid import NAMESPACE_URL, uuid5

from rpg_gm_agents.errors import GMError, UpstreamUnavailable, ValidationFailed
from rpg_gm_agents.logging_utils import log_event
from rpg_gm_agents.mcp_clients.registry import ENGINE

OWNER = re.compile(r'^(npc|monster)/[a-z0-9]+(?:[_-][a-z0-9]+)*$')
KEY = re.compile(r'^[a-z0-9]+(?:[_-][a-z0-9]+)*$')
CHARACTER = re.compile(r'^characters:character/[0-9a-f-]{36}$')
SIGNATURE_KEYS = ('greeting', 'farewell', 'threat', 'refusal', 'bargain', 'fear', 'thanks', 'anger', 'rumor', 'dont_know')
MARGIN = 0.5  # secondes gardées pour rattacher la voix avant la fin de l'attente de la table


class NpcVoice:
    def __init__(self, registry, scenes, table, settings, *, poll: float = 0.5):
        self.registry, self.scenes, self.table, self.settings, self.poll = registry, scenes, table, settings, poll
        self.tasks: set[asyncio.Task] = set()

    async def speak(self, args, ctx):
        if ctx.view != 'player':
            raise GMError('NPC lines belong to the player-facing narration', reason='prepared_content_not_allowed')
        npc_id, key, text, to = args.get('npc_id'), args.get('key'), args.get('text'), args.get('character_id')
        if not isinstance(npc_id, str) or not OWNER.match(npc_id):
            raise ValidationFailed('Unknown NPC', reason='invalid_npc')
        if key is not None and (not isinstance(key, str) or not KEY.match(key)):
            raise ValidationFailed('Unknown line', reason='invalid_line_key')
        if to is not None and (not isinstance(to, str) or not CHARACTER.match(to)):
            raise ValidationFailed('Unknown character', reason='invalid_character')
        if key is None and not (isinstance(text, str) and text.strip()) and not npc_id.startswith('monster/'):
            raise ValidationFailed('A line needs a key or a text', reason='missing_line')
        body = {'npc_id': npc_id, 'lang': ctx.lang} | ({'to': to} if to else {})
        try:
            result = await self.say(ctx, body | ({'key': key} if key else {'text': text.strip()} if text else {}))
        except UpstreamUnavailable as error:
            if key is None or not (isinstance(text, str) and text.strip()) or error.reason != 'not_found':
                raise
            result = await self.say(ctx, body | {'text': text.strip()})  # pas de réplique fétiche sous cette clé : le texte
        if result.get('voice') == 'live' and isinstance(result.get('event_id'), str):
            spoken = text.strip() if isinstance(text, str) and text.strip() else None
            if spoken:
                task = asyncio.create_task(self.clone(ctx, npc_id, spoken, result['event_id'],
                                                      float(result.get('wait_ms') or 0) / 1000))
                self.tasks.add(task)
                task.add_done_callback(self.tasks.discard)
        return {k: result.get(k) for k in ('applied', 'voice', 'private', 'reason') if k in result}

    async def say(self, ctx, body):
        return await self.scenes.command(ctx.session_id, 'say_npc_line', body, ctx.turn_id)

    async def clone(self, ctx, npc_id, text, event_id, wait):
        """S-3 : la réplique clonée de la voix confirmée, rattachée à la table si elle arrive à temps ; sinon rien (S-4)."""
        deadline = time.monotonic() + max(0.0, wait - MARGIN)
        outcome = 'late'
        try:
            identity = await self.registry.call(ENGINE, 'get_npc_identity', {'owner_id': npc_id}, ctx)
            voice = ((identity.data or {}).get('effective') or {}).get('voice') if identity.ok else None
            if not voice or not voice.get('asset_ref') or not voice.get('transcript'):
                outcome = 'no_voice'
                return
            speech = {'text': text[:1000], 'lang': ctx.lang, 'format': 'mp3',
                      'reference_asset_id': voice['asset_ref'].removeprefix('media:'),
                      'reference_text': voice['transcript']}
            body = {'speech': speech, 'provider': self.settings.identity_speech_provider,
                    'campaign_ref': ctx.campaign_ref, 'universe_ref': ctx.universe_ref}
            job = await self.registry.call(ENGINE, 'clone_speech', {'body': body}, ctx)
            if not job.ok or not isinstance((job.data or {}).get('id'), str):
                outcome = 'media_refused'
                return
            view = job.data
            while view.get('status') not in ('done', 'failed') and time.monotonic() < deadline:
                await asyncio.sleep(self.poll)
                read = await self.registry.call(ENGINE, 'get_job', {'ident': view['id'].removeprefix('job/')}, ctx)
                if read.ok and isinstance(read.data, dict):
                    view = read.data
            if view.get('status') != 'done' or not view.get('asset_ids') or time.monotonic() >= deadline + MARGIN:
                outcome = 'failed' if view.get('status') == 'failed' else 'late'
                return
            table_id = self.table._table_id(ctx.session_id)
            if table_id is None:
                outcome = 'no_table_binding'
                return
            await self.table.call('attach_npc_voice', {
                'session_id': table_id, 'event_id': event_id, 'asset_ref': 'media:' + view['asset_ids'][0],
                'operation_id': str(uuid5(NAMESPACE_URL, f'rpg-table-attach-npc-voice:{event_id}'))}, write=True)
            outcome = 'attached'
        except (GMError, asyncio.TimeoutError):
            outcome = 'failed'
        finally:
            log_event('npc.voice', reason=outcome, session_id=ctx.session_id, turn_id=ctx.turn_id)


def register_npc_tools(registry, voice: NpcVoice):
    from rpg_gm_agents.mcp_clients.registry import ToolDef, _obj
    registry.register_local(ToolDef(
        'npc_speaks', 'local', 'local:npc_speaks',
        "Make an NPC present (npc/<slug>) or a creature (monster/<slug>) speak aloud at the table, with its own portrait "
        "and voice: `key` for one of its signature lines when it fits (" + ', '.join(SIGNATURE_KEYS) + "), played at "
        "once; otherwise `text` for an improvised line (also give `text` with a key: it is used if the line does not "
        "exist). A mute creature plays its cry. `character_id` makes it a private line heard by that character only. "
        "Do not repeat the line in your narration.",
        _obj({'npc_id': {'type': 'string', 'description': 'npc/<slug> or monster/<slug>'},
              'key': {'type': 'string', 'enum': list(SIGNATURE_KEYS)},
              'text': {'type': 'string', 'maxLength': 1000},
              'character_id': {'type': 'string', 'description': 'characters:character/<uuid> for a private line'}},
             ['npc_id']), ('narrator',)), voice.speak)

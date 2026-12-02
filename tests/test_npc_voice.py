"""Identité des PNJ, lot 5 (CDC « Identité visuelle et sonore des PNJ », S-1 à S-6) : le MJ IA fait parler un PNJ par
`npc_speaks` ; une réplique improvisée est clonée de la voix confirmée et rattachée à la table si elle arrive à temps.
Le faux rpg-table suit `docs/npc-speech.md` de rpg-table ; le faux codex et le faux media suivent leurs contrats."""
import asyncio
import uuid

import pytest

from rpg_gm_agents.config import Settings
from rpg_gm_agents.errors import GMError
from rpg_gm_agents.mcp_clients.backend import CallableBackend, ToolResult
from rpg_gm_agents.mcp_clients.registry import CallContext, ToolRegistry
from rpg_gm_agents.mcp_clients.tokens import StaticTokenProvider
from rpg_gm_agents.npc_voice import NpcVoice, register_npc_tools
from rpg_gm_agents.table_scenes import TableScenes
from rpg_gm_agents.testing.hidden_table import TABLE
from tests.test_hidden_rolls import linked
from tests.test_table_scenes import FakeSceneTable

VOICE = 'media:asset/' + str(uuid.uuid4())


class NpcTable(FakeSceneTable):
    """`say_npc_line` et `attach_npc_voice` de rpg-table : voix `line` pour une réplique fétiche, `live` sinon."""

    def __init__(self):
        super().__init__()
        self.lines = {'greeting': 'Bienvenue au port.', 'rumor': 'On dit que le phare est hanté.'}
        self.recorded = {'greeting'}  # « rumor » n'est pas encore enregistrée : la table la dit en `live`

    async def call(self, tool, arguments, *, token, request_id):
        if tool not in ('say_npc_line', 'attach_npc_voice'):
            return await super().call(tool, arguments, token=token, request_id=request_id)
        self.calls.append((tool, dict(arguments)))
        assert arguments['session_id'] == TABLE
        if tool == 'attach_npc_voice':
            return ToolResult(True, {'event_id': arguments['event_id'], 'asset_ref': arguments['asset_ref'], 'in_time': True})
        if 'key' in arguments and arguments['key'] not in self.lines:
            return ToolResult(False, {'error': {'code': 'not_found'}}, 'not_found')
        if 'key' not in arguments and 'text' not in arguments and not arguments['npc_id'].startswith('monster/'):
            return ToolResult(False, {'error': {'code': 'validation_error'}}, 'validation_error')
        voice = ('cry' if arguments['npc_id'].startswith('monster/') else 'line' if arguments.get('key') in self.recorded
                 else 'live')
        text = self.lines[arguments['key']] if 'key' in arguments else arguments.get('text')
        return ToolResult(True, {'operation_id': arguments['operation_id'], 'event_id': str(uuid.uuid5(uuid.NAMESPACE_URL, arguments['operation_id'])),
                                 'voice': voice, 'wait_ms': 3000 if voice == 'live' else 0, 'private': 'to' in arguments}
                          | ({'text': text} if voice == 'live' else {}))


class Media:
    def __init__(self):
        self.jobs, self.bodies, self.done_after = {}, [], 1

    def handle(self, tool, args, token):
        if tool == 'generate_speech':
            self.bodies.append((args['body'], token))
            ident = 'job/' + str(uuid.uuid4())
            self.jobs[ident] = {'id': ident, 'status': 'queued', 'asset_ids': [], 'reads': 0}
            return {k: v for k, v in self.jobs[ident].items() if k != 'reads'}
        if tool == 'get_job':
            job = self.jobs['job/' + args['ident']]
            job['reads'] += 1
            if job['reads'] >= self.done_after:
                job.update(status='done', asset_ids=['asset/' + str(uuid.uuid4())])
            return {k: v for k, v in job.items() if k != 'reads'}
        return ToolResult(False, {'error': {'code': 'not_found'}}, 'not_found')


class Tokens(StaticTokenProvider):
    def __init__(self):
        super().__init__({'rpg-codex': 'CODEX', 'rpg-codex:player': 'CODEX-PLAYER', 'rpg-media': 'MEDIA'})
        self.asked = []

    async def token(self, audience, scopes, *, view='gm'):
        self.asked.append((audience, tuple(scopes), view))
        return await super().token(audience, scopes, view=view)


@pytest.fixture
def npc_world():
    backend, media, tokens = NpcTable(), Media(), Tokens()
    codex_calls = []

    def codex(tool, args, token):
        codex_calls.append((tool, args, token))
        assert tool == 'get_npc_identity'
        voice = {'asset_ref': VOICE, 'transcript': 'Je suis Mara.', 'from': 'npc/mara'} if args['owner_id'] == 'npc/mara' else None
        return {'owner_id': args['owner_id'], 'effective': {'voice': voice}, 'voice': {'description': 'SECRET'}}
    registry = ToolRegistry({'codex': CallableBackend(codex), 'media': CallableBackend(media.handle)}, tokens)
    table, _ = linked(backend)
    voice = NpcVoice(registry, TableScenes(table), table, Settings(provider='fake', env='dev'), poll=0.01)
    register_npc_tools(registry, voice)
    ctx = CallContext(view='player', session_id='gm-session', turn_id='turn-1', lang='fr', campaign_ref='campaign/x',
                      universe_ref='codex:universe/x', character_ids=frozenset())
    return registry, voice, backend, media, tokens, codex_calls, ctx


def speak(registry, voice, args, ctx):
    async def scenario():
        result = await registry.call('narrator', 'npc_speaks', args, ctx)
        await asyncio.gather(*voice.tasks)
        return result
    return asyncio.run(scenario())


def test_a_signature_line_is_played_by_the_table_without_any_synthesis(npc_world):
    registry, voice, backend, media, _, codex_calls, ctx = npc_world
    result = speak(registry, voice, {'npc_id': 'npc/mara', 'key': 'greeting'}, ctx)
    assert result.ok and result.data == {'applied': True, 'voice': 'line', 'private': False}
    assert backend.sent('say_npc_line')[0] | {'operation_id': None} == {
        'session_id': TABLE, 'operation_id': None, 'npc_id': 'npc/mara', 'key': 'greeting', 'lang': 'fr'}
    assert media.bodies == [] and codex_calls == []
    # clé absente : le texte donné avec elle est dit à la place
    fallback = speak(registry, voice, {'npc_id': 'npc/mara', 'key': 'thanks', 'text': 'Merci, étrangers.'}, ctx)
    assert fallback.data['voice'] == 'live' and backend.sent('say_npc_line')[-1]['text'] == 'Merci, étrangers.'


def test_an_improvised_line_is_cloned_from_the_confirmed_voice_and_attached(npc_world):
    registry, voice, backend, media, tokens, codex_calls, ctx = npc_world
    result = speak(registry, voice, {'npc_id': 'npc/mara', 'text': 'Vous cherchez un passeur ?'}, ctx)
    assert result.data['voice'] == 'live'
    body, token = media.bodies[0]
    assert body['speech'] == {'text': 'Vous cherchez un passeur ?', 'lang': 'fr', 'format': 'mp3',
                              'reference_asset_id': VOICE.removeprefix('media:'), 'reference_text': 'Je suis Mara.'}
    assert body['campaign_ref'] == 'campaign/x' and body['provider'] == 'default'
    # voix de référence de préparation : scope media:prepare ; bloc identité lu en vue MJ par le code seul
    assert ('rpg-media', ('media:generate', 'media:prepare'), 'gm') in tokens.asked
    assert codex_calls[0][1] == {'owner_id': 'npc/mara', 'universe_id': 'universe/x', 'campaign_ref': 'campaign/x'}
    assert codex_calls[0][2] == 'CODEX'
    attached = backend.sent('attach_npc_voice')
    assert len(attached) == 1 and attached[0]['asset_ref'].startswith('media:asset/')
    assert 'SECRET' not in str(result.data) and 'Je suis Mara' not in str(result.data)


def test_an_unrecorded_signature_line_is_cloned_with_the_words_the_table_said(npc_world):
    registry, voice, backend, media, _, _, ctx = npc_world
    result = speak(registry, voice, {'npc_id': 'npc/mara', 'key': 'rumor', 'text': 'Autre chose.'}, ctx)
    assert result.data['voice'] == 'live' and 'text' not in result.data
    assert media.bodies[0][0]['speech']['text'] == 'On dit que le phare est hanté.'
    assert len(backend.sent('attach_npc_voice')) == 1


def test_a_late_or_missing_voice_is_never_attached_and_never_blocks(npc_world):
    registry, voice, backend, media, _, _, ctx = npc_world
    media.done_after = 10 ** 6  # le GPU ne répond pas à temps : la table a déjà lu la voix du narrateur (S-4)
    voice.poll = 0.2
    original = voice.clone

    async def short(ctx, npc_id, text, event_id, wait):
        return await original(ctx, npc_id, text, event_id, 0.9)
    voice.clone = short
    result = speak(registry, voice, {'npc_id': 'npc/mara', 'text': 'Trop tard.'}, ctx)
    assert result.ok and backend.sent('attach_npc_voice') == []
    voice.clone = original
    speak(registry, voice, {'npc_id': 'npc/ivo', 'text': 'Je n’ai pas de voix confirmée.'}, ctx)
    assert len(media.bodies) == 1 and backend.sent('attach_npc_voice') == []


def test_mute_creatures_private_lines_and_validation(npc_world):
    registry, voice, backend, media, _, _, ctx = npc_world
    assert speak(registry, voice, {'npc_id': 'monster/boar'}, ctx).data['voice'] == 'cry'
    private = speak(registry, voice, {'npc_id': 'npc/mara', 'key': 'greeting',
                                      'character_id': 'characters:character/' + str(uuid.uuid4())}, ctx)
    assert private.data['private'] is True and backend.sent('say_npc_line')[-1]['to'].startswith('characters:character/')
    assert not speak(registry, voice, {'npc_id': 'npc/mara', 'key': 'Salut'}, ctx).ok  # clé hors du schéma de l'outil
    for args in ({'npc_id': 'mara', 'text': 'x'}, {'npc_id': 'npc/mara'}, {'npc_id': 'npc/mara', 'text': 'x', 'character_id': 'bob'}):
        with pytest.raises(GMError):
            speak(registry, voice, args, ctx)
    gm = CallContext(view='gm', session_id='gm-session', turn_id='turn-1', lang='fr', campaign_ref='campaign/x')
    with pytest.raises(GMError):
        speak(registry, voice, {'npc_id': 'npc/mara', 'key': 'greeting'}, gm)
    assert media.bodies == []

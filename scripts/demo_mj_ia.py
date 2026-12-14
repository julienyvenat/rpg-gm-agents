#!/usr/bin/env python
"""Démonstration reproductible : un MJ IA (fournisseur LLM FAKE, aucune clé) mène une session HTTP avec 2 joueurs humains
simulés sur 3 tours (6 actions), avec ambiance (open_scene, narration vocale, visuels).

    .venv/bin/python scripts/demo_mj_ia.py [--ambiance auto|real|stub] [--rounds 3]

À lancer depuis la racine du dépôt (réutilise `tests/support`). Ce qui est réel : le serveur HTTP rpg-gm-agents (uvicorn, loopback),
l'authentification JWT (émetteur de test), les routes /sessions et /turns (SSE), le routeur/narrateur/directeur de scène.
Ce qui est factice : le modèle de langage (script FAKE), rules/characters/media MCP (monde factice en mémoire), les joueurs.

AMBIANCE : rpg-gm-agents ne déclenche aucune ambiance de rpg-media (lacune connue, voir rpg-platform docs/e2e-parcours.md) ; ce
script joue donc le rôle d'orchestrateur et appelle `AmbianceBoard.open_scene` à chaque changement de scène.
  - `real` : bibliothèque rpg_media installée (fournisseur de voix `fake-speech`, WAV synthétique, aucun appel externe) ;
  - `stub` : STUB LOCAL de ce script (rpg-media indisponible) — affiché « STUB » dans la sortie ;
  - `auto`  : `real` si `import rpg_media` réussit, sinon `stub`.
"""
import argparse
import asyncio
import json
import os
import socket
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # racine du dépôt : tests.support

os.environ.setdefault("GM_AGENTS_ENV", "dev")
if os.environ["GM_AGENTS_ENV"] not in ("dev", "test"):
    sys.exit("ECHEC : la démonstration n'utilise que le fournisseur fake (GM_AGENTS_ENV=dev).")
for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "LLM_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
    os.environ.pop(key, None)  # jamais de clé réelle

import logging  # noqa: E402

import httpx  # noqa: E402
import uvicorn  # noqa: E402

from rpg_gm_agents.api.app import create_app  # noqa: E402
from rpg_gm_agents.auth import Authenticator, StaticMembership, make_jwks_cache  # noqa: E402
from rpg_gm_agents.config import Limits, Settings  # noqa: E402
from rpg_gm_agents.db import make_engine  # noqa: E402
from rpg_gm_agents.llm.client import LLMClient  # noqa: E402
from rpg_gm_agents.llm.fake import FakeProvider  # noqa: E402
from rpg_gm_agents.mcp_clients.backend import CallableBackend  # noqa: E402
from rpg_gm_agents.mcp_clients.tokens import StaticTokenProvider, unverified_claims  # noqa: E402
from rpg_gm_agents.services import build_services  # noqa: E402
from tests.support.identity import ISSUER, TestIssuer  # noqa: E402
from tests.support.world import EDITION, World  # noqa: E402

UNIVERSE = "codex:universe/aria"
CAMPAIGN = "campaign/" + str(uuid.uuid4())  # même forme que celle générée par le hub
ROLEPLAY = {"intent": "roleplay", "summary": "dialogue", "target": None, "action_type": "dialogue"}
GENERATE = {"decision": "generate", "reason": "nouveau lieu"}
IGNORE = {"decision": "ignore", "reason": "même scène"}

# (joueur, texte, narration du MJ IA, scène d'ambiance ouverte après ce tour ou None, image demandée au directeur ?)
ROUNDS = [
    [("ana", "Elarion pousse la porte de la taverne du Flagon Rouillé.",
      "La porte grince et la chaleur de l'âtre enveloppe Elarion ; au comptoir, le tavernier relève la tête, méfiant, "
      "tandis que la salle se tait un instant.", "taverne", True),
     ("bob", "Borin s'assoit près du feu et commande une bière.",
      "Borin pose sa hache contre le banc ; le tavernier lui sert une chope mousseuse et murmure qu'on a vu des ombres "
      "rôder près des caves.", None, False)],
    [("ana", "Elarion demande au tavernier où mènent les caves.",
      "Le tavernier baisse la voix : les caves communiquent avec d'anciennes galeries, scellées depuis la dernière lune "
      "noire, et personne n'ose plus y descendre.", None, False),
     ("bob", "Borin se lève et réclame une lanterne pour descendre.",
      "Une lanterne passe de main en main ; la trappe s'ouvre sur un escalier humide et la lueur danse sur la pierre "
      "ancienne alors que les deux compagnons s'enfoncent dans le noir.", "caves", True)],
    [("ana", "Elarion murmure une formule de lumière.",
      "Une sphère pâle jaillit des doigts d'Elarion et révèle des fresques effacées ; au fond du couloir, quelque chose "
      "gratte contre la pierre.", None, False),
     ("bob", "Borin lève sa hache et avance devant.",
      "Borin avance, le souffle court ; la porte du fond cède dans un fracas et dévoile un autel où brille une "
      "lueur verdâtre : l'aventure ne fait que commencer.", None, False)],
]
PROMPTS = [{"prompt": "A candlelit medieval tavern, a wary innkeeper, warm firelight, dark fantasy", "style_id": "dark-fantasy"},
           {"prompt": "A damp stone cellar stairway lit by a lantern, ancient frescoes, dark fantasy", "style_id": "dark-fantasy"}]


class StubBoard:
    """STUB LOCAL (rpg-media indisponible) : imite la forme de `AmbianceBoard.open_scene`, ne produit aucun son ni fichier."""
    label = "STUB local (rpg_media non installé)"

    def __init__(self):
        self.scenes = {}

    def add_scene(self, scene_id, name, opening, sound):
        self.scenes[scene_id] = (name, opening, sound)

    async def open_scene(self, scene_id):
        name, opening, sound = self.scenes[scene_id]
        return {"scene": scene_id, "name": name, "sound_url": f"https://sons.example.org/pack/{sound}.ogg (stub)",
                "narration": {"job_id": "job/stub-" + scene_id, "status": "stub-queued", "chars": len(f"{name}. {opening}")}}


class RealBoard:
    """rpg-media réel (bibliothèque), fournisseur de voix FAKE : WAV synthétique, aucun appel externe, aucun son sous licence."""
    label = "rpg_media réel (fournisseur fake-speech)"

    def __init__(self, tmp, campaign, gm_sub):
        from rpg_media.config import Settings as MediaSettings
        from rpg_media.core.ambiance import AmbianceBoard, sound_presets_from_env
        from rpg_media.core.jobs import JobQueue
        from rpg_media.core.storage import AssetStore
        from rpg_media.providers.speech import FakeSpeechProvider
        self.campaign = campaign
        self.identity = {"sub": gm_sub, "token_use": "user", "campaigns": {campaign: "gm"},
                         "scope": ["media:read", "media:generate"]}

        async def membership(principal, ref):
            return principal["campaigns"].get(ref)

        self.store = AssetStore(MediaSettings(Path(tmp), "sqlite:///" + str(Path(tmp) / "media.sqlite")))
        self.queue = JobQueue(self.store, {"fake": FakeSpeechProvider()}, membership=membership)
        self.board = AmbianceBoard(sound_presets_from_env({
            "MEDIA_AMBIANCE_SOUND_BASE_URL": "https://sons.example.org/pack",  # chaîne de config, jamais appelée
            "MEDIA_AMBIANCE_SOUND_PRESETS": "taverne=taverne.ogg,caves=caves.ogg"}))

    def add_scene(self, scene_id, name, opening, sound):
        self.board.add_scene(scene_id, name, opening, visuals=("asset/a",), sound=sound)

    async def open_scene(self, scene_id):
        opened = await self.board.open_scene(self.queue, self.identity, scene_id, campaign_ref=self.campaign, provider="fake")
        await self.queue.run_one()
        job = self.queue.get(opened["narration"]["job_id"].removeprefix("job/"), self.identity)
        asset = self.store.get(job.asset_ids[0].removeprefix("asset/"), self.identity)
        size = len(self.store.blob_path(asset).read_bytes())
        opened["narration"] = {"job_id": job.id, "status": job.status, "asset": f"{asset.mime}, {size} octets, "
                                                                         f"fournisseur {asset.provider}"}
        return opened

    def close(self):
        self.store.close()


def wait_director(srv, seq, rounds):
    """Le directeur de scène tourne en tâche de fond après le tour : attend ses appels LLM (routeur+narrateur+1 ou 2)."""
    flat = [step for rnd in rounds for step in rnd]
    expected = sum(2 + (2 if step[4] else 1) for step in flat[:seq])
    deadline = time.monotonic() + 10
    while len(srv.provider.requests) < expected and time.monotonic() < deadline:
        time.sleep(0.05)
    time.sleep(0.3)  # laisse l'appel generate_image se terminer


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def parse_sse(text):
    out = []
    for block in text.strip().split("\n\n"):
        block = "\n".join(line for line in block.split("\n") if not line.startswith(":"))  # signe de vie
        if block.strip():
            fields = dict(line.split(": ", 1) for line in block.split("\n"))
            out.append({"event": fields["event"], "data": json.loads(fields["data"])})
    return out


def build_server(tmp, rounds):
    issuer = TestIssuer()
    jwks = issuer.write_jwks(Path(tmp) / "jwks.json")
    users = {name: "user/" + str(uuid.uuid4()) for name in ("mj", "ana", "bob")}
    world = World(CAMPAIGN)  # fiches du monde factice rattachées à la campagne « hub »
    pcs = {"ana": world.characters.add_pc(name="Elarion", hp=20), "bob": world.characters.add_pc(name="Borin", hp=30)}
    for who, ident in pcs.items():
        world.characters.sheets[ident]["owner_sub"] = users[who]
    handler = world.characters.handler

    def characters(tool, args, token):  # vue complète pour le propriétaire (ou le service), vue publique sinon
        sheet = world.characters.sheets.get(args.get("ident"), {})
        if token != "T" and unverified_claims(token).get("sub") != sheet.get("owner_sub"):
            return {"id": f"character/{args['ident']}", "name": sheet.get("name", "?")}
        return handler(tool, args, token)

    script, images = [], iter(PROMPTS)
    for r in rounds:
        for _, _, narration, _, image in r:
            script += [ROLEPLAY, narration] + ([GENERATE, next(images)] if image else [IGNORE])  # directeur : 1 décision par tour
    provider = FakeProvider(script)
    settings = Settings(provider="fake", env="dev", media_mode="images", media_min_turns=1, limits=Limits(
        max_tokens_per_turn=100_000, max_tokens_per_session=1_000_000, max_eur_per_turn=1.0, max_eur_per_session=10.0))
    membership = StaticMembership({(users["mj"], CAMPAIGN): "gm", (users["ana"], CAMPAIGN): "player",
                                   (users["bob"], CAMPAIGN): "player"})
    services = build_services(
        settings=settings, llm=LLMClient(provider, settings),
        backends={"rules": world.rules, "characters": CallableBackend(characters), "codex": world.codex, "media": world.media},
        tokens=StaticTokenProvider({a: "T" for a in ("rpg-rules", "rpg-characters", "rpg-codex", "rpg-media")}),
        membership=membership, engine=make_engine("sqlite://"), enable_planned=False,
        auth=Authenticator(make_jwks_cache(file=jwks, development=True), issuer=ISSUER))
    port = free_port()
    os.environ["GM_AGENTS_ALLOWED_HOSTS"] = f"127.0.0.1,127.0.0.1:{port}"
    server = uvicorn.Server(uvicorn.Config(create_app(services), host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    return SimpleServer(server, port, issuer, users, pcs, world, services, provider)


class SimpleServer:
    def __init__(self, server, port, issuer, users, pcs, world, services, provider):
        self.server, self.port, self.issuer, self.users, self.pcs, self.world, self.services, self.provider = (
            server, port, issuer, users, pcs, world, services, provider)
        self.base = f"http://127.0.0.1:{port}/api/v1"

    def headers(self, who, **extra):
        role = "gm" if who == "mj" else "player"
        token = self.issuer.mint(sub=self.users[who], campaigns={CAMPAIGN: role}, scope=("gm-agents:turn",))
        h = {"Authorization": f"Bearer {token}"}
        if who != "mj":  # jeton rpg-characters du même utilisateur : prouve que le PJ est bien le sien
            h["X-Characters-Token"] = self.issuer.mint(sub=self.users[who], aud="rpg-characters", scope=("characters:read",),
                                                       campaigns={CAMPAIGN: "player"})
        return h | extra


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--ambiance", choices=("auto", "real", "stub"), default="auto")
    ap.add_argument("--rounds", type=int, default=3, choices=(1, 2, 3), help="nombre de tours de table (défaut 3)")
    args = ap.parse_args()
    rounds = ROUNDS[:args.rounds]
    mode = args.ambiance
    if mode == "auto":
        try:
            import rpg_media  # noqa: F401
            mode = "real"
        except ImportError:
            mode = "stub"
    tmp = tempfile.mkdtemp(prefix="demo-mj-ia-")
    logging.disable(logging.CRITICAL)  # journaux JSON du service (stderr) coupés : la sortie reste lisible
    srv = build_server(tmp, rounds)
    board = RealBoard(tmp, CAMPAIGN, srv.users["mj"]) if mode == "real" else StubBoard()
    scenes = {"taverne": ("La taverne du Flagon Rouillé", rounds[0][0][2], "taverne"),
              "caves": ("Les caves oubliées", ROUNDS[1][1][2], "caves")}
    for sid, (name, opening, sound) in scenes.items():
        board.add_scene(sid, name, opening, sound)
    print(f"# Démo MJ IA — fournisseur LLM : fake | HTTP : http://127.0.0.1:{srv.port} | campagne : {CAMPAIGN}")
    print(f"# Ambiance : {board.label}")
    print("# (rpg-gm-agents ne déclenche pas l'ambiance : c'est ce script qui appelle open_scene)\n")
    http = httpx.Client(timeout=30)
    created = http.post(f"{srv.base}/sessions", headers=srv.headers("mj"), json={
        "campaign_ref": CAMPAIGN, "universe_ref": UNIVERSE, "edition_id": EDITION, "lang": "fr",
        "character_refs": [f"characters:character/{srv.pcs['ana']}", f"characters:character/{srv.pcs['bob']}"]})
    created.raise_for_status()
    session = created.json()["id"]
    print(f"POST /sessions -> {created.status_code} session={session} PJ={['Elarion (ana)', 'Borin (bob)']}\n")
    names = {"ana": "Elarion", "bob": "Borin"}
    narrations, seq = [], 0
    for number, rnd in enumerate(rounds, 1):
        print(f"=== TOUR {number} ===")
        for who, text, expected, scene, _ in rnd:
            seq += 1
            r = http.post(f"{srv.base}/sessions/{session}/turns", headers=srv.headers(who), json={
                "actor": {"character_ref": f"characters:character/{srv.pcs[who]}", "name": names[who]}, "text": text,
                "mode": "ai_gm", "operation_id": str(uuid.uuid4())})
            frames = parse_sse(r.text)
            kinds = [f["event"] for f in frames]
            narration = next((f["data"]["text"] for f in frames if f["event"] == "narration"), "")
            print(f"[joueur {who} / {names[who]}] {text}")
            print(f"  POST /turns -> {r.status_code}, événements : {', '.join(kinds)}")
            print(f"  MJ IA : {narration or json.dumps(frames[-1]['data'], ensure_ascii=False)[:300]}")
            assert r.status_code == 200 and kinds[-1] == "turn.completed", r.text[:300]
            wait_director(srv, seq, rounds)
            if scene:
                opened = asyncio.run(board.open_scene(scene))
                print(f"  AMBIANCE open_scene({scene!r}) : {json.dumps(opened, ensure_ascii=False)}")
            narrations.append(narration)
        print()
    done = http.get(f"{srv.base}/sessions/{session}/turns", headers=srv.headers("mj")).json()["items"]
    print(f"Historique (GET /turns, vue MJ) : {len(done)} tours, statuts = {sorted({t['status'] for t in done})}")
    images = [c for c in srv.world.media.calls if c["tool"] == "generate_image"]
    print(f"Visuels demandés au media factice par le directeur de scène : {len(images)} appel(s) generate_image")
    for c in images:
        print("  prompt :", c["arguments"]["body"]["image"]["prompt"])
    expected_turns = 2 * len(rounds)
    assert len(done) == expected_turns and {t["status"] for t in done} == {"completed"}, done
    if hasattr(board, "close"):
        board.close()
    print(f"\nOK : {expected_turns} actions de 2 joueurs sur {len(rounds)} tours, LLM fake, ambiance = {board.label}.")


if __name__ == "__main__":
    main()

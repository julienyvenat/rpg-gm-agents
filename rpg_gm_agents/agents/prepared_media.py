"""Médias des éléments préparés (CDC « Préparation du scénario en amont », lot 2 : PS-2, PS-4, PS-6).

Une fois les textes d'une scène prêts, chaque élément reçoit son fichier de rpg-media, sans action du créateur :
narration et répliques des PNJ en voix, image de la scène, ambiance cherchée dans une banque de sons (avec source,
licence et attribution). Les textes d'attente restent du texte en v1.

Le suivi tient dans le champ `media` de l'élément du codex (vue MJ seulement) :
`{"input": <empreinte de la demande>, "job": "job/…"}` tant que le job tourne, puis `"assets": ["media:asset/…"]`, ou
`"error": <code>`. Une demande dont l'empreinte n'a pas changé n'est jamais renvoyée ; un texte, un prompt, une requête
ou une voix qui change refait le seul média touché. Un élément corrigé à la main n'est jamais touché (PS-6).
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

# Champs d'un élément tels que le codex les accepte en écriture (PreparedElementIn).
FIELDS = ("kind", "key", "position", "npc_id", "text", "data", "media", "origin", "license", "status", "error_code",
          "source_hash")
# Codes d'un job qui méritent une nouvelle tentative à un passage suivant ; tout autre échec rend l'élément « à revoir ».
TRANSIENT = {"hub_unavailable", "worker_interrupted", "provider_rate_limited", "rate_limited", "upstream_unavailable",
             "upstream_timeout", "upstream_not_configured",
             "cancelled"}  # génération anticipée annulée, devenue improbable : redemandée quand elle redevient utile
# Ton de la scène (pupitre d'ambiance) -> mots de style de la musique générée (MG-7) et requête de repli dans les banques.
AMBIANCE_STYLE = {"calme": "calm, peaceful", "tension": "tense, suspenseful", "mystere": "mysterious, atmospheric",
                  "victoire": "triumphant, heroic", "repos": "restful, gentle", "taverne": "lively tavern, folk"}
AMBIANCE_QUERY = {"calme": "calm ambience", "tension": "tense suspense ambience", "mystere": "mystery ambience",
                  "victoire": "triumphant fanfare", "repos": "peaceful night camp", "taverne": "tavern"}
SCENE_IMAGE = (1536, 1024)  # format « scene » de rpg-media
BATTLEMAP = (1024, 16)  # format « battlemap » de rpg-media (carré) et cases par côté


def element_in(element: dict[str, Any]) -> dict[str, Any]:
    out = {name: element.get(name) for name in FIELDS}
    out["data"] = out["data"] or {}
    out["origin"] = out["origin"] if out["origin"] in ("generated", "sound_bank") else "generated"
    return out


def _text(element: dict[str, Any], lang: str) -> tuple[str, str] | None:
    text = element.get("text") or {}
    for code in (lang, "fr", "en"):
        value = text.get(code)
        if isinstance(value, str) and value.strip():
            return value.strip(), code
    return None


def npc_voice(npc_id: str, voices: tuple[str, ...]) -> str | None:
    """Voix stable d'un PNJ parmi celles de l'opérateur : la même d'une scène et d'une préparation à l'autre."""
    if not voices:
        return None
    return voices[int(hashlib.sha256(npc_id.encode()).hexdigest(), 16) % len(voices)]


def confirmed_voice(identity: dict[str, Any] | None) -> dict[str, Any] | None:
    """Voix que la table utilisera pour un PNJ (CDC Identité des PNJ) : la sienne confirmée, sinon celle de son type."""
    voice = ((identity or {}).get("effective") or {}).get("voice") or {}
    if isinstance(voice.get("asset_ref"), str) and isinstance(voice.get("transcript"), str) and voice["transcript"]:
        return voice
    return None


def request_for(element: dict[str, Any], universe_ref: str, lang: str, settings,
                identities: dict[str, Any] | None = None, subject_ref: str | None = None) -> tuple[str, dict[str, Any]] | None:
    """(outil, corps) de la demande de média d'un élément, ou None s'il n'en a pas (ou pas encore de texte).
    `identities` : blocs identité des PNJ de la scène ; une réplique d'un PNJ à la voix confirmée est enregistrée par
    clonage de cette voix (CDC Identité des PNJ, lot 3), sinon avec une voix de l'opérateur. `subject_ref` : la scène
    préparée (`codex:scene/…`), dont media applique la précision de style à l'image de la scène (direction artistique,
    lot 3) ; pas à la carte de combat d'une rencontre."""
    kind, data = element["kind"], element.get("data") or {}
    if kind in ("narration", "npc_line"):
        found = _text(element, lang)
        if found is None:
            return None
        voice = confirmed_voice((identities or {}).get(element.get("npc_id") or "")) if kind == "npc_line" else None
        if voice is not None:
            speech = {"text": found[0], "lang": found[1], "format": settings.preparer_speech_format,
                      "reference_asset_id": voice["asset_ref"].removeprefix("media:"), "reference_text": voice["transcript"]}
            return "prepare_speech", {"speech": speech, "provider": settings.identity_speech_provider,
                                      "universe_ref": universe_ref}
        voice = (settings.preparer_narrator_voice if kind == "narration"
                 else npc_voice(element.get("npc_id") or "", settings.preparer_npc_voices) or settings.preparer_narrator_voice)
        speech = {"text": found[0], "lang": found[1], "format": settings.preparer_speech_format}
        if voice:
            speech["voice_id"] = voice
        return "prepare_speech", {"speech": speech, "provider": settings.preparer_speech_provider, "universe_ref": universe_ref}
    if kind == "image" and isinstance(data.get("prompt"), str) and data["prompt"].strip() and (
            element.get("key") or "").startswith("encounter/"):
        # Carte de combat d'une rencontre (Accès rapide aux tables, lot 5) : carrée, grille tracée par rpg-media.
        size, cells = BATTLEMAP
        image = {"type": "battlemap", "prompt": data["prompt"].strip(), "width": size, "height": size,
                 "lang": data.get("prompt_lang") if data.get("prompt_lang") in ("fr", "en") else "en",
                 "grid": {"columns": cells, "rows": cells, "cell_size_px": size // cells}}
        return "prepare_image", {"image": image, "provider": settings.preparer_image_provider, "universe_ref": universe_ref}
    if kind == "image" and isinstance(data.get("prompt"), str) and data["prompt"].strip():
        width, height = SCENE_IMAGE
        image = {"type": "scene", "prompt": data["prompt"].strip(), "width": width, "height": height, "lang": "en"}
        body = {"image": image, "provider": settings.preparer_image_provider, "universe_ref": universe_ref}
        return "prepare_image", {**body, "subject_ref": subject_ref} if subject_ref else body
    if kind == "music" and isinstance(data.get("query"), str) and data["query"].strip():
        sound = {"query": data["query"].strip()[:200], "lang": lang if lang in ("fr", "en") else "en"}
        return "prepare_sound", {"sound": sound, "provider": settings.preparer_sound_provider, "universe_ref": universe_ref}
    return None


def music_request(element: dict[str, Any], universe: dict[str, Any], lang: str, scene_id: str | None) -> dict[str, Any] | None:
    """Demande d'un morceau sur mesure pour `request_universe_music` du codex (CDC Musique générée, MG-2, MG-7 ; docs/music.md
    du codex), ou None si l'élément n'a ni humeur ni requête à décrire. La partie « son » de la direction artistique
    n'existe pas encore : le style vient du ton de la scène et du monde de l'univers (nom et début de description)."""
    data = element.get("data") or {}
    lang = lang if lang in ("fr", "en") else "en"
    description = next((data[k].strip() for k in ("mood", "query") if isinstance(data.get(k), str) and data[k].strip()), None)
    if description is None:
        return None
    name = universe.get("name")
    name = (name.get(lang) or name.get("fr")) if isinstance(name, dict) else name
    world = [text.strip()[:120] for text in (name, universe.get("description")) if isinstance(text, str) and text.strip()]
    style = ", ".join(([AMBIANCE_STYLE[data["ambiance"]]] if data.get("ambiance") in AMBIANCE_STYLE else []) + world)
    return {"description": description[:500], **({"style": style[:500]} if style else {}),
            **({"scene_id": scene_id} if scene_id else {}), "versions": 3}


def library_track(music: dict[str, Any] | None, scene_id: str | None) -> dict[str, Any] | None:
    """Morceau de la bibliothèque de l'univers pour cette scène : gardé, sinon à écouter ; jamais un rejeté, ni une
    chanson (lot 5) : elle se choisit au pupitre, où la table applique les lignes des joueurs."""
    tracks = [t for t in (music or {}).get("items") or [] if t.get("scene_id") == scene_id and t.get("asset_ref")
              and t.get("status") in ("kept", "to_review") and not t.get("song")]
    return min(tracks, key=lambda t: t["status"] != "kept", default=None)


def bank_fallback(element: dict[str, Any], universe_ref: str, lang: str, settings) -> tuple[str, dict[str, Any]] | None:
    """Repli quand la génération n'est pas possible : le morceau le plus proche de la bibliothèque libre, cherché par le
    ton de la scène plutôt que par la requête précise (None sans ton)."""
    query = AMBIANCE_QUERY.get(str((element.get("data") or {}).get("ambiance")))
    if query is None:
        return None
    sound = {"query": query, "lang": lang if lang in ("fr", "en") else "en"}
    return "prepare_sound", {"sound": sound, "provider": settings.preparer_sound_provider, "universe_ref": universe_ref}


def digest(tool: str, body: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps([tool, body], sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def safe_code(value: Any) -> str:
    code = re.sub(r"[^a-z0-9_]", "_", str(value or "media_failed").lower())[:100]
    return code or "media_failed"


def uuid_of(ref: str, prefix: str) -> str:
    return ref.removeprefix("media:").removeprefix(prefix)


def license_from(asset: dict[str, Any], lang: str) -> dict[str, Any] | None:
    """Licence d'un son de banque, telle que le codex la garde (PS-4) ; None si la provenance est incomplète."""
    provenance = asset.get("provenance") or {}
    attribution = provenance.get("attribution") or {}
    text = attribution.get(lang) or attribution.get("en") or attribution.get("fr")
    source, licence = provenance.get("source"), provenance.get("license")
    if not all(isinstance(value, str) and value for value in (source, licence, text)):
        return None
    url = provenance.get("source_ref")
    out = {"source": source[:300], "license": licence[:200], "attribution": text[:500]}
    if isinstance(url, str) and url.startswith("https://"):
        out["url"] = url[:500]
    return out

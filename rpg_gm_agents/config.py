"""Configuration par variables d'environnement (aucun secret par défaut, aucun log de la config)."""
from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass, field
from typing import Mapping

from rpg_gm_agents.errors import ConfigError

ROLES = ("router", "arbiter", "narrator", "director", "architect", "translator", "preparer", "memory", "safety")
# Rôles sans modèle propre : reprennent celui d'un autre rôle (MODEL_TRANSLATOR / MODEL_PREPARER facultatifs, sinon
# MODEL_ARCHITECT ; MODEL_MEMORY facultatif, sinon MODEL_NARRATOR ; MODEL_SAFETY facultatif, sinon MODEL_ROUTER :
# petit modèle oui/non des garde-fous de table).
FALLBACK_ROLES = {"translator": "architect", "preparer": "architect", "memory": "narrator", "safety": "router"}
# "none" : aucun fournisseur du serveur (production, FIP-3) ; seules les parties des membres appellent un modèle.
PROVIDERS = ("openrouter", "openai", "gemini", "anthropic", "fake", "none")
KEYED_PROVIDERS = ("openrouter", "openai", "gemini", "anthropic")
KEY_URLS = {"openrouter": "https://openrouter.ai/keys", "openai": "https://platform.openai.com/api-keys",
            "gemini": "https://aistudio.google.com/apikey", "anthropic": "https://platform.claude.com/settings/keys"}
ANTHROPIC_EFFORTS = ("low", "medium", "high", "xhigh", "max")
# default : paramètre absent (réflexion adaptative des modèles 5.5) ; between_tools : réflexion seulement entre deux outils
# (Sonnet 5.5) ; disabled : modèles qui l'acceptent encore.
ANTHROPIC_THINKING = ("default", "adaptive", "between_tools", "disabled")


def key_missing_message(provider: str) -> str:
    """Message guidé (jamais de valeur de clé) : quoi définir et où l'obtenir."""
    var = f"{provider.upper()}_API_KEY"
    where = f" (clé à créer sur {KEY_URLS[provider]})" if provider in KEY_URLS else ""
    return (f"{var} is not set: define the {var} environment variable with your {provider} API key{where}, "
            f"then restart. To try the service without a key, use LLM_PROVIDER=fake with GM_AGENTS_ENV=dev.")


def key_rejected_message(provider: str, status: int) -> str:
    """Message guidé pour un refus 401 du fournisseur (jamais la clé ni le corps de la réponse)."""
    var = f"{provider.upper()}_API_KEY"
    where = f" ; vérifiez ou recréez la clé sur {KEY_URLS[provider]}" if provider in KEY_URLS else ""
    return (f"LLM provider refused the request (HTTP {status}): the API key was rejected. Check that {var} holds a "
            f"valid, active key for LLM_PROVIDER={provider} (no extra space or quote, not revoked, billing/quota enabled)"
            f"{where}, then restart.")


@dataclass(frozen=True)
class Price:
    """Tarif par million de jetons, dans l'unité de LLM_PRICES (EUR par défaut, voir LLM_COST_CURRENCY).

    Cache des prompts : sans tarif propre, lecture et écriture valent l'entrée. Le fournisseur Claude applique à défaut
    les multiplicateurs standard de Claude API (`with_claude_cache_defaults`) ; un tarif fixé dans LLM_PRICES l'emporte.
    """

    input: float
    output: float
    cache_read: float | None = None
    cache_write: float | None = None

    @property
    def read(self) -> float:
        return self.cache_read if self.cache_read is not None else self.input

    @property
    def write(self) -> float:
        return self.cache_write if self.cache_write is not None else self.input

    def with_claude_cache_defaults(self) -> "Price":
        """Lecture 0,1 fois et écriture (5 min) 1,25 fois l'entrée, sauf tarif fixé dans LLM_PRICES."""
        return Price(self.input, self.output, self.input * 0.1 if self.cache_read is None else self.cache_read,
                     self.input * 1.25 if self.cache_write is None else self.cache_write)

    @property
    def free(self) -> bool:
        return self.input == self.output == self.read == self.write == 0

    @property
    def worst_input(self) -> float:
        return max(self.input, self.read, self.write)


@dataclass(frozen=True)
class Limits:
    # Voir docs/budget.md. Un tour d'action réel (routeur, arbitre en 6 à 10 appels, narrateur) pèse ~24 000 jetons
    # (mesure e2e : 177 830 jetons sur 10 tours) ; le plafond en EUR est le garde-fou principal, les jetons un filet.
    max_tokens_per_turn: int = 60_000  # ~2,5 x un tour d'action : borne une boucle d'outils qui s'emballe
    max_tokens_per_session: int = 1_500_000  # ~60 tours d'action (une séance de plusieurs dizaines de tours)
    max_eur_per_turn: float = 0.10
    max_eur_per_session: float = 1.00


@dataclass(frozen=True)
class Settings:
    provider: str = "fake"
    models: Mapping[str, str] = field(default_factory=dict)
    api_keys: Mapping[str, str] = field(default_factory=dict, repr=False)
    prices: Mapping[str, Price] = field(default_factory=dict)
    limits: Limits = field(default_factory=Limits)
    env: str = "dev"
    timeout_s: float = 60.0
    # Messages d'erreur guidés, lot 1 (ME-11) : pendant un tour, un appel sans réponse après `waiting_s` est signalé
    # (« Le narrateur reprend son souffle… ») ; après `silence_s`, le fournisseur est muet : nouvel essai, puis relève.
    # Deux maillons muets (essai compris) passent la main en moins de 2 × 2 × 25 s, sous le délai d'un tour de la table
    # (120 s par défaut, TABLE_AGENT_TURN_TIMEOUT_S).
    waiting_s: float = 10.0
    silence_s: float = 25.0
    base_urls: Mapping[str, str] = field(default_factory=dict)
    free_only: bool = False
    model_choices: tuple[tuple[str, str], ...] = ()  # administrator-reviewed tools + JSON compatible free models

    def validate_model_choices(self) -> None:
        if not self.model_choices:
            return
        if (not self.free_only or self.provider != 'openrouter' or
                self.base_urls.get('openrouter', 'https://openrouter.ai/api/v1').rstrip('/') != 'https://openrouter.ai/api/v1'):
            raise ConfigError('Model choices require official OpenRouter', reason='bad_model_choices')
        seen = set()
        for model, label in self.model_choices:
            if (not isinstance(model, str) or not re.fullmatch(r'[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+:free', model) or len(model) > 160
                    or not isinstance(label, str) or not label.strip() or len(label) > 100
                    or model in seen or not getattr(self.prices.get(model), 'free', False)):
                raise ConfigError('Choices require distinct free models with explicit zero prices', reason='bad_model_choices')
            seen.add(model)
    media_mode: str = "off"  # off | images | images+speech : la génération de médias coûte, elle est désactivée par défaut
    media_min_turns: int = 3  # au plus une image tous les N tours
    media_max_per_session: int = 20
    media_watch_delays: tuple[float, ...] = (2.0, 5.0, 10.0, 20.0, 30.0)  # suivi d'un job media (~67 s au total) ; () = désactivé
    media_image_provider: str = "openrouter-image"
    media_speech_provider: str = "openrouter-speech"
    media_voice_id: str = "alloy"
    architect_max_tokens: int = 14_000  # plafond d'une génération d'univers (tokens, entrée + sortie)
    architect_max_eur: float = 0.60
    architect_max_running_per_user: int = 2
    architect_max_per_day_per_campaign: int = 20
    architect_max_per_day_per_user: int = 30
    architect_max_edits: int = 30
    # portraits des prêts-à-jouer à la publication : un get_job après chaque délai (tentatives bornées), durée totale bornée ;
    # () = aucun portrait demandé. Un portrait manquant ne fait jamais échouer la publication.
    architect_portrait_delays: tuple[float, ...] = (2.0, 3.0, 5.0, 5.0, 10.0, 10.0)
    architect_portrait_timeout: float = 45.0
    translator_max_tokens: int = 120_000  # plafond d'un passage de l'agent traducteur (toutes règles du passage)
    translator_max_eur: float = 0.50
    preparer_max_tokens: int = 200_000  # plafond d'un passage de l'agent de préparation (toutes scènes du passage)
    preparer_max_eur: float = 1.00
    # Médias de la préparation (lot 2) : voix, image et ambiance de banque demandées à rpg-media (scope media:prepare).
    preparer_media: bool = False
    preparer_lang: str = "fr"  # langue des textes préparés (`prepare --lang` par défaut), partagée par toutes les campagnes
    preparer_image_provider: str = "openrouter-image"
    preparer_speech_provider: str = "default"  # Piper quand l'opérateur de media l'a configuré
    preparer_speech_format: str = "wav"  # Piper ne produit que du WAV
    preparer_sound_provider: str = "default"  # banques de sons de media (catalogue, puis Freesound)
    preparer_narrator_voice: str | None = None  # None : voix par défaut de media
    preparer_npc_voices: tuple[str, ...] = ()  # voix réparties de façon stable entre les PNJ ; () : celle du narrateur
    # Identité des PNJ (CDC Identité des PNJ, lot 3) : candidats proposés par volet ; « default » = serveur GPU local de
    # media, puis son repli gratuit (images) ou générique (voix clonée).
    identity_candidates: int = 3
    identity_image_provider: str = "default"
    # Extrait de musique de la planche de référence (direction artistique, lot 2) : `default` = PC de calcul local de media.
    art_board_music_provider: str = "default"
    identity_speech_provider: str = "default"
    memory_max_tokens: int = 60_000  # plafond d'un passage de l'IA de mémoire de campagne (un lot de transcription)
    memory_max_eur: float = 0.30
    memory_batch_chars: int = 6_000  # relevé pendant la partie dès que ce volume de transcription attend (0 : fin de scène/séance seulement)
    memory_sweep_s: float = 120.0  # boucle du service : fins de séance du hub et rattrapages (0 : désactivée)
    # Fournisseur Claude direct (CDC Claude API) : effort, réflexion, traitement par lots (banc d'évaluation seulement).
    anthropic_effort: str = "low"
    anthropic_thinking: str = "default"
    anthropic_batch: bool = False
    # Suivi des coûts (CDC Claude API, lot 2) : libellé du test en cours, budget mensuel du crédit Claude API, unité.
    cost_run: str = "service"
    monthly_budget: float = 100.0
    cost_currency: str = "EUR"
    # Plafonds du crédit Claude API (lot 3, CA-5 à CA-7) : au-delà, bascule sur le faux fournisseur réactif.
    run_budget: float | None = None  # par lancement ; None : 10 si un rôle utilise Sonnet, sinon 2 (voir run_cap)
    daily_budget: float = 20.0  # par jour UTC, tous lancements confondus
    auth_sheet_ttl_s: float = 0.0  # cache opt-in des champs d'autorité de la fiche PJ (0 = désactivé, défaut : chaque garde relit la fiche)

    def run_cap(self) -> float:
        """Plafond d'un lancement : LLM_RUN_BUDGET, sinon 10 $ pour une recette Sonnet (CA-6) et 2 $ pour Haiku (CA-5)."""
        if self.run_budget is not None:
            return self.run_budget
        return 10.0 if any("sonnet" in m for m in self.models.values()) else 2.0

    def model_for(self, role: str) -> str:
        if role not in ROLES:
            raise ConfigError(f"Unknown role: {role}", reason="unknown_role")
        model = self.models.get(role) or self.models.get(FALLBACK_ROLES.get(role, ""))
        if not model:
            if self.provider in ("fake", "none"):
                return self.provider
            raise ConfigError(f"MODEL_{role.upper()} is not set", reason="model_not_configured")
        return model

    def validate_free_only(self) -> None:
        if not self.free_only:
            return
        if self.provider != 'openrouter' or self.base_urls.get('openrouter', 'https://openrouter.ai/api/v1').rstrip('/') != 'https://openrouter.ai/api/v1':
            raise ConfigError('Free-only mode requires OpenRouter', reason='free_only_provider')
        if self.media_mode != 'off':
            raise ConfigError('Free-only text delivery requires media off', reason='free_only_media')
        for role in ROLES:
            model = self.model_for(role)
            if not (model.endswith(':free') or model == 'openrouter/free'):
                raise ConfigError('Free-only mode refuses a paid model', reason='free_only_model')
            if not getattr(self.prices.get(model), 'free', False):
                raise ConfigError('Free-only mode requires explicit zero prices', reason='free_only_price')

    def api_key(self) -> str:
        key = self.api_keys.get(self.provider, "")
        if not key:
            raise ConfigError(key_missing_message(self.provider), reason="api_key_missing")
        return key

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "Settings":
        e = os.environ if environ is None else environ
        provider = e.get("LLM_PROVIDER", "fake").strip().lower()
        if provider not in PROVIDERS:
            raise ConfigError(f"LLM_PROVIDER must be one of {', '.join(PROVIDERS)}", reason="bad_provider")
        env = e.get("GM_AGENTS_ENV", "dev").strip().lower()
        if env not in ("dev", "production"):
            raise ConfigError("GM_AGENTS_ENV must be dev or production", reason="bad_env")
        # CA-16 : la clé Claude API est celle du crédit de test ; hors préprod (posée par le compose d'après
        # RPG_IMAGE_TAG), la production refuse de démarrer si elle la trouve, même inutilisée.
        if (env == "production" and e.get("ANTHROPIC_API_KEY", "").strip()
                and e.get("GM_AGENTS_DEPLOYMENT", "").strip().lower() != "preprod"):
            raise ConfigError("ANTHROPIC_API_KEY is the Claude API test credit, reserved for preprod and tests: remove "
                              "it from the production environment, then restart.",
                              reason="claude_test_key_in_production")
        if env == "production" and provider == "fake":
            raise ConfigError("The fake provider is forbidden in production", reason="fake_in_production")
        # FIP-3 (CDC Fournisseurs d'IA en production) : la plateforme ne fournit aucune IA en production ; seules les clés
        # des membres servent (docs/member-providers.md). La préprod garde le fournisseur du serveur (clés de test).
        if (env == "production" and provider != "none"
                and e.get("GM_AGENTS_DEPLOYMENT", "").strip().lower() != "preprod"):
            raise ConfigError("No server AI provider in production: set LLM_PROVIDER=none (members' keys only), then "
                              "restart.", reason="server_provider_in_production")
        prices: dict[str, Price] = {}
        raw = e.get("LLM_PRICES", "").strip()
        if raw:
            try:
                for model, p in json.loads(raw).items():
                    cache = {k: float(p[k]) for k in ("cache_read", "cache_write") if p.get(k) is not None}
                    prices[model] = Price(float(p["input"]), float(p["output"]), **cache)
                    if any(not math.isfinite(v) or v < 0 for v in (prices[model].input, prices[model].output, *cache.values())):
                        raise ValueError()
            except (ValueError, KeyError, TypeError, AttributeError):
                raise ConfigError("LLM_PRICES must be JSON {model: {input, output, cache_read?, cache_write?}}",
                                  reason="bad_prices") from None
        try:
            limits = Limits(
                max_tokens_per_turn=int(e.get("MAX_TOKENS_PER_TURN", Limits.max_tokens_per_turn)),
                max_tokens_per_session=int(e.get("MAX_TOKENS_PER_SESSION", Limits.max_tokens_per_session)),
                max_eur_per_turn=float(e.get("MAX_COST_EUR_PER_TURN", Limits.max_eur_per_turn)),
                max_eur_per_session=float(e.get("MAX_COST_EUR_PER_SESSION", Limits.max_eur_per_session)),
            )
        except ValueError:
            raise ConfigError("Invalid budget limit", reason="bad_limits") from None
        if min(limits.max_tokens_per_turn, limits.max_tokens_per_session) <= 0 or \
                min(limits.max_eur_per_turn, limits.max_eur_per_session) <= 0:
            raise ConfigError("Budget limits must be positive", reason="bad_limits")
        media = e.get("GM_AGENTS_MEDIA", "off").strip().lower()
        if media not in ("off", "images", "images+speech"):
            raise ConfigError("GM_AGENTS_MEDIA must be off, images or images+speech", reason="bad_media_mode")
        try:
            media_min, media_max = int(e.get("GM_AGENTS_MEDIA_MIN_TURNS", "3")), int(e.get("GM_AGENTS_MEDIA_MAX", "20"))
        except ValueError:
            raise ConfigError("Invalid media limit", reason="bad_limits") from None
        if media_min < 1 or media_max < 0:
            raise ConfigError("Invalid media limit", reason="bad_limits")
        raw_delays = e.get("GM_AGENTS_MEDIA_WATCH_DELAYS", "2,5,10,20,30").strip()
        try:
            watch = tuple(float(x) for x in raw_delays.split(",") if x.strip()) if raw_delays.lower() != "off" else ()
        except ValueError:
            raise ConfigError("Invalid media watch delays", reason="bad_limits") from None
        if len(watch) > 12 or any(not 0 <= d <= 300 for d in watch):
            raise ConfigError("Invalid media watch delays", reason="bad_limits")
        try:
            arch = (int(e.get("GM_AGENTS_ARCHITECT_MAX_TOKENS", "14000")), float(e.get("GM_AGENTS_ARCHITECT_MAX_EUR", "0.60")))
        except ValueError:
            raise ConfigError("Invalid architect limit", reason="bad_limits") from None
        if arch[0] < 1000 or arch[1] <= 0:
            raise ConfigError("Invalid architect limit", reason="bad_limits")
        try:
            trans = (int(e.get("GM_AGENTS_TRANSLATOR_MAX_TOKENS", "120000")), float(e.get("GM_AGENTS_TRANSLATOR_MAX_EUR", "0.50")))
        except ValueError:
            raise ConfigError("Invalid translator limit", reason="bad_limits") from None
        if trans[0] < 1000 or trans[1] <= 0:
            raise ConfigError("Invalid translator limit", reason="bad_limits")
        try:
            prep = (int(e.get("GM_AGENTS_PREPARER_MAX_TOKENS", "200000")), float(e.get("GM_AGENTS_PREPARER_MAX_EUR", "1.00")))
        except ValueError:
            raise ConfigError("Invalid preparer limit", reason="bad_limits") from None
        if prep[0] < 1000 or prep[1] <= 0:
            raise ConfigError("Invalid preparer limit", reason="bad_limits")
        prep_media = e.get("GM_AGENTS_PREPARER_MEDIA", "off").strip().lower()
        prep_format = e.get("GM_AGENTS_PREPARER_SPEECH_FORMAT", "wav").strip().lower()
        if prep_media not in ("on", "off") or prep_format not in ("wav", "mp3"):
            raise ConfigError("GM_AGENTS_PREPARER_MEDIA must be on or off, the speech format wav or mp3",
                              reason="bad_preparer_media")
        npc_voices = tuple(v.strip() for v in e.get("GM_AGENTS_PREPARER_NPC_VOICES", "").split(",") if v.strip())
        prep_lang = e.get("GM_AGENTS_PREPARER_LANG", "fr").strip().lower()
        try:
            candidates = int(e.get("GM_AGENTS_IDENTITY_CANDIDATES", "3"))
        except ValueError:
            raise ConfigError("Invalid identity candidates", reason="bad_identity_candidates") from None
        if not 1 <= candidates <= 5:
            raise ConfigError("GM_AGENTS_IDENTITY_CANDIDATES must be 1 to 5", reason="bad_identity_candidates")
        if prep_lang not in ("fr", "en"):
            raise ConfigError("GM_AGENTS_PREPARER_LANG must be fr or en", reason="bad_preparer_lang")
        try:
            mem = (int(e.get("GM_AGENTS_MEMORY_MAX_TOKENS", "60000")), float(e.get("GM_AGENTS_MEMORY_MAX_EUR", "0.30")),
                   int(e.get("GM_AGENTS_MEMORY_BATCH_CHARS", "6000")), float(e.get("GM_AGENTS_MEMORY_SWEEP_S", "120")))
        except ValueError:
            raise ConfigError("Invalid memory limit", reason="bad_limits") from None
        if (mem[0] < 1000 or mem[1] <= 0 or not (mem[2] == 0 or 1000 <= mem[2] <= 100_000)
                or not (mem[3] == 0 or 10 <= mem[3] <= 3600)):
            raise ConfigError("Invalid memory limit", reason="bad_limits")
        try:
            sheet_ttl = float(e.get("GM_AGENTS_AUTH_SHEET_TTL_S", "0"))
        except ValueError:
            raise ConfigError("Invalid authority cache TTL", reason="bad_limits") from None
        if not 0 <= sheet_ttl <= 60:
            raise ConfigError("Invalid authority cache TTL", reason="bad_limits")
        free = e.get('GM_AGENTS_FREE_ONLY', 'false').strip().lower()
        if free not in ('true', 'false'):
            raise ConfigError('GM_AGENTS_FREE_ONLY must be true or false', reason='bad_free_only')
        try:
            raw_choices = json.loads(e.get('GM_AGENTS_MODEL_CHOICES', '[]'))
            if not isinstance(raw_choices, list) or len(raw_choices) > 30:
                raise ValueError()
            choices = []
            for item in raw_choices:
                if not isinstance(item, dict) or set(item) != {'id', 'label'}:
                    raise ValueError()
                choices.append((item['id'], item['label']))
        except (ValueError, TypeError, KeyError):
            raise ConfigError('GM_AGENTS_MODEL_CHOICES must be a list of {id,label}', reason='bad_model_choices') from None
        effort = e.get("ANTHROPIC_EFFORT", "low").strip().lower()
        thinking = e.get("ANTHROPIC_THINKING", "default").strip().lower()
        batch = e.get("ANTHROPIC_BATCH", "off").strip().lower()
        if effort not in ANTHROPIC_EFFORTS or thinking not in ANTHROPIC_THINKING or batch not in ("on", "off"):
            raise ConfigError(f"ANTHROPIC_EFFORT must be one of {', '.join(ANTHROPIC_EFFORTS)}, ANTHROPIC_THINKING one of "
                              f"{', '.join(ANTHROPIC_THINKING)}, ANTHROPIC_BATCH on or off", reason="bad_anthropic_options")
        cost_run = e.get("LLM_COST_RUN", "service").strip()[:120] or "service"
        currency = e.get("LLM_COST_CURRENCY", "").strip()[:8] or ("USD" if provider == "anthropic" else "EUR")
        def amount(var: str, default: str | None) -> float | None:
            raw = e.get(var, default)
            if raw is None:
                return None
            try:
                value = float(raw)
            except ValueError:
                raise ConfigError(f"Invalid {var}", reason="bad_limits") from None
            if not math.isfinite(value) or value <= 0:
                raise ConfigError(f"Invalid {var}", reason="bad_limits")
            return value
        budget = amount("LLM_MONTHLY_BUDGET", "100")
        run_budget, daily_budget = amount("LLM_RUN_BUDGET", None), amount("LLM_DAILY_BUDGET", "20")
        settings = cls(
            anthropic_effort=effort, anthropic_thinking=thinking, anthropic_batch=batch == "on",
            cost_run=cost_run, monthly_budget=budget, cost_currency=currency, run_budget=run_budget,
            daily_budget=daily_budget,
            model_choices=tuple(choices),
            free_only=free == 'true',
            auth_sheet_ttl_s=sheet_ttl, architect_max_tokens=arch[0], architect_max_eur=arch[1],
            translator_max_tokens=trans[0], translator_max_eur=trans[1],
            preparer_max_tokens=prep[0], preparer_max_eur=prep[1],
            preparer_media=prep_media == "on", preparer_speech_format=prep_format, preparer_npc_voices=npc_voices,
            preparer_lang=prep_lang,
            preparer_image_provider=e.get("GM_AGENTS_PREPARER_IMAGE_PROVIDER", "openrouter-image"),
            preparer_speech_provider=e.get("GM_AGENTS_PREPARER_SPEECH_PROVIDER", "default"),
            preparer_sound_provider=e.get("GM_AGENTS_PREPARER_SOUND_PROVIDER", "default"),
            preparer_narrator_voice=e.get("GM_AGENTS_PREPARER_NARRATOR_VOICE") or None,
            identity_candidates=candidates,
            identity_image_provider=e.get("GM_AGENTS_IDENTITY_IMAGE_PROVIDER", "default"),
            art_board_music_provider=e.get("GM_AGENTS_ART_BOARD_MUSIC_PROVIDER", "default"),
            identity_speech_provider=e.get("GM_AGENTS_IDENTITY_SPEECH_PROVIDER", "default"),
            memory_max_tokens=mem[0], memory_max_eur=mem[1], memory_batch_chars=mem[2], memory_sweep_s=mem[3],
            media_watch_delays=watch,
            media_mode=media, media_min_turns=media_min, media_max_per_session=media_max,
            media_image_provider=e.get("MEDIA_IMAGE_PROVIDER", "openrouter-image"),
            media_speech_provider=e.get("MEDIA_SPEECH_PROVIDER", "openrouter-speech"),
            media_voice_id=e.get("MEDIA_VOICE_ID", "alloy"),
            provider=provider,
            models={r: e[f"MODEL_{r.upper()}"].strip() for r in ROLES if e.get(f"MODEL_{r.upper()}", "").strip()},
            api_keys={p: e[f"{p.upper()}_API_KEY"] for p in KEYED_PROVIDERS if e.get(f"{p.upper()}_API_KEY")},
            prices=prices, limits=limits, env=env,
            timeout_s=float(e.get("LLM_TIMEOUT_S", "60")),
            waiting_s=float(e.get("LLM_WAITING_S", "10")), silence_s=float(e.get("LLM_SILENCE_S", "25")),
            base_urls={p: e[f"{p.upper()}_BASE_URL"] for p in KEYED_PROVIDERS if e.get(f"{p.upper()}_BASE_URL")},
        )
        settings.validate_free_only()
        settings.validate_model_choices()
        return settings

"""Lancé avec le Python du venv de rpg-media : `rpg-media serve`, mais avec l'appartenance hub en HTTP loopback.

HubMembership de rpg-media refuse toute origine non https, même en développement (contrairement à characters, codex et
hub ; de même son JWKS : on passe par MEDIA_JWKS_FILE) : sans ce raccord on ne pourrait pas le brancher sur un hub local.
Tout le reste est le vrai `create_app`, et la vérification d'appartenance interroge bien le vrai hub
(GET /api/v1/identity/check).
"""
import os
import sys

import uvicorn
from rpg_media.api.app import create_app
from rpg_media.core.membership import HubMembership
from rpg_media.core.observability import LOG_CONFIG

membership = HubMembership("https://hub.invalid", os.environ["MEDIA_HUB_TOKEN_FILE"])
membership.origin = os.environ["MEDIA_HUB_ORIGIN"]
uvicorn.run(create_app(membership=membership), host="127.0.0.1", port=int(sys.argv[1]), log_config=LOG_CONFIG,
            access_log=False)

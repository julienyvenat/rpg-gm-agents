"""Lancé avec le Python du venv de rpg-media : `rpg-media serve`, mais avec l'appartenance hub branchée sur le hub local.

Depuis sa migration vers rpg-kit, HubMembership de rpg-media accepte une origine HTTP loopback seulement avec
`development=True` (paramètre du constructeur, non exposé par la configuration de `create_app`) : ce raccord le pose.
Le jeton (MEDIA_HUB_TOKEN_FILE) est lu par rpg_kit.secrets : son dossier doit être en 0700 (world_hub.py le crée ainsi).
Tout le reste est le vrai `create_app`, et la vérification d'appartenance interroge bien le vrai hub
(GET /api/v1/identity/check).
"""
import os
import sys

import uvicorn
from rpg_media.api.app import create_app
from rpg_media.core.membership import HubMembership
from rpg_media.core.observability import LOG_CONFIG

membership = HubMembership(os.environ["MEDIA_HUB_ORIGIN"], os.environ["MEDIA_HUB_TOKEN_FILE"], development=True)
uvicorn.run(create_app(membership=membership), host="127.0.0.1", port=int(sys.argv[1]), log_config=LOG_CONFIG,
            access_log=False)

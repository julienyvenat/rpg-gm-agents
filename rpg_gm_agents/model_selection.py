"""Campaign model preferences: server-approved free catalogue, immutable per-turn snapshots."""
from __future__ import annotations

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

from rpg_gm_agents.config import ROLES, Settings
from rpg_gm_agents.db import CampaignModelChoice
from rpg_gm_agents.errors import Conflict, ValidationFailed


def validate_selection(settings: Settings, model_id: str) -> None:
    settings.validate_model_choices()
    if model_id not in dict(settings.model_choices):
        raise ValidationFailed('Model is not available in the server catalogue', reason='model_unavailable')


def resolve_models(db: Session, settings: Settings, campaign_ref: str) -> tuple[dict[str, str], int]:
    choice = db.get(CampaignModelChoice, campaign_ref)
    if choice and choice.model_id is not None:
        validate_selection(settings, choice.model_id)
        return {role: choice.model_id for role in ROLES}, choice.version
    return {role: settings.model_for(role) for role in ROLES}, choice.version if choice else 0


def choice_output(db: Session, settings: Settings, campaign_ref: str) -> dict:
    choice = db.get(CampaignModelChoice, campaign_ref)
    # Keep a withdrawn preference visible so the GM can deliberately reset it; never silently substitute.
    selected = choice.model_id if choice else None
    return {'campaign_ref': campaign_ref, 'model_id': selected,
            'effective_model_id': selected or settings.model_for('narrator'),
            'choices': [{'id': key, 'label': label} for key, label in settings.model_choices],
            'version': choice.version if choice else 0, 'server_default': selected is None}


def set_choice(engine, settings: Settings, campaign_ref: str, model_id: str | None, expected_version: int) -> dict:
    if model_id is not None:
        validate_selection(settings, model_id)
    try:
        with Session(engine) as db:
            if expected_version == 0:
                db.add(CampaignModelChoice(campaign_ref=campaign_ref, model_id=model_id, version=1))
                db.flush()
            else:
                changed = db.execute(update(CampaignModelChoice).where(
                    CampaignModelChoice.campaign_ref == campaign_ref,
                    CampaignModelChoice.version == expected_version).values(
                        model_id=model_id, version=expected_version + 1)).rowcount
                if changed != 1:
                    raise Conflict('Model preference changed; reload before saving', reason='model_version_conflict')
            db.commit()
            return choice_output(db, settings, campaign_ref)
    except IntegrityError:
        raise Conflict('Model preference changed; reload before saving', reason='model_version_conflict') from None

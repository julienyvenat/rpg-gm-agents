"""Mode démo du faux fournisseur (CDC Parcours jusqu'à la première séance, lot 4 ; PRS-7, exception à FIP-4).

La partie de démo du hub se joue sans clé : ses appels de modèle vont au faux fournisseur réactif, en production comme
ailleurs. Seul le hub dit qu'une campagne est une démo (`demo: true` du contexte de séance, lu avec le jeton machine) ;
gm-agents la retient ici pour les appels qui jouent hors d'un tour (mémoire de campagne, médias). Le drapeau n'est
jamais retiré : une campagne de démo le reste."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlmodel import Field, Session, SQLModel


class DemoCampaign(SQLModel, table=True):
    __tablename__ = 'demo_campaign'
    campaign_ref: str = Field(primary_key=True)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


def remember(engine, context) -> None:
    """Contexte du hub d'une partie liée à la table : la retient si le hub la dit démo (seul `true` compte)."""
    if context.get('demo') is not True:
        return
    with Session(engine) as db:
        if db.get(DemoCampaign, context['campaign_ref']) is None:
            db.add(DemoCampaign(campaign_ref=context['campaign_ref']))
            db.commit()


def is_demo(engine, campaign_ref) -> bool:
    with Session(engine) as db:
        return db.get(DemoCampaign, campaign_ref) is not None

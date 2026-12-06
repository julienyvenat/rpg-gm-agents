# Étape 1 : construction de la roue (aucun outil de build dans l'image finale)
FROM python:3.10-slim AS builder
ENV PIP_NO_CACHE_DIR=1
WORKDIR /build
COPY pyproject.toml README.md ./
COPY rpg_gm_agents ./rpg_gm_agents
RUN python -m pip wheel --wheel-dir /wheels .

# Étape 2 : exécution, utilisateur non root
FROM python:3.10-slim AS runtime
ARG RPG_UID=10001
ARG RPG_GID=10001
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    GM_AGENTS_DATABASE_URL=sqlite:////var/gm-agents/gm-agents.sqlite
COPY --from=builder /wheels /wheels
# rpg-kit : roue vendue épinglée par sha256, installée par son chemin exact (jamais résolue par son nom).
COPY vendor/rpg_kit-0.1.1-py3-none-any.whl /vendor/
RUN echo "1cba45d139ae7a4abb571dd66b20755260de1303f5260f0f0e3c799684e835b1  /vendor/rpg_kit-0.1.1-py3-none-any.whl" | sha256sum -c - \
    && python -m pip install --no-index --find-links=/wheels rpg-gm-agents \
    && python -m pip install --no-index --no-deps --force-reinstall /vendor/rpg_kit-0.1.1-py3-none-any.whl \
    && rm -rf /wheels /vendor \
    && groupadd --gid ${RPG_GID} rpg \
    && useradd --create-home --uid ${RPG_UID} --gid ${RPG_GID} rpg \
    && mkdir -p /var/gm-agents && chown rpg:rpg /var/gm-agents
WORKDIR /app
USER rpg
EXPOSE 8000
VOLUME ["/var/gm-agents"]
# Commit déployé, rendu par /healthz (`version`) ; posé par rpg-platform scripts/platform.sh
ARG RPG_VERSION=
ENV RPG_VERSION=$RPG_VERSION
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4)"]
CMD ["rpg-gm-agents", "serve", "--host", "0.0.0.0", "--port", "8000"]

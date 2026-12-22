FROM mirror.gcr.io/library/python:3.11-slim@sha256:d53230baf257e695b3d3096b8bfe47bb24ebde171eb74b9d3c5164cf017849cf

ARG ALK_REPO=https://github.com/future-agi/agent-learning-kit.git
ARG ALK_COMMIT=29608515d1297b808255f1a68eb950ba4272f143

RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Minimal pinned Linux binary wheels required to import fi.alk.harness.hosted_authoring_entrypoint
# and run its real credential loader + ModelRoute forwarder.
RUN pip install --no-cache-dir --only-binary=:all: \
    aiohttp==3.14.5 \
    click==8.5.1 \
    cryptography==51.0.1 \
    httpx==0.29.0 \
    jinja2==3.1.6 \
    jmespath==1.1.0 \
    jsonschema==4.26.0 \
    langchain-core==1.9.6 \
    opentelemetry-api==1.46.2 \
    opentelemetry-sdk==1.46.2 \
    packaging==26.4 \
    pydantic==2.14.4 \
    pyyaml==6.0.5 \
    requests==2.34.2 \
    rich==15.0.0

RUN git init -q /opt/agent-learning-kit \
    && git -C /opt/agent-learning-kit fetch --depth 1 "${ALK_REPO}" "${ALK_COMMIT}" \
    && git -C /opt/agent-learning-kit checkout -q FETCH_HEAD \
    && test "$(git -C /opt/agent-learning-kit rev-parse HEAD)" = "${ALK_COMMIT}" \
    && rm -rf /opt/agent-learning-kit/.git \
    && python -c "import pathlib, site; pathlib.Path(site.getsitepackages()[0], 'agent_learning_kit.pth').write_text('/opt/agent-learning-kit/src\n')" \
    && python -I -c "import fi.alk.harness.hosted_authoring_entrypoint as h; assert hasattr(h, 'configure_authoring_credentials') and hasattr(h, 'start_model_route')"

WORKDIR /srv
COPY worker.py server.py /srv/

EXPOSE 8080
CMD ["python", "/srv/server.py"]

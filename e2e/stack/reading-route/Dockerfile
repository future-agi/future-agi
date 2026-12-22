FROM mirror.gcr.io/library/python:3.11-slim

ARG ALK_REPO=https://github.com/future-agi/agent-learning-kit.git
ARG ALK_COMMIT=c76c155fdd1a38b1292f75cd7a78a196e0900b19

RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Minimal runtime wheels required to import fi.alk.harness.hosted_authoring_entrypoint
# and run its real credential loader + ModelRoute forwarder.
RUN pip install --no-cache-dir --only-binary=:all: \
    aiohttp \
    click \
    cryptography \
    httpx \
    jinja2 \
    jmespath \
    jsonschema \
    langchain-core \
    opentelemetry-api \
    pydantic \
    pyyaml \
    requests \
    rich

RUN git init -q /opt/agent-learning-kit \
    && git -C /opt/agent-learning-kit fetch --depth 1 "${ALK_REPO}" "${ALK_COMMIT}" \
    && git -C /opt/agent-learning-kit checkout -q FETCH_HEAD \
    && test "$(git -C /opt/agent-learning-kit rev-parse HEAD)" = "${ALK_COMMIT}" \
    && rm -rf /opt/agent-learning-kit/.git \
    && python -c "import pathlib, site; pathlib.Path(site.getsitepackages()[0], 'agent_learning_kit.pth').write_text('/opt/agent-learning-kit/src\n')" \
    && python -c "import fi.alk.harness.hosted_authoring_entrypoint as h; assert hasattr(h, 'configure_authoring_credentials') and hasattr(h, 'start_model_route')"

WORKDIR /srv
COPY worker.py server.py /srv/

EXPOSE 8080
CMD ["python", "/srv/server.py"]

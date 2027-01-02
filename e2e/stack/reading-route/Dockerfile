FROM mirror.gcr.io/library/python:3.11-slim@sha256:d53230baf257e695b3d3096b8bfe47bb24ebde171eb74b9d3c5164cf017849cf

ARG ALK_REPO=https://github.com/future-agi/agent-learning-kit.git
# Pinned to the merged agent-learning-kit dev commit for the direct gateway route.
ARG ALK_COMMIT=82fe960b8d22ca2feb9a6cd2f515df40382962a3

RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin appuser

# Hash-verified Linux binary wheels locked to agent-learning-kit/uv.lock
# for importing fi.alk.harness.hosted_authoring_entrypoint + ModelRoute.
COPY requirements.lock.txt /tmp/requirements.lock.txt
RUN pip install --no-cache-dir --only-binary=:all: --no-deps --require-hashes -r /tmp/requirements.lock.txt \
    && rm /tmp/requirements.lock.txt

RUN git init -q /opt/agent-learning-kit \
    && git -C /opt/agent-learning-kit fetch --depth 1 "${ALK_REPO}" "${ALK_COMMIT}" \
    && git -C /opt/agent-learning-kit checkout -q FETCH_HEAD \
    && test "$(git -C /opt/agent-learning-kit rev-parse HEAD)" = "${ALK_COMMIT}" \
    && rm -rf /opt/agent-learning-kit/.git \
    && python -c "import pathlib, site; pathlib.Path(site.getsitepackages()[0], 'agent_learning_kit.pth').write_text('/opt/agent-learning-kit/src\n')"

WORKDIR /srv
COPY worker.py server.py /srv/

USER appuser
RUN python -I -c "import fi.alk.harness.hosted_authoring_entrypoint as h, fi.alk.harness.model_route as m; assert hasattr(h, 'configure_authoring_credentials') and hasattr(h, 'start_model_route') and hasattr(m, 'ModelRoute')"

EXPOSE 8080
CMD ["python", "/srv/server.py"]

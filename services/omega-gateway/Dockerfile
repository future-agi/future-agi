# Pinned by the multi-arch index digest: node 22.23.3 on Alpine, as read from registry-1.docker.io.
# Moving the tag never changes this image. Bump the digest deliberately, from a fresh read of the
# registry's index for the new version, and re-run the gateway's tests.
FROM node:22-alpine@sha256:2dcba0c1231f6aeb65339ab6c76a46f4c1e5f697de5a48243abdcbf50edbc498

WORKDIR /app
COPY package.json ./
COPY src ./src
# A checkout made under a strict umask has files only their owner can read.
RUN chmod -R a+rX /app
# No route list ships in the image: the Console route manifest is loaded from EE at runtime and
# the route policy is a deployment file (OMEGA_GATEWAY_ROUTE_POLICY_FILE); see README.md.

ENV NODE_ENV=production
USER node
EXPOSE 8080 8081
# SIGTERM drains (open streams end cleanly, in-flight work gets OMEGA_GATEWAY_DRAIN_MS); set the
# pod's terminationGracePeriodSeconds above that. A private CA for the HTTPS hops to EE and the
# session exchange is trusted through NODE_EXTRA_CA_CERTS (the Helm chart sets it); the image holds none.
STOPSIGNAL SIGTERM
CMD ["node", "src/server.mjs"]

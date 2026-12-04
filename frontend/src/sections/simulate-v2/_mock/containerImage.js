import { credentialCheck, factCheck } from "../agents/connect/preflight";
import { isSecretRef } from "./secretRefs";
import { privateRegistryOf, registryHostOf } from "./worldImage";

/*
  An agent from the customer's own container image. The sandbox pulls the
  image, starts it, waits for the health check, then reads its tools like it
  reads a repository. Nothing in the prototype calls a registry: what the
  sample image listens on is fixed here, and a port or path that differs from
  it fails the way a real probe would. ?container=pull | start | size shows
  the three failures that can't be told from what was typed.
*/

/** The image the form starts with, and what the sandbox finds inside it. */
export const SAMPLE_IMAGE = "ghcr.io/acme/returns-agent:1.4.2";
export const SAMPLE_FACTS = {
  port: "8080",
  entrypoint: "python -m returns_agent.serve",
  health: "/healthz",
  sizeMb: 612,
};
/** Health paths the sample answers 200 on. */
export const HEALTHY_PATHS = ["/healthz", "/health"];
/** What the sandbox will pull, and how long it waits for the container. */
export const MAX_IMAGE_GB = 5;
export const READY_WAIT_S = 30;

export const containerKnobOf = (search) => {
  const s =
    search ?? (typeof window === "undefined" ? "" : window.location.search);
  const v = new URLSearchParams(s).get("container");
  return ["pull", "start", "size"].includes(v) ? v : null;
};

/** "registry/name:tag" or "@sha256:…" — what a registry can resolve. */
export const isImageRef = (s) =>
  /^[a-z0-9.-]+(:\d+)?(\/[\w.-]+)+(:[\w.-]+|@sha256:[a-f0-9]{64})$/i.test(
    String(s || "").trim(),
  );

/** "returns-agent" — what the agent and environment are named after. */
export const nameOfImage = (ref) =>
  String(ref || "")
    .trim()
    .split("@")[0]
    .split("/")
    .pop()
    .split(":")[0];

/** "ghcr.io/acme/returns-agent:1.4.2" → "returns-agent:1.4.2" */
export const shortImageRef = (ref) =>
  String(ref || "")
    .trim()
    .split("@")[0]
    .split("/")
    .slice(-1)[0] + (String(ref).includes("@sha256:") ? "@sha256" : "");

/** A GPU or CUDA base is past the size we pull — said by name, as the demo has no registry. */
const isHeavy = (ref) => /cuda|gpu|nvidia|torch/i.test(String(ref || ""));

/**
 * The preflight for an image, in the order the sandbox does it. It stops at
 * the first thing that fails — what comes after never ran — and says which
 * step the log should stop at (`failAt`).
 *   → { checks, failAt }
 */
export const containerChecks = ({
  ref,
  credentialRef,
  port,
  health,
  knob = containerKnobOf(),
}) => {
  const image = String(ref || "").trim();
  const checks = [];
  let failAt = null;
  const stop = (id, check) => {
    checks.push(check);
    if (!check.ok && !failAt) failAt = id;
    return !check.ok;
  };

  if (
    stop(
      "ref",
      factCheck({
        id: "ref",
        label: "Image reference",
        ok: isImageRef(image),
        okText: image.includes("@sha256:")
          ? "Pinned by digest."
          : "A tag can move: we pin the digest it resolves to when we pull.",
        failText:
          "Use registry/name:tag or registry/name@sha256:… — for example ghcr.io/acme/returns-agent:1.4.2.",
      }),
    )
  )
    return { checks, failAt };

  const registry = privateRegistryOf(image);
  const host = registry ? registryHostOf(registry) : image.split("/")[0];
  if (registry) {
    const cred = credentialCheck({
      id: "registry",
      label: "Registry access",
      ref: credentialRef,
      provider: host,
    });
    if (
      stop(
        "pull",
        cred.state === "missing"
          ? {
              ...cred,
              detail: `${host} is private. Add a read-only credential as a reference, like vault://acme/registry/pull.`,
            }
          : cred,
      )
    )
      return { checks, failAt };
  } else if (credentialRef && !isSecretRef(credentialRef)) {
    stop("pull", {
      id: "registry",
      label: "Registry access",
      ok: false,
      state: "failed",
      detail:
        "Use a reference into your secret manager, not the credential itself.",
    });
    return { checks, failAt };
  }

  if (
    stop(
      "pull",
      factCheck({
        id: "pull",
        label: "Pull the image",
        ok: knob !== "pull",
        okText: isHeavy(image)
          ? `Reached ${host} · 14.2 GB`
          : `Pulled from ${host} · ${SAMPLE_FACTS.sizeMb} MB`,
        failText: `${host} has no ${image.split("/").slice(1).join("/")} — check the name and the tag.`,
      }),
    )
  )
    return { checks, failAt };

  if (
    stop(
      "size",
      factCheck({
        id: "size",
        label: "Image size",
        ok: knob !== "size" && !isHeavy(image),
        okText: `${SAMPLE_FACTS.sizeMb} MB · the limit is ${MAX_IMAGE_GB} GB`,
        failText: `14.2 GB — the limit is ${MAX_IMAGE_GB} GB. Use a slimmer base image, or build from the code instead.`,
      }),
    )
  )
    return { checks, failAt };

  if (
    stop(
      "start",
      factCheck({
        id: "start",
        label: "Start the container",
        ok: knob !== "start",
        okText: "Running — it didn't exit.",
        failText:
          "It exited with code 1 before it was ready. Open the log for what it printed.",
      }),
    )
  )
    return { checks, failAt };

  const p = String(port || "").trim();
  const portOk = /^\d{2,5}$/.test(p) && Number(p) > 0 && Number(p) < 65536;
  if (
    stop(
      "port",
      factCheck({
        id: "port",
        label: "Port",
        ok: portOk && p === SAMPLE_FACTS.port,
        okText: `Answers on :${p}`,
        failText: portOk
          ? `Nothing answered on :${p} in ${READY_WAIT_S} s. The image listens on :${SAMPLE_FACTS.port} — set the port to that.`
          : "A port is a number from 1 to 65535.",
      }),
    )
  )
    return { checks, failAt };

  const path = String(health || "").trim() || "/";
  stop(
    "health",
    factCheck({
      id: "health",
      label: "Health check",
      ok: HEALTHY_PATHS.includes(path),
      okText: `GET ${path} → 200 in 38 ms`,
      failText: `GET ${path} → 404. The check needs a 2xx — try ${HEALTHY_PATHS[0]}.`,
    }),
  );
  return { checks, failAt };
};

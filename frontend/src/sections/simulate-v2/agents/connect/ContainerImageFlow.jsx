import PropTypes from "prop-types";
import { useState } from "react";
import { Stack } from "@mui/material";
import { envValuesSourceOf } from "../../_mock/envValues";
import {
  SAMPLE_FACTS,
  SAMPLE_IMAGE,
  containerChecks,
  isImageRef,
  nameOfImage,
  shortImageRef,
} from "../../_mock/containerImage";
import { isSecretRef } from "../../_mock/secretRefs";
import { privateRegistryOf } from "../../_mock/worldImage";
import { Field } from "../../environments/StartEnvironment";
import ConnectSteps from "./ConnectSteps";
import EnvironmentValues from "./EnvironmentValues";
import SecretRefField from "./SecretRefField";
import { HintLine } from "./replicationBits";
import { useConnectSubmitLabel } from "./connectSubmit";
import {
  credentialCheck,
  egressCheck,
  parseEgress,
  usePreflight,
} from "./preflight";

const STEPS = ["Connect"];

/**
 * An agent packaged as a container image. Our sandbox pulls it, starts it,
 * waits for its health check, then reads its tools the way it reads a
 * repository. The registry credential is a reference into the team's secret
 * manager, never the secret. Fixes come back as a patch to apply.
 */
export default function ContainerImageFlow({ title, onSave }) {
  const submitLabel = useConnectSubmitLabel();
  const [image, setImage] = useState("");
  const [credentialRef, setCredentialRef] = useState("");
  const [port, setPort] = useState(SAMPLE_FACTS.port);
  const [health, setHealth] = useState(SAMPLE_FACTS.health);
  const [entrypoint, setEntrypoint] = useState("");
  const [name, setName] = useState("");
  const [envValues, setEnvValues] = useState([]);
  const [credFiles, setCredFiles] = useState([]);
  const [egressText, setEgressText] = useState("");
  const egress = parseEgress(egressText);
  const ref = image.trim();
  const ready = isImageRef(ref);
  const registry = privateRegistryOf(ref);
  const probe = containerChecks({ ref, credentialRef, port, health });
  const imageDef = {
    ref,
    port: port.trim(),
    health: health.trim(),
    entrypoint: entrypoint.trim(),
  };
  const preflight = usePreflight(
    [
      ...probe.checks,
      ...envValues
        .filter((v) => v.secret)
        .map((v) =>
          credentialCheck({ id: `env:${v.name}`, label: v.name, ref: v.ref }),
        ),
      ...(egress.length ? [egressCheck(egress)] : []),
    ],
    [ref, credentialRef, port, health, entrypoint, envValues, egressText],
  );

  const next = {
    label: submitLabel,
    icon: "solar:link-circle-linear",
    disabled: !ready,
    hint: "Add the image",
    onClick: () =>
      onSave({
        kind: "upload",
        entry: shortImageRef(ref),
        value: ref,
        image: {
          ...imageDef,
          ...(isSecretRef(credentialRef) && {
            credentialRef: credentialRef.trim(),
          }),
        },
        ...envValuesSourceOf({ values: envValues, files: credFiles }),
        ...(egress.length && { allowedEgressDomains: egress }),
        /* Pulled and started in the hosted sandbox — nothing to reach. */
        runtime: { endpoint: "", location: "hosted" },
        runLocation: "hosted",
        name: name.trim() || nameOfImage(ref),
        versionNote: `Image ${shortImageRef(ref)}.`,
      }),
  };

  return (
    <ConnectSteps
      agentName={name}
      title={title}
      subtitle="An image from your registry, pulled and started in our sandbox for every run. Fixes come back as a patch to apply."
      steps={STEPS}
      active={0}
      next={next}
      preflight={{
        state: preflight,
        logAgent: ready
          ? {
              definition: { kind: "upload", image: imageDef },
              values: { folderName: nameOfImage(ref) },
            }
          : null,
        logFailAt: probe.failAt || null,
        canRun: ready,
        blockedReason: !ready
          ? "Add the image — then preflight pulls it, starts it and checks its credentials."
          : null,
      }}
    >
      <Stack spacing={1.75}>
        <Field
          label="Image"
          required
          mono
          placeholder={SAMPLE_IMAGE}
          value={image}
          onChange={setImage}
          helper={
            <HintLine hint="A tag can move, so we pin the digest when we pull. Every run starts from that exact image.">
              registry/name:tag or registry/name@sha256:…
            </HintLine>
          }
        />
        <SecretRefField
          label={
            registry
              ? "Registry credential"
              : "Registry credential (private images)"
          }
          required={!!registry}
          value={credentialRef}
          onChange={setCredentialRef}
          placeholder="vault://acme/registry/pull"
          helper="Read-only pull access, as a reference into your secret manager."
        />
        <Stack direction="row" spacing={1.5}>
          <Field label="Port" mono value={port} onChange={setPort} fullWidth />
          <Field
            label="Health check path"
            mono
            value={health}
            onChange={setHealth}
            fullWidth
          />
        </Stack>
        <Field
          label="Entrypoint (optional)"
          mono
          placeholder="Use the image's own"
          value={entrypoint}
          onChange={setEntrypoint}
          helper="Overrides the image's CMD. The container has 30 s to answer the health check."
        />
        {ready && (
          <EnvironmentValues
            values={envValues}
            onValues={setEnvValues}
            files={credFiles}
            onFiles={setCredFiles}
            egress={egressText}
            onEgress={setEgressText}
          />
        )}
        {ready && (
          <Field
            label="Name"
            placeholder="Optional — e.g. Returns line agent"
            value={name}
            onChange={setName}
          />
        )}
      </Stack>
    </ConnectSteps>
  );
}

ContainerImageFlow.propTypes = {
  title: PropTypes.string,
  onSave: PropTypes.func.isRequired,
};

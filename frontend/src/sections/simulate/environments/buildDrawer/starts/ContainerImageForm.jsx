import PropTypes from "prop-types";
import { useEffect, useState } from "react";
import { useImageWorldToResume } from "src/api/simulate-environments/imageWorlds";
import ImageWorldForm from "./containerImage/ImageWorldForm";
import {
  clearActiveWorldId,
  readActiveWorldId,
} from "./containerImage/activeImageWorld";
import { knownRuntime } from "./containerImage/imageWorldFormSchema";

/**
 * Flow for building a hosted environment from a digest-pinned container image:
 * 1. Inspect the image in an isolated sandbox (staged progress + refusal states)
 * 2-5. Review Tables, Tools, Personal data (with per-column PII action),
 *      Relationships, and "What we didn't read"
 * 6. Build environment -> opens the live EnvironmentWorkspace (proves, seals, and
 *    authors starter scenarios in E2B).
 */
export default function ContainerImageForm({
  item,
  onBusyChange,
  initialWorldName,
  initialRuntime,
}) {
  const presetName = initialWorldName ?? item?.initialWorldName ?? "";
  const presetRuntime = initialRuntime ?? item?.initialRuntime;
  const [resumeId] = useState(() => (presetName ? null : readActiveWorldId()));
  const { data: resumed, isPending, isError } = useImageWorldToResume(resumeId);

  const nothingToResume = isError || resumed?.status === "published";
  useEffect(() => {
    if (nothingToResume) clearActiveWorldId();
  }, [nothingToResume]);

  // Every field is off until the read answers, so starting the form over with it loses no typing.
  return (
    <ImageWorldForm
      key={resumed ? "resumed" : "new"}
      initialWorld={resumed ?? null}
      initialValues={{
        imageRef: resumed?.image_ref || "",
        runtime: knownRuntime(resumed ? resumed.runtime : presetRuntime),
        worldName: resumed ? resumed.name || "" : presetName,
      }}
      resuming={Boolean(resumeId) && isPending}
      onBusyChange={onBusyChange}
    />
  );
}

ContainerImageForm.propTypes = {
  item: PropTypes.object,
  onBusyChange: PropTypes.func,
  initialWorldName: PropTypes.string,
  initialRuntime: PropTypes.string,
};

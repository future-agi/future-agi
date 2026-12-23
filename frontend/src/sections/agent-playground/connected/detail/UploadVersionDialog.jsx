import PropTypes from "prop-types";
import React, { useState } from "react";
import { useSnackbar } from "notistack";
import { Alert, Stack, Typography } from "@mui/material";
import ModalWrapper from "src/components/ModalWrapper/ModalWrapper";
import { useChangeVersion } from "src/api/agents/agentDetail";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import FolderUploadField from "src/sections/agent-playground/connect/FolderUploadField";

const isUnchanged = (data) =>
  Boolean(data?.up_to_date || data?.created === false);

const versionLabel = (version) =>
  version?.version_name_display ||
  (version?.version_number != null
    ? `v${version.version_number}`
    : "the current version");

/**
 * A new version of an uploaded agent from a folder: the folder is uploaded as
 * one archive, then the version is made from it and read. The same archive
 * again makes no version.
 */
export default function UploadVersionDialog({ agent, open, onClose, onMade }) {
  const { enqueueSnackbar } = useSnackbar();
  const change = useChangeVersion(agent.id);
  const [folder, setFolder] = useState(null);
  const [uploading, setUploading] = useState(false);
  const [archiveId, setArchiveId] = useState(null);
  const [unchangedLabel, setUnchangedLabel] = useState(null);
  const next = `v${(agent.versionCount || 0) + 1}`;

  const submit = () => {
    setUnchangedLabel(null);
    change.mutate(
      { kind: "upload", archive_artifact_id: archiveId },
      {
        onSuccess: (data) => {
          const label = versionLabel(data?.version);
          if (isUnchanged(data)) {
            setUnchangedLabel(label);
            return;
          }
          onClose();
          if (data?.version?.id) onMade?.(data.version.id);
          enqueueSnackbar(
            `${label} created from the upload; it is being read`,
            { variant: "success" },
          );
        },
        onError: (e) => enqueueSnackbar(errorMessage(e), { variant: "error" }),
      },
    );
  };

  const busy = uploading || change.isPending;
  return (
    <ModalWrapper
      open={open}
      onClose={onClose}
      isLoading={busy}
      title={`Add version ${next}`}
      actionBtnTitle={`Save as ${next}`}
      cancelBtnTitle={unchangedLabel ? "Close" : "Cancel"}
      isValid={!!archiveId && !unchangedLabel}
      onSubmit={submit}
      modalWidth="560px"
    >
      <Stack spacing={1.5}>
        <Typography sx={{ typography: "s2_1", color: "text.secondary" }}>
          Choose the folder with the new code. It is read once, like the first,
          and saves an agent version only; environments following production
          test it on their next run.
        </Typography>
        <FolderUploadField
          folder={folder}
          onUploaded={(uploaded) => {
            setFolder(uploaded);
            setArchiveId(uploaded.sourceId);
            setUnchangedLabel(null);
          }}
          onUploading={(on) => {
            setUploading(on);
            if (on) {
              setArchiveId(null);
              setUnchangedLabel(null);
            }
          }}
          disabled={change.isPending}
          testId="upload-version-dropzone"
        />
        {unchangedLabel && (
          <Alert severity="info" data-testid="upload-version-unchanged">
            {`No code changes detected; ${unchangedLabel} already has this code, so no new version was created. Choose a different folder or ZIP to save ${next}.`}
          </Alert>
        )}
      </Stack>
    </ModalWrapper>
  );
}

UploadVersionDialog.propTypes = {
  agent: PropTypes.object.isRequired,
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  onMade: PropTypes.func,
};

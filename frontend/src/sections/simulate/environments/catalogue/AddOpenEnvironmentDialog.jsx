import PropTypes from "prop-types";
import { useEffect, useState } from "react";
import { Box, Stack, TextField, Typography } from "@mui/material";
import ModalWrapper from "src/components/ModalWrapper/ModalWrapper";
import { useAddCatalogueOpenEnvironment } from "src/api/harness/releases";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { T12 } from "../buildDrawer/drawerStyles";
import { validateOpenEnvironmentLink } from "./catalogueParams";

/**
 * Dialog to add an external open environment link (OpenReward or GitHub only).
 * Validates strictly on the client before calling POST (sending raw trimmed URL
 * without WHATWG normalization) and displays 1-line errors via TextField helperText.
 */
export default function AddOpenEnvironmentDialog({ open, onClose, onAdded }) {
  const [url, setUrl] = useState("");
  const [error, setError] = useState("");
  const addMutation = useAddCatalogueOpenEnvironment();

  useEffect(() => {
    if (!open) {
      setUrl("");
      setError("");
    }
  }, [open]);

  const handleSubmit = async (event) => {
    if (event?.preventDefault) event.preventDefault();
    if (addMutation.isPending) return;
    const validation = validateOpenEnvironmentLink(url);
    if (!validation.ok) {
      setError(validation.reason);
      return;
    }
    setError("");
    try {
      const response = await addMutation.mutateAsync({
        url: validation.submitUrl,
      });
      setUrl("");
      setError("");
      onAdded?.(response.entry, response.created);
      onClose();
    } catch (requestError) {
      setError(errorMessage(requestError));
    }
  };

  return (
    <ModalWrapper
      open={open}
      onClose={onClose}
      title="Add open environment"
      subTitle="Paste an OpenReward (openreward.ai), GitHub (github.com), or Hugging Face (huggingface.co/datasets/... or huggingface.co/spaces/...) environment link."
      actionBtnTitle="Add link"
      isValid={Boolean(url.trim()) && !addMutation.isPending}
      isLoading={addMutation.isPending}
      onSubmit={handleSubmit}
    >
      <Box component="form" onSubmit={handleSubmit} noValidate>
        <Stack spacing={1.5}>
          <TextField
            id="open-environment-url"
            autoFocus
            fullWidth
            size="small"
            label="Environment URL"
            placeholder="https://openreward.ai/environments/..., https://github.com/owner/repo, or https://huggingface.co/datasets/owner/repo"
            value={url}
            disabled={addMutation.isPending}
            error={Boolean(error)}
            helperText={error || undefined}
            onChange={(event) => {
              setUrl(event.target.value);
              if (error) setError("");
            }}
          />
          <Typography sx={{ ...T12, color: "text.secondary" }}>
            Added links open as Discovered · Unsupported and cannot run until an
            adapter is verified.
          </Typography>
        </Stack>
      </Box>
    </ModalWrapper>
  );
}

AddOpenEnvironmentDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  onAdded: PropTypes.func,
};

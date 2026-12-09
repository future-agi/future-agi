import PropTypes from "prop-types";
import { useRef } from "react";
import { Button, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { useUploadSecretFile } from "src/api/simulate-environments/environments";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { OUTLINED_BTN_SX, T12 } from "../drawerStyles";

const MONO = "ui-monospace, SFMono-Regular, Menlo, monospace";

export default function CredentialFileInput({ row, file, onFile, disabled }) {
  const inputRef = useRef(null);
  const upload = useUploadSecretFile({ gcTime: 0 });
  const pick = (event) => {
    const [picked] = event.target.files || [];
    event.target.value = "";
    if (!picked) return;
    upload.mutate({ file: picked }, { onSuccess: onFile });
  };
  return (
    <Stack spacing={0.5}>
      <Stack direction="row" spacing={1} alignItems="center">
        <Button
          id={`value-file-${row.name}`}
          size="small"
          variant="outlined"
          disabled={disabled || upload.isPending}
          onClick={() => inputRef.current?.click()}
          startIcon={<Iconify icon="solar:upload-linear" width={14} />}
          sx={OUTLINED_BTN_SX}
        >
          {file ? "Replace JSON file" : "Upload JSON file"}
        </Button>
        <Typography
          noWrap
          sx={{ ...T12, fontFamily: MONO, color: "text.secondary" }}
        >
          {upload.isPending ? "Uploading…" : file?.name || "No file yet"}
        </Typography>
        <input
          ref={inputRef}
          type="file"
          hidden
          accept="application/json,.json"
          aria-label={`Credential file for ${row.name}`}
          onChange={pick}
        />
      </Stack>
      {upload.isError && (
        <Typography role="alert" sx={{ ...T12, color: "error.main" }}>
          {errorMessage(upload.error)}
        </Typography>
      )}
    </Stack>
  );
}
CredentialFileInput.propTypes = {
  row: PropTypes.shape({ name: PropTypes.string.isRequired }).isRequired,
  file: PropTypes.object,
  onFile: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
};

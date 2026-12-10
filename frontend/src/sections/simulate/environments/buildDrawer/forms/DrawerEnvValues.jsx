import PropTypes from "prop-types";
import { useRef, useState } from "react";
import {
  Box,
  Button,
  IconButton,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { useUploadSecretFile } from "src/api/simulate-environments/environments";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { INPUT_SX, ROW_BOX_SX, T12 } from "../drawerStyles";
import { Field, HintLine, MONO } from "./formBits";

const MAX_FILE = 5 * 1024 * 1024;

// `secret_ref` is an object and cannot key a list; alias and name cover older drafts.
const secretFileKey = (f) =>
  f?.secret_ref?.key || f?.environment_name || f?.name;

const shortcutSx = {
  ...T12,
  fontWeight: 600,
  color: "text.secondary",
  px: 0.75,
  minWidth: 0,
  height: 24,
};

/**
 * the design's Environment values block, on the build's own fields: pasted .env
 * values, credential files (uploaded, only their reference kept) and extra
 * egress domains. Never folded away.
 */
export default function DrawerEnvValues({
  envText = "",
  onEnvText,
  egress = "",
  onEgress,
  secretFiles = [],
  onSecretFiles,
  credentialFileMissing = false,
  bare = false,
}) {
  const fileRef = useRef(null);
  const envFileRef = useRef(null);
  const upload = useUploadSecretFile();
  const [fileError, setFileError] = useState("");

  // The raw file goes to the upload endpoint; only its reference is kept.
  const onCredentialFile = (file) => {
    if (!file || !onSecretFiles) return;
    if (file.size > MAX_FILE) {
      setFileError("Up to 5 MiB.");
      return;
    }
    setFileError("");
    upload.mutate(
      { file },
      {
        onSuccess: ({ secret_ref, environment_name, name, size }) =>
          onSecretFiles((prev) => [
            ...(prev ?? []).filter(
              (item) =>
                !environment_name || item.environment_name !== environment_name,
            ),
            { name, size, secret_ref, environment_name },
          ]),
      },
    );
  };
  const [envError, setEnvError] = useState("");
  const onEnvFile = async (file) => {
    if (!file) return;
    if (file.size > MAX_FILE) {
      setEnvError("A .env file up to 5 MiB.");
      return;
    }
    let text;
    try {
      text = await file.text();
    } catch {
      setEnvError("Couldn't read that file.");
      return;
    }
    if (text.includes("\u0000")) {
      setEnvError("Choose a plain text .env file.");
      return;
    }
    setEnvError("");
    onEnvText(envText ? `${envText.trimEnd()}\n${text}` : text);
  };

  const showCredentialMissing =
    credentialFileMissing && secretFiles.length === 0;
  const credentialError =
    fileError || (upload.error ? errorMessage(upload.error) : "");

  return (
    <Box>
      {!bare && onEnvText && (
        <>
          <Stack direction="row" alignItems="center" spacing={0.5}>
            <Typography sx={{ ...T12, fontWeight: 600, flex: 1 }}>
              Environment values
            </Typography>
            <Button
              size="small"
              onClick={() => envFileRef.current?.click()}
              startIcon={<Iconify icon="solar:upload-linear" width={12} />}
              sx={shortcutSx}
            >
              Upload .env
            </Button>
            <input
              ref={envFileRef}
              type="file"
              hidden
              aria-label="Upload .env"
              onChange={(e) => {
                onEnvFile(e.target.files?.[0]);
                e.target.value = "";
              }}
            />
          </Stack>
          {envError && (
            <Typography
              role="alert"
              sx={{ ...T12, color: "status.danger.fg", mb: 0.75 }}
            >
              {envError}
            </Typography>
          )}
          <Typography
            component="div"
            sx={{ ...T12, color: "text.secondary", mb: 1 }}
          >
            <HintLine
              text="Test credentials and settings our sandbox runs your code with. Never a production key."
              hint="Values are sent only for preflight and runs, and never written to jobs, logs or artifacts."
            />
          </Typography>
          <TextField
            fullWidth
            multiline
            minRows={3}
            value={envText}
            onChange={(e) => {
              setEnvError("");
              onEnvText(e.target.value);
            }}
            placeholder={"OPENAI_API_KEY=…\nLOG_LEVEL=info"}
            inputProps={{
              "aria-label": "Environment values",
              spellCheck: false,
            }}
            sx={{
              ...INPUT_SX,
              "& .MuiInputBase-inputMultiline": { fontFamily: MONO, ...T12 },
            }}
          />
        </>
      )}

      {onSecretFiles && (
        <>
          <Stack
            direction="row"
            alignItems="center"
            spacing={1}
            sx={{ mt: bare ? 0 : 1 }}
          >
            <Stack
              direction="row"
              alignItems="center"
              spacing={0.5}
              sx={{ flex: 1, minWidth: 0 }}
            >
              {(credentialError || showCredentialMissing) && (
                <Iconify
                  icon="solar:danger-circle-linear"
                  width={16}
                  sx={{ color: "status.danger.fg", flexShrink: 0 }}
                />
              )}
              <Typography
                role={
                  credentialError || showCredentialMissing ? "alert" : undefined
                }
                data-testid={
                  credentialError || showCredentialMissing
                    ? "credential-file-error"
                    : undefined
                }
                sx={{
                  ...T12,
                  color:
                    credentialError || showCredentialMissing
                      ? "status.danger.fg"
                      : "text.secondary",
                  flex: 1,
                  minWidth: 0,
                }}
              >
                {credentialError ||
                  (upload.isPending
                    ? "Uploading…"
                    : showCredentialMissing
                      ? "Missing required credential file (Google service-account JSON, up to 5 MiB). Upload it before continuing."
                      : "Credential file: Google service-account JSON only, up to 5 MiB.")}
              </Typography>
            </Stack>
            <Button
              variant="outlined"
              size="small"
              disabled={upload.isPending}
              onClick={() => fileRef.current?.click()}
              startIcon={<Iconify icon="solar:upload-linear" width={12} />}
              sx={shortcutSx}
            >
              Upload credential file
            </Button>
            <input
              ref={fileRef}
              type="file"
              hidden
              accept="application/json,.json"
              aria-label="Upload credential file"
              data-testid="credential-file-input"
              onChange={(e) => {
                onCredentialFile(e.target.files?.[0]);
                e.target.value = "";
              }}
            />
          </Stack>
          {secretFiles.length > 0 && (
            <Stack spacing={0.5} sx={{ mt: 0.75 }}>
              {secretFiles.map((f) => (
                <Stack
                  key={secretFileKey(f)}
                  data-testid="credential-file-row"
                  direction="row"
                  alignItems="center"
                  spacing={1}
                  sx={{ ...ROW_BOX_SX, px: 1.25, py: 0.75 }}
                >
                  <Iconify
                    icon="solar:file-check-linear"
                    width={16}
                    sx={{ color: "text.secondary" }}
                  />
                  <Typography noWrap sx={{ ...T12, fontFamily: MONO }}>
                    {f.name}
                  </Typography>
                  <Typography sx={{ ...T12, color: "text.secondary", flex: 1 }}>
                    Mounted per run, never written to a run
                  </Typography>
                  <IconButton
                    size="small"
                    aria-label={`Remove ${f.name}`}
                    onClick={() => {
                      setFileError("");
                      upload.reset();
                      onSecretFiles((prev) =>
                        (prev ?? []).filter(
                          (x) => secretFileKey(x) !== secretFileKey(f),
                        ),
                      );
                    }}
                  >
                    <Iconify icon="solar:close-linear" width={16} />
                  </IconButton>
                </Stack>
              ))}
            </Stack>
          )}
        </>
      )}

      {onEgress && (
        <Field
          label="Additional egress domains"
          mono
          value={egress}
          onChange={onEgress}
          placeholder="api.example.com, turn.example.com"
          helper="Optional. Public hostnames for hardcoded APIs or TURN endpoints. Everything else is firewalled while the agent runs."
          sx={{ mt: 1.5 }}
        />
      )}
    </Box>
  );
}
DrawerEnvValues.propTypes = {
  envText: PropTypes.string,
  bare: PropTypes.bool,
  onEnvText: PropTypes.func,
  egress: PropTypes.string,
  onEgress: PropTypes.func,
  secretFiles: PropTypes.array,
  onSecretFiles: PropTypes.func,
  credentialFileMissing: PropTypes.bool,
};

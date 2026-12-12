import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import {
  Box,
  Button,
  IconButton,
  LinearProgress,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { useDropzone } from "react-dropzone";
import { useAuthContext } from "src/auth/hooks";
import { useStartScan, useStopScan } from "src/api/agents/agentConnect";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import {
  prepareSourceFolder,
  prepareSourceZip,
  relativePathOf,
  uploadErrorText,
  uploadSourceFolder,
} from "src/pages/dashboard/harness/sourceUpload";
import FolderInput from "src/sections/simulate/environments/components/FolderInput";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import {
  FOLDER_KIND,
  ZIP_KIND,
  kindOf,
  uploadDetailsOf,
  uploadIconOf,
} from "./uploadKind";

/**
 * Drop or browse a folder or ZIP right on the New agent page. It is uploaded
 * and read for agents here, then the caller opens the drawer on the agents it
 * found, so picking the folder is no longer a drawer screen of its own.
 */
export default function UploadDropZone({
  onScanned,
  disabled = false,
  unavailableNote = null,
}) {
  const { role } = useAuthContext();
  const canConnect =
    !!RolePermission.SIMULATION_AGENT[PERMISSIONS.CREATE][role];
  const pickerRef = useRef(null);
  const zipRef = useRef(null);
  const startScan = useStartScan();
  const stopScan = useStopScan();
  const [folder, setFolder] = useState(null);
  const [stage, setStage] = useState("idle");
  const [progress, setProgress] = useState(0);
  const [error, setError] = useState("");
  // A scan that came back after the user moved on waits here for Open.
  const [ready, setReady] = useState(null);
  // An open drawer only takes the folder picker away; the zone stays as is.
  const inert = !canConnect || Boolean(unavailableNote);
  /* A scan can finish after the user has moved on: left the page, or opened
     another way (the zone is then disabled). It never replaces the form
     they're on or pulls them back here: off the page it's dropped, and on
     the page the zone keeps it, with Open, until they want it. */
  const mounted = useRef(true);
  const movedOn = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  useEffect(() => {
    if (disabled) movedOn.current = true;
  }, [disabled]);

  const upload = async (list, zip = false) => {
    setError("");
    let prepared;
    try {
      prepared = zip ? prepareSourceZip(list[0]) : prepareSourceFolder(list);
    } catch (e) {
      setError(e.message);
      return;
    }
    const summary = {
      kind: zip ? ZIP_KIND : FOLDER_KIND,
      name: prepared.name,
      files: prepared.files?.length,
      bytes: prepared.totalBytes,
    };
    movedOn.current = false;
    stopScan(ready?.scanId);
    setReady(null);
    setFolder(summary);
    setProgress(0);
    setStage("uploading");
    let uploaded;
    try {
      uploaded = await uploadSourceFolder(prepared, setProgress);
    } catch (e) {
      setError(zip ? errorMessage(e) : uploadErrorText(e, errorMessage));
      setStage("idle");
      return;
    }
    const stored = {
      ...summary,
      files: uploaded.file_count ?? summary.files,
      bytes: uploaded.total_bytes ?? summary.bytes,
      sourceId: uploaded.source_id,
    };
    setStage("scanning");
    startScan.mutate(
      { kind: "archive", archive_artifact_id: uploaded.source_id },
      {
        onSuccess: (data) => {
          if (!mounted.current) {
            stopScan(data.id);
            return;
          }
          setStage("idle");
          setFolder(null);
          const result = {
            folder: stored,
            scanId: data.id,
            kind: stored.kind,
          };
          if (movedOn.current) {
            setReady(result);
            return;
          }
          onScanned(result);
        },
        onError: (e) => {
          setStage("idle");
          setError(errorMessage(e));
        },
      },
    );
  };

  const busy = stage !== "idle";
  /* The zone stays mounted while it uploads, so a second drop lands here
     (and is ignored) instead of the browser opening the file. */
  const drop = (accepted) => {
    if (inert || disabled || busy || !accepted.length) return;
    const isZip =
      accepted.length === 1 &&
      !relativePathOf(accepted[0]).includes("/") &&
      /\.zip$/i.test(accepted[0].name);
    if (isZip) {
      upload(accepted, true);
      return;
    }
    if (!accepted.some((file) => relativePathOf(file).includes("/"))) {
      setError(
        "Drop the folder itself or a ZIP file, not files from inside it.",
      );
      return;
    }
    upload(accepted);
  };

  const { getRootProps, getInputProps, isDragActive } = useDropzone({
    multiple: true,
    noClick: true,
    noKeyboard: true,
    onDrop: (accepted) => drop(accepted),
  });

  const openReady = (event) => {
    event.stopPropagation();
    if (disabled || !ready) return;
    const result = ready;
    setReady(null);
    onScanned(result);
  };
  const dismissReady = (event) => {
    event.stopPropagation();
    stopScan(ready?.scanId);
    setReady(null);
  };

  const browse = () => {
    if (inert || disabled || busy) return;
    pickerRef.current?.querySelector("input")?.click();
  };
  const browseZip = (event) => {
    event.stopPropagation();
    if (inert || disabled || busy) return;
    zipRef.current?.click();
  };

  return (
    <Stack spacing={1} sx={{ m: 1 }}>
      <Box
        {...getRootProps({ onClick: browse })}
        data-testid="connect-upload-folder"
        sx={{
          px: 2,
          py: busy ? 1.5 : 1.25,
          borderRadius: 1,
          border: "1px dashed",
          borderColor:
            isDragActive && !busy && !inert ? "primary.main" : "divider",
          bgcolor:
            isDragActive && !busy && !inert ? "action.selected" : "transparent",
          cursor: inert || busy ? "default" : "pointer",
          outline: "none",
          transition: "background-color 120ms, border-color 120ms",
          "&:hover": inert || busy ? undefined : { bgcolor: "action.hover" },
          ...(inert && { opacity: 0.48 }),
        }}
      >
        <input {...getInputProps()} />
        {busy ? (
          <Stack spacing={1.25} data-testid="connect-upload-progress">
            <Stack direction="row" alignItems="center" spacing={1.25}>
              <Iconify
                icon={uploadIconOf(folder)}
                width={20}
                sx={{ color: "text.secondary" }}
              />
              <Box flex={1} minWidth={0}>
                <Typography noWrap sx={{ typography: "s1", fontWeight: 500 }}>
                  {folder?.name}
                </Typography>
                <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                  {uploadDetailsOf(folder)}
                </Typography>
              </Box>
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                {stage === "uploading"
                  ? `Uploading ${progress}%`
                  : "Finding agents"}
              </Typography>
            </Stack>
            <LinearProgress
              variant={stage === "uploading" ? "determinate" : "indeterminate"}
              value={progress}
            />
          </Stack>
        ) : ready ? (
          <Stack
            direction="row"
            alignItems="center"
            spacing={1.25}
            data-testid="connect-upload-ready"
          >
            <Iconify
              icon={uploadIconOf(ready.folder)}
              width={20}
              sx={{ color: "text.secondary", flexShrink: 0 }}
            />
            <Box flex={1} minWidth={0}>
              <Typography noWrap sx={{ typography: "s1", fontWeight: 500 }}>
                {ready.folder.name}
              </Typography>
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                {`Uploaded and read · ${uploadDetailsOf(ready.folder)}`}
              </Typography>
            </Box>
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled={disabled}
              onClick={openReady}
              sx={{ flexShrink: 0 }}
            >
              Open
            </Button>
            <IconButton
              size="small"
              aria-label={
                kindOf(ready.folder) === ZIP_KIND
                  ? "Discard this ZIP"
                  : "Discard this folder"
              }
              onClick={dismissReady}
            >
              <Iconify icon="solar:close-linear" width={16} />
            </IconButton>
          </Stack>
        ) : (
          <Stack direction="row" alignItems="center" spacing={1.5}>
            <Iconify
              icon="solar:upload-minimalistic-linear"
              width={20}
              sx={{ color: "text.secondary", flexShrink: 0 }}
            />
            <Box flex={1} minWidth={0}>
              <Typography sx={{ typography: "s1", fontWeight: 500 }}>
                Choose a folder or drag &amp; drop it here
              </Typography>
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                {unavailableNote ||
                  "Up to 200 MB · secrets and dependencies are left out"}
              </Typography>
            </Box>
            <Stack direction="row" spacing={1} sx={{ flexShrink: 0 }}>
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                disabled={inert}
                onClick={browseZip}
              >
                Choose a ZIP
              </Button>
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                disabled={inert}
              >
                Browse folder
              </Button>
            </Stack>
          </Stack>
        )}
      </Box>
      {!disabled && (
        <>
          <Box ref={pickerRef} component="span" sx={{ display: "none" }}>
            <FolderInput onPick={upload} />
          </Box>
          <Box
            component="input"
            hidden
            ref={zipRef}
            type="file"
            accept=".zip,application/zip"
            onChange={(event) => {
              const file = event.target.files?.[0];
              event.target.value = "";
              if (file) upload([file], true);
            }}
          />
        </>
      )}
      {error && (
        <Typography
          sx={{ typography: "s3", color: "status.danger.fg" }}
          data-testid="connect-upload-folder-error"
        >
          {error}
        </Typography>
      )}
    </Stack>
  );
}

UploadDropZone.propTypes = {
  onScanned: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
  unavailableNote: PropTypes.string,
};

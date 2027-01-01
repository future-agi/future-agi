import { fromEvent } from "file-selector";
import PropTypes from "prop-types";
import React, { useRef, useState } from "react";
import { Box, Button, LinearProgress, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import {
  prepareSourceFolder,
  prepareSourceZip,
  uploadErrorText,
  uploadSourceFolder,
} from "src/pages/dashboard/harness/sourceUpload";
import FolderInput from "src/sections/simulate/environments/components/FolderInput";
import { useReportUpload } from "src/sections/simulate/environments/components/uploadLock";
import { PREFLIGHT_FIELD } from "src/sections/common/agents/preflightChecks";
import {
  FOLDER_KIND,
  ZIP_KIND,
  kindOf,
  uploadDetailsOf,
  uploadIconOf,
} from "src/sections/common/agents/uploadKind";

/**
 * Pick a folder or a ZIP and upload it as one archive. Reports the stored
 * upload with its kind, or that one is on its way so the caller can hold its
 * own actions.
 */
export default function FolderUploadField({
  folder,
  onUploaded,
  onUploading,
  disabled,
  testId = "upload-folder",
}) {
  const inputRef = useRef(null);
  const zipRef = useRef(null);
  const [progress, setProgress] = useState(0);
  const [uploading, setUploading] = useState(false);
  const [error, setError] = useState("");
  const [picked, setPicked] = useState(null);
  useReportUpload(uploading);
  const shown = picked || folder;
  const shownKind = shown ? kindOf(shown) : null;

  const pick = async (files, zip = false) => {
    setError("");
    const kind = zip ? ZIP_KIND : FOLDER_KIND;
    let prepared;
    try {
      prepared = zip ? prepareSourceZip(files[0]) : prepareSourceFolder(files);
    } catch (e) {
      setError(e.message);
      return;
    }
    const summary = {
      kind,
      name: prepared.name,
      files: prepared.files?.length,
      bytes: prepared.totalBytes,
    };
    setPicked(summary);
    setUploading(true);
    onUploading?.(true, kind);
    setProgress(0);
    try {
      const uploaded = await uploadSourceFolder(prepared, setProgress);
      const uploadedName =
        typeof uploaded?.name === "string" ? uploaded.name.trim() : "";
      const stored = {
        ...summary,
        files: uploaded.file_count ?? summary.files,
        bytes: uploaded.total_bytes ?? summary.bytes,
        sourceId: uploaded.source_id,
        ...(uploadedName ? { uploadedName } : {}),
      };
      setPicked(stored);
      onUploaded(stored);
    } catch (e) {
      setPicked(null);
      setError(zip ? errorMessage(e) : uploadErrorText(e, errorMessage));
    } finally {
      setUploading(false);
      onUploading?.(false, kind);
    }
  };

  const busy = disabled || uploading;
  const openFolder = () => inputRef.current?.querySelector("input")?.click();
  const openZip = () => zipRef.current?.click();
  return (
    <Stack
      spacing={1}
      onDragOver={(event) => event.preventDefault()}
      onDrop={async (event) => {
        event.preventDefault();
        if (busy) return;
        try {
          const items = await fromEvent(event.nativeEvent);
          const zip =
            items.length === 1 &&
            !items[0].webkitRelativePath &&
            !items[0].path?.replace(/^\//, "").includes("/") &&
            /\.zip$/i.test(items[0].name);
          await pick(items, zip);
        } catch (e) {
          setError(errorMessage(e));
        }
      }}
    >
      <Box
        id={PREFLIGHT_FIELD.upload}
        component="button"
        type="button"
        data-testid={testId}
        onClick={shownKind === ZIP_KIND ? openZip : openFolder}
        disabled={busy}
        sx={{
          width: "100%",
          textAlign: "left",
          px: 2,
          py: 1.5,
          borderRadius: 1,
          border: "1px dashed",
          borderColor: "divider",
          bgcolor: "transparent",
          cursor: busy ? "default" : "pointer",
          font: "inherit",
          color: "inherit",
          "&:hover": busy ? undefined : { bgcolor: "action.hover" },
        }}
      >
        <Stack direction="row" alignItems="center" spacing={1.25}>
          <Iconify
            icon={uploadIconOf(shown)}
            width={18}
            sx={{ color: "text.secondary" }}
          />
          <Box flex={1} minWidth={0}>
            <Typography sx={{ typography: "s1", fontWeight: 500 }} noWrap>
              {shown ? shown.name : "Choose a folder"}
            </Typography>
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              {shown
                ? uploadDetailsOf(shown)
                : ".env files and dependency folders are excluded from the source package."}
            </Typography>
          </Box>
          {shown && !busy && (
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              Change
            </Typography>
          )}
        </Stack>
      </Box>
      <Box ref={inputRef} component="span" sx={{ display: "none" }}>
        <FolderInput onPick={pick} />
      </Box>
      {!shown && (
        <Button
          disabled={busy}
          onClick={openZip}
          sx={{ alignSelf: "flex-start" }}
        >
          Choose a ZIP
        </Button>
      )}
      <Box
        component="input"
        hidden
        ref={zipRef}
        type="file"
        accept=".zip,application/zip"
        onChange={(event) => {
          const file = event.target.files?.[0];
          event.target.value = "";
          if (file) pick([file], true);
        }}
      />
      {uploading && <LinearProgress variant="determinate" value={progress} />}
      {error && (
        <Typography
          sx={{ typography: "s3", color: "status.danger.fg" }}
          data-testid={`${testId}-error`}
        >
          {error}
        </Typography>
      )}
    </Stack>
  );
}

FolderUploadField.propTypes = {
  folder: PropTypes.shape({
    kind: PropTypes.oneOf([FOLDER_KIND, ZIP_KIND]),
    name: PropTypes.string,
    files: PropTypes.number,
    bytes: PropTypes.number,
  }),
  onUploaded: PropTypes.func.isRequired,
  onUploading: PropTypes.func,
  disabled: PropTypes.bool,
  testId: PropTypes.string,
};

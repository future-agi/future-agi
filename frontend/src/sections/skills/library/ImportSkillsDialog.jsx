import { useCallback, useEffect, useRef, useState } from "react";
import { useSkillV11Scope } from "src/api/skills/testing";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  FormControlLabel,
  MenuItem,
  Stack,
  Tab,
  TextField,
  Typography,
} from "@mui/material";
import { useNavigate } from "react-router-dom";
import { paths } from "src/routes/paths";
import { CustomTabs } from "src/components/tabs/tabs";
import GitHubImportPanel from "../sources/GitHubImportPanel";
import {
  useImportPreview,
  useImportSkills,
  useSkill,
  useSkillsLimits,
} from "src/api/skills";
import ModalWrapper from "src/components/ModalWrapper/ModalWrapper";
import ContentSkeleton from "src/components/content-skeleton";
import { Upload } from "src/components/upload";
import ChecksList from "src/sections/skills/components/ChecksList";
import { effectiveLimits } from "src/sections/skills/constants";
import { formatBytes } from "src/sections/skills/utils/format";
import ImportPreviewTable from "./ImportPreviewTable";
import ImportFooter from "./ImportFooter";
import RetainedMigrationPanel from "./RetainedMigrationPanel";

function uploadForm(files) {
  const form = new FormData();
  files.forEach((file) => {
    const relativePath = file.webkitRelativePath || file.path || file.name;
    form.append("files", file, relativePath.replace(/^\.\//, ""));
  });
  return form;
}

// Show lock metadata next to the skill identity, including for duplicate names.
function previewRow(bundle) {
  const { checks } = bundle;
  const lock = checks.items.find((item) => item.code === "langfuse_lock");
  if (!lock) return bundle;
  return {
    ...bundle,
    lockNote: lock.message,
    checks: { ...checks, items: checks.items.filter((item) => item !== lock) },
  };
}

function ImportReleaseReview({ bundle, label, snapshot, onReview }) {
  const detail = useSkill(bundle.skillId);
  useEffect(() => {
    if (snapshot || !detail.data || detail.isError) return;
    const pointer = detail.data.labels.find((item) => item.name === label);
    const protectedName = detail.data.protectedLabelNames.includes(label);
    onReview(bundle.key, {
      label,
      revision: detail.data.releaseRevision,
      version: pointer?.version ?? null,
      canMove: pointer
        ? pointer.canMove
        : !protectedName || detail.data.permissions.canManageLabelProtection,
    });
  }, [bundle.key, label, snapshot, detail.data, detail.isError, onReview]);
  if (detail.isError)
    return (
      <Alert
        severity="error"
        action={<Button onClick={detail.refetch}>Retry</Button>}
      >
        Could not load release permissions for {bundle.name}.
      </Alert>
    );
  if (!snapshot)
    return (
      <ContentSkeleton
        variant="rows"
        rows={1}
        label={`Loading release state for ${bundle.name}`}
      />
    );
  return (
    <Typography variant="s3" color="text.secondary">
      {bundle.name}:{" "}
      {snapshot.canMove
        ? `Move ${label} from ${snapshot.version === null ? "unassigned" : `v${snapshot.version}`} to the imported version (release r${snapshot.revision}).`
        : `An admin must move protected ${label}. Import without a label to publish an ordinary version.`}
    </Typography>
  );
}
ImportReleaseReview.propTypes = {
  bundle: PropTypes.object.isRequired,
  label: PropTypes.string.isRequired,
  snapshot: PropTypes.object,
  onReview: PropTypes.func.isRequired,
};

function uploadDisabledReason({
  result,
  seedLoading,
  seedError,
  preview,
  filesCount,
  selectedBundles,
  hasWarnings,
  acknowledged,
  label,
  canImport,
  releaseSnapshots,
}) {
  if (result) return "";
  if (seedLoading) return "Loading skill files from the uploaded archive…";
  if (seedError && filesCount === 0) {
    return "Retry loading skill files or choose files to upload";
  }
  if (!preview) {
    return filesCount > 0 ? "" : "Choose a file or folder first";
  }
  if (selectedBundles.length === 0) {
    return "Select at least one skill to import";
  }
  if (
    selectedBundles.some(
      (bundle) =>
        bundle.status === "invalid" || bundle.checks.summary.errors > 0,
    )
  ) {
    return "Fix the errors in the selected skills to continue";
  }
  if (hasWarnings && !acknowledged) {
    return "Review the warnings to continue";
  }
  if (label && !canImport) {
    const blockedProtected = selectedBundles.some(
      (bundle) =>
        bundle.skillId &&
        releaseSnapshots[bundle.key]?.label === label &&
        !releaseSnapshots[bundle.key]?.canMove,
    );
    return blockedProtected
      ? "Import without a label to continue"
      : `Checking who can move ${label}…`;
  }
  return "";
}

function ImportSkillsDialogContent({
  open,
  onClose,
  initialTab,
  reopenPlanIds,
  initialGithubSource,
  initialUploadSeed,
}) {
  const navigate = useNavigate();
  const [tab, setTab] = useState(initialTab || "upload");
  const previewMutation = useImportPreview();
  const importMutation = useImportSkills();
  const limits = effectiveLimits(useSkillsLimits().data);
  const folderInput = useRef(null);
  const [files, setFiles] = useState([]);
  const [userPickedFiles, setUserPickedFiles] = useState(false);
  const autoPreviewedSeedRef = useRef(null);
  const [releaseSnapshots, setReleaseSnapshots] = useState({});
  const reviewRelease = useCallback(
    (key, value) =>
      setReleaseSnapshots((current) => ({ ...current, [key]: value })),
    [],
  );
  const [preview, setPreview] = useState(null);
  const [selected, setSelected] = useState([]);
  const [label, setLabel] = useState("");
  const [acknowledged, setAcknowledged] = useState(false);
  const [result, setResult] = useState(null);
  const [error, setError] = useState("");
  const [migrationBusy, setMigrationBusy] = useState(false);
  const [migrationFooter, setMigrationFooter] = useState(null);
  const [migrationConsequence, setMigrationConsequence] = useState(
    "Review the source items before importing. Production labels don’t change.",
  );

  const usingUploadSeed = Boolean(initialUploadSeed) && !userPickedFiles;
  const seedLoading = usingUploadSeed && Boolean(initialUploadSeed.isLoading);
  const seedError = usingUploadSeed ? initialUploadSeed.error || "" : "";
  const seedFiles = usingUploadSeed ? initialUploadSeed.files || [] : [];
  const seedSkipped = usingUploadSeed ? initialUploadSeed.skipped || [] : [];
  const seedSignature =
    usingUploadSeed && seedFiles.length > 0
      ? `${initialUploadSeed.sourceLabel || ""}:${seedFiles
          .map(
            (file) =>
              `${file.webkitRelativePath || file.path || file.name}:${file.size}`,
          )
          .join("|")}`
      : "";
  const effectiveFiles = userPickedFiles
    ? files
    : seedFiles.length > 0
      ? seedFiles
      : files;

  const busy =
    migrationBusy ||
    seedLoading ||
    previewMutation.isPending ||
    importMutation.isPending;

  const { mutateAsync: previewMutateAsync } = previewMutation;
  const seedFilesRef = useRef(seedFiles);
  seedFilesRef.current = seedFiles;

  useEffect(() => {
    if (seedLoading) {
      autoPreviewedSeedRef.current = null;
      return undefined;
    }
    if (
      !usingUploadSeed ||
      tab !== "upload" ||
      seedError ||
      !seedSignature ||
      autoPreviewedSeedRef.current === seedSignature
    ) {
      return undefined;
    }
    let cancelled = false;
    previewMutateAsync(uploadForm(seedFilesRef.current))
      .then((next) => {
        if (cancelled) return;
        autoPreviewedSeedRef.current = seedSignature;
        setError("");
        setPreview({ ...next, bundles: next.bundles.map(previewRow) });
        setSelected(
          next.bundles
            .filter(
              (bundle) =>
                bundle.status !== "invalid" &&
                bundle.checks.summary.errors === 0,
            )
            .map((bundle) => bundle.key),
        );
      })
      .catch(() => {
        if (cancelled) return;
        autoPreviewedSeedRef.current = seedSignature;
        setError(
          "Couldn't preview these files. Check the upload limits and file paths, then try again.",
        );
      });
    return () => {
      cancelled = true;
    };
  }, [
    usingUploadSeed,
    tab,
    seedLoading,
    seedError,
    seedSignature,
    previewMutateAsync,
  ]);

  const selectedBundles = preview
    ? preview.bundles.filter((bundle) => selected.includes(bundle.key))
    : [];
  const hasWarnings = selectedBundles.some(
    (bundle) => bundle.checks.summary.warnings > 0,
  );
  const canImport =
    selectedBundles.length > 0 &&
    selectedBundles.every(
      (bundle) =>
        bundle.status !== "invalid" && bundle.checks.summary.errors === 0,
    ) &&
    (!hasWarnings || acknowledged) &&
    (!label ||
      selectedBundles.every(
        (bundle) =>
          !bundle.skillId ||
          (releaseSnapshots[bundle.key]?.label === label &&
            releaseSnapshots[bundle.key]?.canMove),
      ));

  const chooseFiles = (nextFiles) => {
    if (busy) return;
    setUserPickedFiles(true);
    setFiles(Array.from(nextFiles));
    setPreview(null);
    setReleaseSnapshots({});
    setSelected([]);
    setAcknowledged(false);
    setResult(null);
    setError("");
  };

  const submit = async () => {
    if (busy) return;
    if (result) {
      onClose();
      return;
    }
    setError("");
    try {
      if (!preview) {
        if (!effectiveFiles.length) return;
        const next = await previewMutation.mutateAsync(
          uploadForm(effectiveFiles),
        );
        setPreview({ ...next, bundles: next.bundles.map(previewRow) });
        setSelected(
          next.bundles
            .filter(
              (bundle) =>
                bundle.status !== "invalid" &&
                bundle.checks.summary.errors === 0,
            )
            .map((bundle) => bundle.key),
        );
        return;
      }
      if (!canImport) return;
      const form = uploadForm(effectiveFiles);
      form.append("selected", JSON.stringify(selected));
      if (label)
        form.append(
          "expected_release_revisions",
          JSON.stringify(
            Object.fromEntries(
              selectedBundles.map((bundle) => [
                bundle.key,
                bundle.skillId ? releaseSnapshots[bundle.key].revision : 0,
              ]),
            ),
          ),
        );
      form.append("labels", JSON.stringify(label ? [label] : []));
      form.append("acknowledge_warnings", String(acknowledged));
      setResult(await importMutation.mutateAsync(form));
    } catch (_failure) {
      setError(
        preview
          ? "Couldn't finish importing. Review the preview and try again."
          : "Couldn't preview these files. Check the upload limits and file paths, then try again.",
      );
    }
  };

  // The footer is the same on every tab; each tab supplies only its body and its enabled state and reason.
  const uploadReason = uploadDisabledReason({
    result,
    seedLoading,
    seedError,
    preview,
    filesCount: effectiveFiles.length,
    selectedBundles,
    hasWarnings,
    acknowledged,
    label,
    canImport,
    releaseSnapshots,
  });

  return (
    <ModalWrapper
      open={open}
      onClose={onClose}
      title="Import skills"
      modalWidth={tab === "migration" ? "1200px" : "880px"}
      paperSx={{
        maxWidth: tab === "migration" ? "lg" : 880,
        overflow: "hidden",
      }}
      subTitle={
        tab === "migration"
          ? migrationConsequence
          : tab === "github"
            ? "Review the source, then import as an unpublished draft."
            : "Review files and checks before publishing versions to your workspace."
      }
      isLoading={busy}
      hideCancelBtn
      dialogActionSx={{ display: "none" }}
      actionBtnSx={{ display: "none" }}
    >
      <CustomTabs
        value={tab}
        onChange={(_, value) => setTab(value)}
        aria-label="Import method"
      >
        <Tab value="upload" label="Upload" disabled={busy} />
        <Tab value="github" label="GitHub" disabled={busy} />
        <Tab value="migration" label="From another tool" disabled={busy} />
      </CustomTabs>
      {tab === "migration" ? (
        <RetainedMigrationPanel
          footerTarget={migrationFooter}
          onConsequenceChange={setMigrationConsequence}
          onBusyChange={setMigrationBusy}
          onClose={onClose}
          initialPlanIds={reopenPlanIds}
        />
      ) : tab === "github" ? (
        <Box sx={{ minWidth: 0, overflowY: "auto" }}>
          <GitHubImportPanel
            initialSource={initialGithubSource}
            onStaged={(receipt) => {
              const id = receipt.consumed?.skillId ?? receipt.skill?.id;
              if (id) {
                onClose();
                navigate(`${paths.dashboard.skills.edit(id)}?tab=tests`);
              }
            }}
          />
        </Box>
      ) : (
        <Stack spacing={2} sx={{ minWidth: 0, overflowY: "auto" }}>
          {error && <Alert severity="error">{error}</Alert>}
          {seedError && (
            <Alert
              severity="error"
              action={
                initialUploadSeed?.onRetry ? (
                  <Button
                    size="small"
                    color="inherit"
                    onClick={initialUploadSeed.onRetry}
                  >
                    Retry
                  </Button>
                ) : undefined
              }
            >
              {seedError}
            </Alert>
          )}
          {!result && (
            <>
              {usingUploadSeed &&
                !seedLoading &&
                !seedError &&
                seedFiles.length > 0 && (
                  <Alert severity="info">
                    Loaded {seedFiles.length}{" "}
                    {seedFiles.length === 1 ? "file" : "files"} from{" "}
                    {initialUploadSeed.sourceLabel || "uploaded archive"}.
                  </Alert>
                )}
              {seedSkipped.length > 0 && !seedLoading && (
                <Alert severity="warning">
                  {seedSkipped.map((entry, index) => (
                    <Typography
                      variant="s3"
                      component="div"
                      key={`${entry.path}-${index}`}
                    >
                      {entry.path}: {entry.reason}
                    </Typography>
                  ))}
                </Alert>
              )}
              <Upload
                multiple
                files={effectiveFiles}
                disabled={busy}
                showIllustration={false}
                hidePreview
                maxSize={limits.MAX_ZIP_BYTES}
                onDropRejected={() =>
                  setError(
                    `Some files couldn't be selected. Each ZIP must be ${formatBytes(limits.MAX_ZIP_BYTES)} or smaller; each text file must be ${formatBytes(limits.MAX_FILE_BYTES)} or smaller.`,
                  )
                }
                heading="Drop a ZIP or skill files"
                description={`ZIPs up to ${formatBytes(limits.MAX_ZIP_BYTES)}, or up to ${limits.MAX_LOOSE_FILES} loose text files. Include a SKILL.md in each skill folder.`}
                onDrop={(accepted) => chooseFiles(accepted)}
              />
              <Stack direction="row" spacing={1} alignItems="center">
                <Button
                  variant="outlined"
                  size="small"
                  disabled={busy}
                  onClick={() => folderInput.current?.click()}
                >
                  Choose folder
                </Button>
                <input
                  ref={folderInput}
                  type="file"
                  hidden
                  multiple
                  webkitdirectory=""
                  aria-label="Choose skill folder"
                  disabled={busy}
                  onChange={(event) => {
                    chooseFiles(event.target.files);
                    event.target.value = "";
                  }}
                />
                <Typography variant="s3" color="text.secondary">
                  {effectiveFiles.length
                    ? `${effectiveFiles.length} ${effectiveFiles.length === 1 ? "file" : "files"} selected`
                    : "Folder paths are preserved."}
                </Typography>
              </Stack>
              {!preview && !seedLoading && (
                <Typography variant="s3" color="text.secondary">
                  For Langfuse, include langfuse-skills.lock at the install
                  root.
                </Typography>
              )}
              {seedLoading && (
                <ContentSkeleton
                  variant="rows"
                  rows={3}
                  label="Loading skill files from uploaded archive"
                />
              )}
              {previewMutation.isPending && (
                <ContentSkeleton
                  variant="rows"
                  rows={3}
                  label="Checking uploaded skills"
                />
              )}
              {preview && (
                <>
                  {preview.bundles.length > 0 ? (
                    <ImportPreviewTable
                      bundles={preview.bundles}
                      selected={selected}
                      disabled={busy}
                      onToggle={(key) => {
                        const bundle = preview.bundles.find(
                          (item) => item.key === key,
                        );
                        if (
                          busy ||
                          !bundle ||
                          bundle.status === "invalid" ||
                          bundle.checks.summary.errors > 0
                        )
                          return;
                        setSelected((current) =>
                          current.includes(key)
                            ? current.filter((value) => value !== key)
                            : [...current, key],
                        );
                        setAcknowledged(false);
                      }}
                    />
                  ) : (
                    <Alert severity="warning">
                      No skill folders were found. Include a root SKILL.md in
                      each folder.
                    </Alert>
                  )}
                  {preview.rejected.length > 0 && (
                    <Alert severity="warning">
                      {preview.rejected.map((entry, index) => (
                        <Typography
                          variant="s3"
                          component="div"
                          key={`${entry.path}-${index}`}
                        >
                          {entry.path}: {entry.reason}
                        </Typography>
                      ))}
                    </Alert>
                  )}
                  {preview.skipped.length > 0 && (
                    <Typography variant="s3" color="text.secondary">
                      Skipped: {preview.skipped.join(", ")}
                    </Typography>
                  )}
                  {preview.bundles
                    .filter((bundle) => bundle.checks.items.length > 0)
                    .map((bundle) => (
                      <Box key={bundle.key}>
                        <Typography variant="m3" component="h3">
                          Checks for {bundle.name}
                        </Typography>
                        <ChecksList checks={bundle.checks} dense />
                      </Box>
                    ))}
                  <TextField
                    select
                    label="Also label as"
                    size="small"
                    SelectProps={{ displayEmpty: true }}
                    value={label}
                    disabled={busy}
                    helperText={
                      label
                        ? `This moves ${label} to each imported version. Agents fetching that label will receive it.`
                        : "Import publishes versions without moving a label."
                    }
                    onChange={(event) => {
                      setLabel(event.target.value);
                      setReleaseSnapshots({});
                    }}
                  >
                    <MenuItem value="">None</MenuItem>
                    <MenuItem value="staging">Staging</MenuItem>
                    <MenuItem value="production">Production</MenuItem>
                  </TextField>
                  {label &&
                    selectedBundles
                      .filter((bundle) => bundle.skillId)
                      .map((bundle) => (
                        <ImportReleaseReview
                          key={`${bundle.key}:${label}`}
                          bundle={bundle}
                          label={label}
                          snapshot={releaseSnapshots[bundle.key]}
                          onReview={reviewRelease}
                        />
                      ))}
                  {label === "production" &&
                    selectedBundles.some((bundle) => !bundle.skillId) && (
                      <Typography variant="s3" color="text.secondary">
                        New skills protect production by default. An admin must
                        assign it; members can import without a label.
                      </Typography>
                    )}
                  {hasWarnings && (
                    <FormControlLabel
                      control={
                        <Checkbox
                          checked={acknowledged}
                          disabled={busy}
                          onChange={(event) =>
                            setAcknowledged(event.target.checked)
                          }
                        />
                      }
                      label={
                        <Typography variant="s1">
                          I reviewed the warnings for the selected skills.
                        </Typography>
                      }
                    />
                  )}
                </>
              )}
            </>
          )}
          {result && (
            <>
              <Alert
                severity={result.failed.length > 0 ? "warning" : "success"}
              >
                {result.created.length} created · {result.updated.length}{" "}
                updated · {result.unchanged.length} up to date ·{" "}
                {result.failed.length} failed
              </Alert>
              {result.failed.map((failure) => (
                <Typography key={failure.key} variant="s1">
                  {failure.name}: {failure.message}
                </Typography>
              ))}
              {result.failed.length > 0 && (
                <Typography variant="s3" color="text.secondary">
                  Successful imports are saved. Fix the failed skills and import
                  them again.
                </Typography>
              )}
            </>
          )}
        </Stack>
      )}
      {tab === "upload" && (
        <ImportFooter
          label={result ? "Done" : preview ? "Import" : "Preview import"}
          enabled={
            Boolean(result) ||
            (!seedLoading && (preview ? canImport : effectiveFiles.length > 0))
          }
          reason={uploadReason}
          busy={busy}
          onPrimary={submit}
          onCancel={onClose}
        />
      )}
      {/* The GitHub panel owns its draft action; the footer there is Cancel only, so no Preview import is offered. */}
      {tab === "github" && (
        <ImportFooter hidePrimary onCancel={onClose} busy={busy} />
      )}
      {tab === "migration" && (
        <Box
          ref={setMigrationFooter}
          sx={{ flexShrink: 0, bgcolor: "background.paper" }}
        />
      )}
    </ModalWrapper>
  );
}

ImportSkillsDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  initialTab: PropTypes.oneOf(["upload", "github", "migration"]),
  reopenPlanIds: PropTypes.arrayOf(PropTypes.string),
  initialGithubSource: PropTypes.shape({
    url: PropTypes.string,
    path: PropTypes.string,
    ref: PropTypes.string,
  }),
  initialUploadSeed: PropTypes.shape({
    sourceLabel: PropTypes.string,
    files: PropTypes.arrayOf(PropTypes.any),
    skipped: PropTypes.arrayOf(
      PropTypes.shape({
        path: PropTypes.string.isRequired,
        reason: PropTypes.string.isRequired,
      }),
    ),
    isLoading: PropTypes.bool,
    error: PropTypes.string,
    onRetry: PropTypes.func,
  }),
};

export default function ImportSkillsDialog(props) {
  const { identity } = useSkillV11Scope();
  const seedKey = props.initialUploadSeed?.sourceLabel || "";
  return props.open ? (
    <ImportSkillsDialogContent key={`${identity}:${seedKey}`} {...props} />
  ) : null;
}
ImportSkillsDialogContent.propTypes = ImportSkillsDialog.propTypes;

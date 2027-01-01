import { useRef, useState } from "react";
import {
  Box,
  Button,
  IconButton,
  Stack,
  Tab,
  Tabs,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";

import { ClosableDialog, ConfirmDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import { TagChip } from "src/components/tag-picker";
import {
  NAMED_SUITE_NAME_MAX_LENGTH,
  behindLatestKeysOf,
  namedSuiteErrorMessage,
  type NamedSuite,
} from "src/api/simulate-environments/namedSuites";
import { VersionBadge } from "../versions/VersionBadge";

import {
  TAGS_AND_SUITES_TAB,
  type ManagedTag,
  type TagsAndSuitesTab,
} from "./tagsAndSuitesUtils";

export interface CreateSuiteFormInput {
  readonly name: string;
  readonly description: string;
}

export interface TagsAndSuitesDrawerProps {
  readonly open: boolean;
  readonly onClose: () => void;
  readonly defaultTab?: TagsAndSuitesTab;
  readonly suites: readonly NamedSuite[];
  readonly tags: readonly ManagedTag[];
  // Resolves to false or an error message string when the suite was not
  // created, so the form keeps what was typed and shows the inline error.
  readonly onCreateSuite?: (
    input: CreateSuiteFormInput,
  ) => Promise<boolean | string | void> | boolean | string | void;
  // Resolves to false or an error message string when the rename failed,
  // keeping the inline editor open with the server error message.
  readonly onRenameSuite?: (
    suiteId: string,
    name: string,
  ) => Promise<boolean | string | void> | boolean | string | void;
  readonly onDeleteSuite?: (suiteId: string) => void;
  readonly onPinLatestSuite?: (suiteId: string, behindKeys: string[]) => void;
  readonly onShowSuite?: (suiteId: string) => void;
  readonly onDeleteTag?: (tagId: string) => void;
  readonly readOnly?: boolean;
  readonly busy?: boolean;
}

interface PendingDeleteTarget {
  readonly kind: "suite" | "tag";
  readonly id: string;
  readonly name: string;
}

interface SubmissionState {
  readonly pending: boolean;
  readonly error: string | null;
}

const IDLE_SUBMISSION: SubmissionState = { pending: false, error: null };

function formatScenarioCount(count: number): string {
  return count === 1 ? "1 scenario" : String(count) + " scenarios";
}

interface CreateSuiteRowProps {
  readonly busy: boolean;
  readonly onCreateSuite: NonNullable<TagsAndSuitesDrawerProps["onCreateSuite"]>;
  readonly onDone: () => void;
}

function CreateSuiteRow({ busy, onCreateSuite, onDone }: CreateSuiteRowProps) {
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [submission, setSubmission] =
    useState<SubmissionState>(IDLE_SUBMISSION);
  const attemptRef = useRef(0);
  const disabled = busy || submission.pending;

  const handleSubmit = async () => {
    const trimmedName = name.trim();
    if (!trimmedName || disabled) return;
    const attemptId = ++attemptRef.current;
    setSubmission({ pending: true, error: null });
    try {
      const result = await onCreateSuite({
        name: trimmedName,
        description: description.trim(),
      });
      if (attemptRef.current !== attemptId) return;
      if (typeof result === "string") {
        setSubmission({ pending: false, error: result });
        return;
      }
      if (result === false) {
        setSubmission(IDLE_SUBMISSION);
        return;
      }
      onDone();
    } catch (err) {
      if (attemptRef.current !== attemptId) return;
      setSubmission({
        pending: false,
        error: namedSuiteErrorMessage(err, "Couldn't create suite. Try again"),
      });
    }
  };

  return (
    <Stack
      direction="row"
      spacing={1}
      alignItems="flex-start"
      sx={{ mb: 1.25, flexWrap: "wrap", rowGap: 1 }}
    >
      <TextField
        size="small"
        autoFocus
        placeholder="New suite name"
        value={name}
        disabled={disabled}
        error={Boolean(submission.error)}
        helperText={submission.error ?? undefined}
        inputProps={{
          "aria-label": "New suite name",
          maxLength: NAMED_SUITE_NAME_MAX_LENGTH,
        }}
        onChange={(event) => {
          setName(event.target.value);
          if (submission.error) setSubmission(IDLE_SUBMISSION);
        }}
        onKeyDown={(event) => {
          if (event.key === "Enter") {
            event.preventDefault();
            void handleSubmit();
          }
        }}
        sx={{ flex: "1 1 180px" }}
      />
      <TextField
        size="small"
        placeholder="Description (optional)"
        value={description}
        disabled={disabled}
        onChange={(event) => setDescription(event.target.value)}
        sx={{ flex: "1 1 180px" }}
      />
      <Button
        size="small"
        variant="contained"
        color="primary"
        disabled={!name.trim() || disabled}
        onClick={() => void handleSubmit()}
        sx={{ flexShrink: 0, whiteSpace: "nowrap", mt: 0.25 }}
      >
        Create suite
      </Button>
    </Stack>
  );
}

interface RenameSuiteRowProps {
  readonly suite: NamedSuite;
  readonly busy: boolean;
  readonly onRenameSuite?: TagsAndSuitesDrawerProps["onRenameSuite"];
  readonly onClose: () => void;
}

function RenameSuiteRow({
  suite,
  busy,
  onRenameSuite,
  onClose,
}: RenameSuiteRowProps) {
  const [draft, setDraft] = useState(suite.name);
  const [submission, setSubmission] =
    useState<SubmissionState>(IDLE_SUBMISSION);
  const attemptRef = useRef(0);
  const disabled = busy || submission.pending;

  const handleSave = async () => {
    const trimmedName = draft.trim();
    if (!trimmedName || disabled) return;
    if (trimmedName === suite.name || !onRenameSuite) {
      onClose();
      return;
    }
    const attemptId = ++attemptRef.current;
    setSubmission({ pending: true, error: null });
    try {
      const result = await onRenameSuite(suite.id, trimmedName);
      if (attemptRef.current !== attemptId) return;
      if (typeof result === "string") {
        setSubmission({ pending: false, error: result });
        return;
      }
      if (result === false) {
        setSubmission(IDLE_SUBMISSION);
        return;
      }
      onClose();
    } catch (err) {
      if (attemptRef.current !== attemptId) return;
      setSubmission({
        pending: false,
        error: namedSuiteErrorMessage(err, "Couldn't rename suite. Try again"),
      });
    }
  };

  return (
    <Stack
      direction="row"
      spacing={0.75}
      alignItems="flex-start"
      sx={{ flex: 1, minWidth: 160 }}
    >
      <TextField
        size="small"
        autoFocus
        fullWidth
        disabled={disabled}
        error={Boolean(submission.error)}
        helperText={submission.error ?? undefined}
        inputProps={{
          "aria-label": "Suite name",
          maxLength: NAMED_SUITE_NAME_MAX_LENGTH,
        }}
        value={draft}
        onChange={(event) => {
          setDraft(event.target.value);
          if (submission.error) setSubmission(IDLE_SUBMISSION);
        }}
        onKeyDown={(event) => {
          if (event.key === "Enter") {
            event.preventDefault();
            void handleSave();
          } else if (event.key === "Escape") {
            onClose();
          }
        }}
      />
      <Button
        size="small"
        variant="contained"
        color="primary"
        disabled={!draft.trim() || disabled}
        onClick={() => void handleSave()}
        sx={{ mt: 0.25 }}
      >
        Save
      </Button>
      <Button
        size="small"
        color="inherit"
        disabled={disabled}
        onClick={onClose}
        sx={{ mt: 0.25 }}
      >
        Cancel
      </Button>
    </Stack>
  );
}

export default function TagsAndSuitesDrawer({
  open,
  onClose,
  defaultTab = TAGS_AND_SUITES_TAB.SUITES,
  suites,
  tags,
  onCreateSuite,
  onRenameSuite,
  onDeleteSuite,
  onPinLatestSuite,
  onShowSuite,
  onDeleteTag,
  readOnly = false,
  busy = false,
}: TagsAndSuitesDrawerProps) {
  const [activeTab, setActiveTab] = useState<TagsAndSuitesTab>(defaultTab);
  const [createFormOpen, setCreateFormOpen] = useState(false);
  const [expandedSuiteIds, setExpandedSuiteIds] = useState<ReadonlySet<string>>(
    () => new Set(),
  );
  const [renamingSuiteId, setRenamingSuiteId] = useState<string | null>(null);
  const [pendingDelete, setPendingDelete] =
    useState<PendingDeleteTarget | null>(null);

  const resetForNextOpen = () => {
    setActiveTab(defaultTab);
    setCreateFormOpen(false);
    setRenamingSuiteId(null);
  };

  const toggleSuiteExpanded = (suiteId: string) => {
    setExpandedSuiteIds((previous) => {
      const next = new Set(previous);
      if (next.has(suiteId)) {
        next.delete(suiteId);
      } else {
        next.add(suiteId);
      }
      return next;
    });
  };

  const handleConfirmDelete = () => {
    if (!pendingDelete) return;
    if (pendingDelete.kind === "suite") {
      onDeleteSuite?.(pendingDelete.id);
    } else {
      onDeleteTag?.(pendingDelete.id);
    }
    setPendingDelete(null);
  };

  const dialogTitle =
    activeTab === TAGS_AND_SUITES_TAB.SUITES ? "Suites" : "Tags";

  const deleteDialogTitle = pendingDelete
    ? pendingDelete.kind === "suite"
      ? "Delete suite " + pendingDelete.name + "?"
      : "Delete tag " + pendingDelete.name + "?"
    : "";

  const deleteDialogContent = pendingDelete
    ? pendingDelete.kind === "suite"
      ? "Deleting a suite keeps all of its scenarios and past run records."
      : "Removes this tag from every scenario. Scenarios themselves stay in the environment."
    : "";

  return (
    <>
      <ClosableDialog
        open={open}
        onClose={onClose}
        TransitionProps={{ onExited: resetForNextOpen }}
        fullWidth
        maxWidth={false}
        PaperProps={{
          "aria-label": dialogTitle,
          sx: { maxWidth: 640, p: 2.5 },
        }}
      >
        <Typography sx={{ typography: "m2", fontWeight: 600, pr: 4 }}>
          {dialogTitle}
        </Typography>

        <Box
          sx={{
            mt: 1,
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          <Tabs
            value={activeTab}
            onChange={(_event, nextTab: TagsAndSuitesTab) =>
              setActiveTab(nextTab)
            }
          >
            <Tab
              value={TAGS_AND_SUITES_TAB.SUITES}
              label={"Suites (" + String(suites.length) + ")"}
            />
            <Tab
              value={TAGS_AND_SUITES_TAB.TAGS}
              label={"Tags (" + String(tags.length) + ")"}
            />
          </Tabs>
        </Box>

        <Box sx={{ mt: 1.5, maxHeight: "65vh", overflowY: "auto" }}>
          {activeTab === TAGS_AND_SUITES_TAB.SUITES && (
            <Box>
              <Stack
                direction="row"
                alignItems="center"
                justifyContent="space-between"
                spacing={1}
                sx={{ mb: 0.75 }}
              >
                <Typography
                  sx={{
                    typography: "s3",
                    fontWeight: 600,
                    color: "text.tertiary",
                  }}
                >
                  Suites — select scenarios for a run
                </Typography>

                {!readOnly && onCreateSuite && (
                  <Button
                    size="small"
                    variant="outlined"
                    color="inherit"
                    disabled={busy}
                    startIcon={<Iconify icon="solar:add-linear" width={13} />}
                    onClick={() => setCreateFormOpen((previous) => !previous)}
                    sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
                  >
                    New suite
                  </Button>
                )}
              </Stack>

              {createFormOpen && !readOnly && onCreateSuite && (
                <CreateSuiteRow
                  busy={busy}
                  onCreateSuite={onCreateSuite}
                  onDone={() => setCreateFormOpen(false)}
                />
              )}

              <Box
                sx={{
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: "6px",
                  overflow: "clip",
                }}
              >
                {suites.length === 0 && (
                  <Typography
                    sx={{
                      typography: "s2",
                      color: "text.secondary",
                      px: 1.5,
                      py: 1.5,
                    }}
                  >
                    No suites yet. Select scenarios and choose Add to suite, for
                    example Refund release gate or Smoke.
                  </Typography>
                )}

                {suites.map((suite) => {
                  const behindKeys = behindLatestKeysOf(suite);
                  const isExpanded = expandedSuiteIds.has(suite.id);
                  const isRenaming = renamingSuiteId === suite.id;

                  return (
                    <Box
                      key={suite.id}
                      sx={{
                        "& + &": {
                          borderTop: "1px solid",
                          borderColor: "divider",
                        },
                      }}
                    >
                      <Stack
                        direction="row"
                        spacing={1}
                        alignItems="center"
                        sx={{ minHeight: 40, px: 1.5, py: 0.75 }}
                      >
                        <Iconify
                          icon="solar:folder-linear"
                          width={14}
                          sx={{ color: "text.secondary", flexShrink: 0 }}
                        />

                        {isRenaming ? (
                          <RenameSuiteRow
                            key={suite.id}
                            suite={suite}
                            busy={busy}
                            onRenameSuite={onRenameSuite}
                            onClose={() => setRenamingSuiteId(null)}
                          />
                        ) : (
                          <>
                            <Stack
                              direction="row"
                              spacing={0.75}
                              alignItems="center"
                              sx={{ flex: 1, minWidth: 0 }}
                            >
                              <Typography
                                noWrap
                                sx={{ typography: "s2", fontWeight: 600 }}
                              >
                                {suite.name}
                              </Typography>
                              <VersionBadge
                                label={"v" + String(suite.version)}
                              />
                              {behindKeys.length > 0 && (
                                <VersionBadge
                                  label={
                                    String(behindKeys.length) + " behind latest"
                                  }
                                  role="warning"
                                />
                              )}
                            </Stack>

                            <Typography
                              noWrap
                              sx={{
                                typography: "s3",
                                color: "text.tertiary",
                                flexShrink: 0,
                              }}
                            >
                              {formatScenarioCount(suite.scenario_keys.length)}
                            </Typography>

                            <Stack
                              direction="row"
                              spacing={0.5}
                              alignItems="center"
                              sx={{ flexShrink: 0 }}
                            >
                              {!readOnly &&
                                behindKeys.length > 0 &&
                                onPinLatestSuite && (
                                  <Button
                                    size="small"
                                    variant="outlined"
                                    color="inherit"
                                    disabled={busy}
                                    onClick={() =>
                                      onPinLatestSuite(suite.id, behindKeys)
                                    }
                                    sx={{ whiteSpace: "nowrap" }}
                                  >
                                    Pin latest
                                  </Button>
                                )}

                              {onShowSuite && (
                                <Button
                                  size="small"
                                  variant="outlined"
                                  color="inherit"
                                  onClick={() => {
                                    onShowSuite(suite.id);
                                    onClose();
                                  }}
                                >
                                  Show
                                </Button>
                              )}

                              {!readOnly && onRenameSuite && (
                                <Tooltip
                                  arrow
                                  describeChild
                                  title="Rename suite"
                                >
                                  <IconButton
                                    size="small"
                                    disabled={busy}
                                    aria-label={"Rename " + suite.name}
                                    onClick={() => setRenamingSuiteId(suite.id)}
                                  >
                                    <Iconify
                                      icon="solar:pen-2-linear"
                                      width={14}
                                      sx={{ color: "text.tertiary" }}
                                    />
                                  </IconButton>
                                </Tooltip>
                              )}

                              {!readOnly && onDeleteSuite && (
                                <Tooltip
                                  arrow
                                  describeChild
                                  title="Delete suite"
                                >
                                  <IconButton
                                    size="small"
                                    disabled={busy}
                                    aria-label={"Delete suite " + suite.name}
                                    onClick={() =>
                                      setPendingDelete({
                                        kind: "suite",
                                        id: suite.id,
                                        name: suite.name,
                                      })
                                    }
                                  >
                                    <Iconify
                                      icon="solar:trash-bin-trash-linear"
                                      width={14}
                                      sx={{ color: "text.tertiary" }}
                                    />
                                  </IconButton>
                                </Tooltip>
                              )}

                              <IconButton
                                size="small"
                                aria-label={"Toggle members for " + suite.name}
                                aria-expanded={isExpanded}
                                onClick={() => toggleSuiteExpanded(suite.id)}
                              >
                                <Iconify
                                  icon={
                                    isExpanded
                                      ? "solar:alt-arrow-up-linear"
                                      : "solar:alt-arrow-down-linear"
                                  }
                                  width={13}
                                  sx={{ color: "text.tertiary" }}
                                />
                              </IconButton>
                            </Stack>
                          </>
                        )}
                      </Stack>

                      {isExpanded && (
                        <Box
                          sx={{
                            px: 2,
                            py: 1,
                            bgcolor: "background.neutral",
                            borderTop: "1px solid",
                            borderColor: "divider",
                          }}
                        >
                          {suite.description && (
                            <Typography
                              sx={{
                                typography: "s3",
                                color: "text.secondary",
                                mb: 0.75,
                              }}
                            >
                              {suite.description}
                            </Typography>
                          )}

                          {suite.scenario_keys.length === 0 ? (
                            <Typography
                              sx={{
                                typography: "s3",
                                color: "text.tertiary",
                              }}
                            >
                              No scenarios pinned in this suite yet.
                            </Typography>
                          ) : (
                            <Stack spacing={0.75}>
                              {suite.scenario_keys.map((scenarioKey) => {
                                const revisionInfo = suite.revs[scenarioKey];
                                const revisionLabel =
                                  revisionInfo?.revision !== null &&
                                  revisionInfo?.revision !== undefined
                                    ? "v" + String(revisionInfo.revision)
                                    : "Unpinned";
                                const isBehind =
                                  revisionInfo?.behind_latest === true;

                                return (
                                  <Stack
                                    key={scenarioKey}
                                    direction="row"
                                    spacing={1}
                                    alignItems="center"
                                  >
                                    <Typography
                                      noWrap
                                      sx={{
                                        typography: "s3",
                                        color: "text.primary",
                                        flex: 1,
                                        minWidth: 0,
                                      }}
                                    >
                                      {scenarioKey}
                                    </Typography>
                                    <VersionBadge label={revisionLabel} />
                                    {isBehind && (
                                      <VersionBadge
                                        label="Behind latest"
                                        role="warning"
                                      />
                                    )}
                                    {!readOnly &&
                                      isBehind &&
                                      onPinLatestSuite && (
                                        <Button
                                          size="small"
                                          variant="outlined"
                                          color="inherit"
                                          disabled={busy}
                                          onClick={() =>
                                            onPinLatestSuite(suite.id, [
                                              scenarioKey,
                                            ])
                                          }
                                        >
                                          Pin
                                        </Button>
                                      )}
                                  </Stack>
                                );
                              })}
                            </Stack>
                          )}
                        </Box>
                      )}
                    </Box>
                  );
                })}
              </Box>

              <Typography
                sx={{ typography: "s3", color: "text.tertiary", mt: 1.25 }}
              >
                A suite is an exact set of scenarios and tracks when any member
                changes since it was pinned. Runs execute the current revisions
                of those scenarios; deleting a suite keeps its scenarios and
                past runs.
              </Typography>
            </Box>
          )}

          {activeTab === TAGS_AND_SUITES_TAB.TAGS && (
            <Box>
              <Typography
                sx={{
                  typography: "s3",
                  fontWeight: 600,
                  color: "text.tertiary",
                  mb: 0.75,
                }}
              >
                Tags — describe and filter
              </Typography>

              <Box
                sx={{
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: "6px",
                  overflow: "clip",
                }}
              >
                {tags.length === 0 && (
                  <Typography
                    sx={{
                      typography: "s2",
                      color: "text.secondary",
                      px: 1.5,
                      py: 1.5,
                    }}
                  >
                    No tags yet. Add one from a scenario row or via Organise →
                    Tag….
                  </Typography>
                )}

                {tags.map((tag) => (
                  <Stack
                    key={tag.id}
                    direction="row"
                    spacing={1}
                    alignItems="center"
                    sx={{
                      minHeight: 40,
                      px: 1.5,
                      py: 0.75,
                      "& + &": {
                        borderTop: "1px solid",
                        borderColor: "divider",
                      },
                    }}
                  >
                    <Box sx={{ flex: 1, minWidth: 0 }}>
                      <TagChip tag={tag.name} />
                    </Box>

                    {typeof tag.count === "number" && (
                      <Typography
                        sx={{
                          typography: "s3",
                          color: "text.tertiary",
                          minWidth: 24,
                          textAlign: "right",
                        }}
                      >
                        {tag.count}
                      </Typography>
                    )}

                    {!readOnly && onDeleteTag && (
                      <Tooltip arrow describeChild title="Delete tag">
                        <IconButton
                          size="small"
                          disabled={busy}
                          aria-label={"Delete tag " + tag.name}
                          onClick={() =>
                            setPendingDelete({
                              kind: "tag",
                              id: tag.id,
                              name: tag.name,
                            })
                          }
                        >
                          <Iconify
                            icon="solar:trash-bin-trash-linear"
                            width={14}
                            sx={{ color: "text.tertiary" }}
                          />
                        </IconButton>
                      </Tooltip>
                    )}
                  </Stack>
                ))}
              </Box>

              <Typography
                sx={{ typography: "s3", color: "text.tertiary", mt: 1.25 }}
              >
                Tags describe and filter scenarios; they never decide what runs.
                Deleting a tag removes it from every scenario; scenarios
                themselves stay.
              </Typography>
            </Box>
          )}
        </Box>
      </ClosableDialog>

      <ConfirmDialog
        open={Boolean(pendingDelete)}
        onClose={() => setPendingDelete(null)}
        PaperProps={{ "aria-label": deleteDialogTitle, sx: { maxWidth: 400 } }}
        title={deleteDialogTitle}
        content={deleteDialogContent}
        action={
          <Button
            size="small"
            variant="contained"
            color="error"
            disabled={busy}
            onClick={handleConfirmDelete}
          >
            Delete
          </Button>
        }
      />
    </>
  );
}

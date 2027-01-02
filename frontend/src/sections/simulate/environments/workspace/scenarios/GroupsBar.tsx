import type { KeyboardEvent, MouseEvent } from "react";
import { useRef, useState } from "react";
import {
  Box,
  Button,
  ButtonBase,
  Popover,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";

import Iconify from "src/components/iconify";
import {
  NAMED_SUITE_NAME_MAX_LENGTH,
  behindLatestKeysOf,
  namedSuiteErrorMessage,
  type NamedSuite,
} from "src/api/simulate-environments/namedSuites";

export interface GroupsBarProps {
  readonly suites: readonly NamedSuite[];
  readonly totalCount: number;
  readonly activeSuiteId: string | null;
  readonly onSelect: (suiteId: string | null) => void;
  // Resolves to false or an error message string when creation fails, so the
  // popover stays open and renders the error inline on the name input.
  readonly onCreate: (
    name: string,
  ) => Promise<boolean | string | void> | boolean | string | void;
  readonly onPinLatest?: (suite: NamedSuite, behindKeys: string[]) => void;
  readonly onRunSuite?: (suite: NamedSuite) => void;
  readonly onOpenManager?: () => void;
  readonly selectedCount?: number;
  readonly filteredCount?: number;
  readonly readOnly?: boolean;
  readonly creating?: boolean;
}

const pillSx = (active: boolean) => ({
  px: 1,
  height: 24,
  borderRadius: "6px",
  border: "1px solid",
  borderColor: active ? "divider" : "transparent",
  bgcolor: active ? "action.selected" : "transparent",
  typography: "s3",
  fontWeight: active ? 500 : 400,
  color: active ? "text.primary" : "text.secondary",
  gap: 0.5,
  flexShrink: 0,
  display: "inline-flex",
  alignItems: "center",
  "&:hover": { bgcolor: "action.hover", color: "text.primary" },
});

function formatCreateHelperText(
  selectedCount: number,
  filteredCount: number,
): string {
  if (selectedCount > 0) {
    const noun = selectedCount === 1 ? "scenario" : "scenarios";
    return `Starts with the ${selectedCount} selected ${noun}, tracking changes against their current revisions.`;
  }
  if (filteredCount > 0) {
    const noun = filteredCount === 1 ? "scenario" : "scenarios";
    return `Saves the ${filteredCount} ${noun} your filter shows, as they are now. Scenarios that match later don't join by themselves.`;
  }
  return "Starts empty. Select scenarios and choose Organise → Add to suite, or filter the list first.";
}

interface CreateSuitePopoverProps {
  readonly anchorEl: HTMLElement | null;
  readonly helperText: string;
  readonly creating: boolean;
  readonly onCreate: GroupsBarProps["onCreate"];
  readonly onClose: () => void;
}

interface SubmissionState {
  readonly pending: boolean;
  readonly error: string | null;
}

const IDLE_SUBMISSION: SubmissionState = { pending: false, error: null };

function CreateSuitePopover({
  anchorEl,
  helperText,
  creating,
  onCreate,
  onClose,
}: CreateSuitePopoverProps) {
  const [draftName, setDraftName] = useState("");
  const [submission, setSubmission] =
    useState<SubmissionState>(IDLE_SUBMISSION);
  const attemptRef = useRef(0);
  const busy = creating || submission.pending;

  const closeAndReset = () => {
    attemptRef.current += 1;
    setDraftName("");
    setSubmission(IDLE_SUBMISSION);
    onClose();
  };

  const handleSubmitCreate = async () => {
    const trimmed = draftName.trim();
    if (!trimmed || busy) return;
    const attemptId = ++attemptRef.current;
    setSubmission({ pending: true, error: null });
    try {
      const result = await onCreate(trimmed);
      if (attemptRef.current !== attemptId) return;
      if (typeof result === "string") {
        setSubmission({ pending: false, error: result });
        return;
      }
      if (result === false) {
        setSubmission(IDLE_SUBMISSION);
        return;
      }
      closeAndReset();
    } catch (err) {
      if (attemptRef.current !== attemptId) return;
      setSubmission({
        pending: false,
        error: namedSuiteErrorMessage(err, "Couldn't create suite. Try again"),
      });
    }
  };

  const handleInputKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.key === "Enter") {
      event.preventDefault();
      void handleSubmitCreate();
    }
  };

  return (
    <Popover
      open={Boolean(anchorEl)}
      anchorEl={anchorEl}
      onClose={busy ? undefined : closeAndReset}
      anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
      slotProps={{
        paper: {
          sx: {
            p: 1.5,
            width: 300,
            mt: 0.5,
            borderRadius: "8px",
            bgcolor: "background.paper",
            backgroundImage: "none",
          },
        },
      }}
    >
      <Typography sx={{ typography: "s1", fontWeight: 600, mb: 0.75 }}>
        New suite
      </Typography>
      <TextField
        size="small"
        autoFocus
        fullWidth
        placeholder="Refund release gate"
        value={draftName}
        disabled={busy}
        error={Boolean(submission.error)}
        helperText={submission.error ?? undefined}
        inputProps={{
          "aria-label": "New suite name",
          maxLength: NAMED_SUITE_NAME_MAX_LENGTH,
        }}
        onChange={(event) => {
          setDraftName(event.target.value);
          if (submission.error) setSubmission(IDLE_SUBMISSION);
        }}
        onKeyDown={handleInputKeyDown}
      />
      <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 0.75 }}>
        {helperText}
      </Typography>
      <Stack
        direction="row"
        justifyContent="flex-end"
        spacing={1}
        sx={{ mt: 1.25 }}
      >
        <Button
          size="small"
          color="inherit"
          disabled={busy}
          onClick={closeAndReset}
        >
          Cancel
        </Button>
        <Button
          size="small"
          variant="contained"
          color="primary"
          disabled={!draftName.trim() || busy}
          onClick={() => void handleSubmitCreate()}
        >
          Create suite
        </Button>
      </Stack>
    </Popover>
  );
}

export default function GroupsBar({
  suites,
  totalCount,
  activeSuiteId,
  onSelect,
  onCreate,
  onPinLatest,
  onRunSuite,
  selectedCount = 0,
  filteredCount = 0,
  readOnly = false,
  creating = false,
}: GroupsBarProps) {
  const [popoverAnchor, setPopoverAnchor] = useState<HTMLElement | null>(null);

  const activeSuite =
    activeSuiteId !== null
      ? suites.find((suite) => suite.id === activeSuiteId) ?? null
      : null;
  const activeBehindKeys = activeSuite ? behindLatestKeysOf(activeSuite) : [];

  const handleOpenPopover = (event: MouseEvent<HTMLButtonElement>) => {
    setPopoverAnchor(event.currentTarget);
  };

  const createButtonLabel =
    selectedCount === 0 && filteredCount > 0 && !activeSuite
      ? `Save ${filteredCount} as suite`
      : "New suite";

  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={0.75}
      data-testid="scenarios-suites-bar"
      sx={{ mb: 1.25, flexWrap: "wrap", rowGap: 0.75 }}
    >
      <Typography sx={{ typography: "s3", color: "text.tertiary", mr: 0.25 }}>
        Suites
      </Typography>

      <ButtonBase
        aria-pressed={activeSuite === null}
        onClick={() => onSelect(null)}
        sx={pillSx(activeSuite === null)}
      >
        <Box component="span">All scenarios</Box>
        <Box component="span" sx={{ color: "text.tertiary" }}>
          {totalCount}
        </Box>
      </ButtonBase>

      {suites.map((suite) => {
        const isActive = activeSuite?.id === suite.id;
        const behindKeys = behindLatestKeysOf(suite);
        const behindCount = behindKeys.length;
        const pillTooltip =
          behindCount > 0
            ? `${suite.name} · v${suite.version} · ${behindCount} ${behindCount === 1 ? "scenario" : "scenarios"} edited since pinned`
            : `${suite.name} · v${suite.version}`;

        return (
          <Tooltip key={suite.id} arrow describeChild title={pillTooltip}>
            <ButtonBase
              aria-pressed={isActive}
              onClick={() => onSelect(isActive ? null : suite.id)}
              sx={pillSx(isActive)}
            >
              <Iconify
                icon="solar:folder-linear"
                width={13}
                sx={{ color: "text.secondary", flexShrink: 0 }}
              />
              <Box component="span">{suite.name}</Box>
              <Box component="span" sx={{ color: "text.tertiary" }}>
                {suite.scenario_keys.length}
              </Box>
              {behindCount > 0 && (
                <Box
                  component="span"
                  data-testid={`suite-behind-badge-${suite.id}`}
                  sx={{
                    px: 0.5,
                    borderRadius: "4px",
                    bgcolor: "status.warning.bg",
                    color: "status.warning.fg",
                    typography: "s3",
                    fontWeight: 500,
                    lineHeight: 1.4,
                  }}
                >
                  {`${behindCount} newer`}
                </Box>
              )}
            </ButtonBase>
          </Tooltip>
        );
      })}

      {!readOnly && (
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={handleOpenPopover}
          startIcon={<Iconify icon="solar:add-linear" width={13} />}
          sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
        >
          {createButtonLabel}
        </Button>
      )}

      <Box sx={{ flex: 1 }} />

      {activeSuite && activeBehindKeys.length > 0 && (
        <Stack
          direction="row"
          alignItems="center"
          spacing={0.75}
          sx={{ flexShrink: 0 }}
        >
          <Typography sx={{ typography: "s3", color: "status.warning.fg" }}>
            {`${activeBehindKeys.length} newer than v${activeSuite.version}`}
          </Typography>
          {!readOnly && onPinLatest && (
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              onClick={() => onPinLatest(activeSuite, activeBehindKeys)}
              sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
            >
              Pin latest
            </Button>
          )}
        </Stack>
      )}

      {activeSuite && onRunSuite && (
        <Tooltip
          arrow
          describeChild
          title="Runs this suite's scenarios at their current revisions."
        >
          <Box component="span" sx={{ display: "inline-flex", flexShrink: 0 }}>
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled={readOnly || activeSuite.scenario_keys.length === 0}
              onClick={() => onRunSuite(activeSuite)}
              startIcon={<Iconify icon="solar:play-bold" width={13} />}
              sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
            >
              {"Run " + activeSuite.name}
            </Button>
          </Box>
        </Tooltip>
      )}

      <CreateSuitePopover
        anchorEl={popoverAnchor}
        helperText={formatCreateHelperText(
          selectedCount,
          activeSuite ? 0 : filteredCount,
        )}
        creating={creating}
        onCreate={onCreate}
        onClose={() => setPopoverAnchor(null)}
      />
    </Stack>
  );
}

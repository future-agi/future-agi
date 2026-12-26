import { useState, type KeyboardEvent } from "react";
import {
  Autocomplete,
  Box,
  Button,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useSnackbar } from "notistack";
import { ClosableDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import {
  NAMED_SUITE_NAME_MAX_LENGTH,
  useCreateNamedSuite,
  useDeleteNamedSuite,
  useUpdateNamedSuite,
  type NamedSuite,
} from "src/api/simulate-environments/namedSuites";

export interface BulkSuitePopoverProps {
  readonly envId: string;
  readonly anchorEl: HTMLElement | null;
  readonly suites: readonly NamedSuite[];
  readonly loading?: boolean;
  readonly count: number;
  readonly resolveKeys: () => Promise<Array<string | null | undefined>>;
  readonly onClose: () => void;
  readonly onDone?: () => void;
  readonly onSelectSuite?: (suiteId: string) => void;
}

function formatScenarioCount(count: number): string {
  return count === 1 ? "1 scenario" : String(count) + " scenarios";
}

function shellQuote(value: string): string {
  return "'" + value.replace(/'/g, "'\\''") + "'";
}

export default function BulkSuitePopover({
  envId,
  anchorEl,
  suites,
  loading = false,
  count,
  resolveKeys,
  onClose,
  onDone,
  onSelectSuite,
}: BulkSuitePopoverProps) {
  const { enqueueSnackbar, closeSnackbar } = useSnackbar();
  const [suiteNameInput, setSuiteNameInput] = useState("");
  const [popupOpen, setPopupOpen] = useState(false);
  const [highlightedOption, setHighlightedOption] = useState<string | null>(
    null,
  );
  const [copiedCommand, setCopiedCommand] = useState(false);
  // Reading the selection comes before the save, so it counts as busy too.
  const [readingKeys, setReadingKeys] = useState(false);
  const createSuite = useCreateNamedSuite(envId);
  const updateSuite = useUpdateNamedSuite(envId);
  const deleteSuite = useDeleteNamedSuite(envId);
  const open = Boolean(anchorEl);
  const busy =
    readingKeys ||
    createSuite.isPending ||
    updateSuite.isPending ||
    deleteSuite.isPending;
  const trimmedName = suiteNameInput.trim();
  const submitDisabled = !trimmedName || busy || loading;
  const dialogTitle = "Add " + formatScenarioCount(count) + " to a suite";

  const handleClose = () => {
    setSuiteNameInput("");
    setPopupOpen(false);
    setHighlightedOption(null);
    setCopiedCommand(false);
    onClose();
  };

  const resolveValidKeys = async (): Promise<string[]> => {
    const rawKeys = await resolveKeys();
    return rawKeys.filter(
      (key): key is string => typeof key === "string" && key.length > 0,
    );
  };

  const handleSubmit = async () => {
    if (submitDisabled) return;
    let scenarioKeys: string[];
    setReadingKeys(true);
    try {
      scenarioKeys = await resolveValidKeys();
    } catch {
      enqueueSnackbar("Couldn't update the suite. Try again", {
        variant: "error",
      });
      return;
    } finally {
      setReadingKeys(false);
    }

    if (scenarioKeys.length === 0) {
      enqueueSnackbar("No saved scenarios to add to a suite.", {
        variant: "info",
      });
      return;
    }

    const uniqueKeys = Array.from(new Set(scenarioKeys));
    const existingSuite = suites.find((suite) => suite.name === trimmedName);

    if (existingSuite) {
      const existingSet = new Set(existingSuite.scenario_keys);
      const changedKeys = uniqueKeys.filter((key) => !existingSet.has(key));

      if (changedKeys.length === 0) {
        enqueueSnackbar(
          (uniqueKeys.length === 1
            ? "Selected scenario is already in "
            : "All selected scenarios are already in ") +
            existingSuite.name +
            ".",
          {
            variant: "info",
            action: onSelectSuite
              ? (snackbarKey) => (
                  <Button
                    size="small"
                    variant="outlined"
                    color="inherit"
                    onClick={() => {
                      closeSnackbar(snackbarKey);
                      onSelectSuite(existingSuite.id);
                    }}
                  >
                    View suite
                  </Button>
                )
              : undefined,
          },
        );
        handleClose();
        onDone?.();
        return;
      }

      updateSuite.mutate(
        { suiteId: existingSuite.id, add_keys: uniqueKeys },
        {
          onSuccess: () => {
            enqueueSnackbar(
              formatScenarioCount(changedKeys.length) +
                " added to " +
                existingSuite.name +
                ".",
              {
                variant: "success",
                action: (snackbarKey) => (
                  <Stack direction="row" spacing={0.75}>
                    <Button
                      size="small"
                      variant="outlined"
                      color="inherit"
                      onClick={async () => {
                        closeSnackbar(snackbarKey);
                        try {
                          await updateSuite.mutateAsync({
                            suiteId: existingSuite.id,
                            remove_keys: changedKeys,
                          });
                        } catch {
                          enqueueSnackbar(
                            "Couldn't undo the suite change. Try again",
                            { variant: "error" },
                          );
                        }
                      }}
                    >
                      Undo
                    </Button>
                    {onSelectSuite && (
                      <Button
                        size="small"
                        variant="outlined"
                        color="inherit"
                        onClick={() => {
                          closeSnackbar(snackbarKey);
                          onSelectSuite(existingSuite.id);
                        }}
                      >
                        View suite
                      </Button>
                    )}
                  </Stack>
                ),
              },
            );
            handleClose();
            onDone?.();
          },
          onError: () => {
            enqueueSnackbar("Couldn't update the suite. Try again", {
              variant: "error",
            });
          },
        },
      );
      return;
    }

    createSuite.mutate(
      { name: trimmedName, scenario_keys: uniqueKeys },
      {
        onSuccess: (created) => {
          enqueueSnackbar(
            formatScenarioCount(uniqueKeys.length) +
              " added to " +
              trimmedName +
              ".",
            {
              variant: "success",
              action: (snackbarKey) => (
                <Stack direction="row" spacing={0.75}>
                  <Button
                    size="small"
                    variant="outlined"
                    color="inherit"
                    onClick={async () => {
                      closeSnackbar(snackbarKey);
                      try {
                        await deleteSuite.mutateAsync({ suiteId: created.id });
                      } catch {
                        enqueueSnackbar(
                          "Couldn't undo creating the suite. Try again",
                          { variant: "error" },
                        );
                      }
                    }}
                  >
                    Undo
                  </Button>
                  {onSelectSuite && (
                    <Button
                      size="small"
                      variant="outlined"
                      color="inherit"
                      onClick={() => {
                        closeSnackbar(snackbarKey);
                        onSelectSuite(created.id);
                      }}
                    >
                      View suite
                    </Button>
                  )}
                </Stack>
              ),
            },
          );
          handleClose();
          onDone?.();
        },
        onError: () => {
          enqueueSnackbar("Couldn't create the suite. Try again", {
            variant: "error",
          });
        },
      },
    );
  };

  const handleCopyCommand = async () => {
    if (!trimmedName || !navigator?.clipboard?.writeText) return;
    let scenarioKeys: string[];
    try {
      scenarioKeys = await resolveValidKeys();
    } catch {
      return;
    }
    const keysSuffix =
      scenarioKeys.length > 0
        ? " " + scenarioKeys.map(shellQuote).join(" ")
        : "";
    const command =
      "fi sim scenarios suite add " +
      shellQuote(trimmedName) +
      " --env " +
      shellQuote(envId) +
      keysSuffix;
    try {
      await navigator.clipboard.writeText(command);
      setCopiedCommand(true);
    } catch {
      setCopiedCommand(false);
    }
  };

  const handleInputKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.key !== "Enter") return;
    // Let Autocomplete select a highlighted suggestion before submitting.
    if (popupOpen && highlightedOption !== null) return;
    event.preventDefault();
    void handleSubmit();
  };

  return (
    <ClosableDialog
      open={open}
      onClose={handleClose}
      fullWidth
      maxWidth={false}
      PaperProps={{
        "aria-label": dialogTitle,
        sx: { maxWidth: 400, p: 2.5 },
      }}
    >
      <Typography sx={{ typography: "m2", fontWeight: 600, pr: 4 }}>
        {dialogTitle}
      </Typography>

      <Typography sx={{ typography: "s2", color: "text.secondary", mt: 1 }}>
        The same scenarios, not copies. They stay in any other suite too.
      </Typography>

      <Box sx={{ mt: 1.5 }}>
        <Autocomplete
          freeSolo
          // The field takes focus on open, so the existing suites show at once.
          openOnFocus
          size="small"
          loading={loading}
          disabled={busy}
          options={suites.map((suite) => suite.name)}
          inputValue={suiteNameInput}
          onOpen={() => setPopupOpen(true)}
          onClose={() => {
            setPopupOpen(false);
            setHighlightedOption(null);
          }}
          onHighlightChange={(_event, option) => {
            setHighlightedOption(typeof option === "string" ? option : null);
          }}
          onChange={(_event, value) => {
            setHighlightedOption(null);
            if (typeof value === "string") {
              setSuiteNameInput(value);
              setCopiedCommand(false);
            }
          }}
          onInputChange={(_event, value) => {
            setSuiteNameInput(value);
            setCopiedCommand(false);
          }}
          renderInput={(params) => (
            <TextField
              {...params}
              autoFocus
              fullWidth
              placeholder="Refund release gate"
              inputProps={{
                ...params.inputProps,
                maxLength: NAMED_SUITE_NAME_MAX_LENGTH,
                "aria-label": "Suite name",
              }}
              onKeyDown={handleInputKeyDown}
            />
          )}
        />
      </Box>

      <Box sx={{ mt: 1.25 }}>
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          disabled={!trimmedName || busy}
          startIcon={
            <Iconify
              icon={
                copiedCommand
                  ? "solar:check-circle-linear"
                  : "solar:code-linear"
              }
              width={13}
            />
          }
          onClick={() => void handleCopyCommand()}
        >
          {copiedCommand ? "Copied" : "Copy as command"}
        </Button>
      </Box>

      <Stack
        direction="row"
        justifyContent="flex-end"
        spacing={1}
        sx={{ mt: 2.5 }}
      >
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          disabled={busy}
          onClick={handleClose}
        >
          Cancel
        </Button>
        <Button
          size="small"
          variant="contained"
          color="primary"
          disabled={submitDisabled}
          onClick={() => void handleSubmit()}
        >
          {"Add to suite · " + String(count)}
        </Button>
      </Stack>
    </ClosableDialog>
  );
}

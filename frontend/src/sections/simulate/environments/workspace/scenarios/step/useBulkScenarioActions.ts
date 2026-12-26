import { useSnackbar } from "notistack";
import {
  ARCHIVE_KEYS_MAX,
  VALIDATE_KEYS_MAX,
} from "src/api/simulate-environments/scenarios";
import { runnableScenarioKey } from "src/api/simulate-environments/scenarioSelection";
import {
  useBulkArchiveScenarios,
  useValidateScenarios,
} from "src/api/simulate-environments/scenariosHooks";
import { LIFECYCLE_COPY, isArchived } from "../scenarios.constants";
import useScenarioToasts from "./useScenarioToasts";
import type { ScenarioSuites } from "./useScenarioSuites";
import type {
  AmendScenarios,
  PendingBulkAction,
  PendingDelete,
  ResolveSelection,
  RunningValidation,
  ScenarioSelection,
} from "./scenariosStep.types";

const REGRESSION_SUITE_NAME = "Regression";
const NAMED_SUITE_KEYS_MAX = 500;

// The selection bar's actions that ask first: each opens a confirm whose `run` resolves the selection and changes it.
export default function useBulkScenarioActions({
  envId,
  versioningEnabled,
  sel,
  resolveSelection,
  suites: { namedSuites, createNamedSuite, updateNamedSuite },
  amend,
  runningValidation,
  setPendingDelete,
  setPendingBulkAction,
}: {
  envId: string;
  versioningEnabled: boolean;
  sel: ScenarioSelection;
  resolveSelection: ResolveSelection;
  suites: ScenarioSuites;
  amend: AmendScenarios;
  runningValidation?: RunningValidation;
  setPendingDelete: (pending: PendingDelete) => void;
  setPendingBulkAction: (pending: PendingBulkAction) => void;
}) {
  const { enqueueSnackbar } = useSnackbar();
  const { surfaceReceipts, surfaceValidationOutcome } = useScenarioToasts();
  const validateMutation = useValidateScenarios(envId);
  const bulkArchiveMutation = useBulkArchiveScenarios(envId);

  // The scenario names a bulk delete targets. Names, not ids, because the
  // amend route resolves drops by name.
  const resolveSelectionNames = () => resolveSelection((r) => r.name);

  // Bulk delete → confirm, then one drop naming the whole selection.
  const bulkDelete = () => {
    if (sel.count === 0) return;
    setPendingDelete({ count: sel.count, resolve: resolveSelectionNames });
  };

  const openBulkMustPass = (nextValue: boolean) => {
    if (sel.count === 0) return;
    const count = sel.count;
    setPendingBulkAction({
      title: nextValue
        ? `Mark ${count} ${count === 1 ? "scenario" : "scenarios"} as must-pass?`
        : `Remove must-pass from ${count} ${count === 1 ? "scenario" : "scenarios"}?`,
      description: nextValue
        ? "Failures on must-pass scenarios block a release. Does not require re-proof."
        : "These scenarios will no longer block a release.",
      confirmLabel: nextValue
        ? `Mark must-pass · ${count}`
        : `Remove must-pass · ${count}`,
      command: `set must_pass=${String(nextValue)} on ${count} selected scenarios`,
      run: async () => {
        const names = await resolveSelectionNames();
        if (!names.length) return;
        const data = await amend.mutateAsync({
          rework: false,
          changes: names.map((scenario) => ({
            op: "set_field",
            scenario,
            field: "must_pass",
            value: nextValue,
          })),
        });
        sel.clear();
        surfaceReceipts(
          data,
          nextValue
            ? `${names.length} ${names.length === 1 ? "scenario" : "scenarios"} marked must-pass`
            : `Removed must-pass from ${names.length} ${names.length === 1 ? "scenario" : "scenarios"}`,
        );
      },
    });
  };

  const validateBlockedReason =
    sel.count > VALIDATE_KEYS_MAX
      ? `Select ${VALIDATE_KEYS_MAX} or fewer scenarios to validate at once.`
      : runningValidation?.job_id
        ? LIFECYCLE_COPY.validate.heldHint
        : undefined;

  const openBulkValidate = () => {
    if (sel.count === 0 || validateBlockedReason || !envId) return;
    const count = sel.count;
    setPendingBulkAction({
      title: `Validate ${count} ${count === 1 ? "scenario" : "scenarios"}?`,
      description:
        "Runs each proof in a test sandbox, no paid run. Save waits until it finishes.",
      confirmLabel: `Validate · ${count}`,
      command: `validate ${count} selected scenarios`,
      run: async () => {
        const keys = (await resolveSelection(runnableScenarioKey)).filter(
          Boolean,
        );
        if (!keys.length) {
          enqueueSnackbar(LIFECYCLE_COPY.validate.nothing, { variant: "info" });
          return;
        }
        const response = await validateMutation.mutateAsync({ keys });
        sel.clear();
        surfaceValidationOutcome(response, keys.length);
      },
    });
  };

  const openBulkArchive = () => {
    if (sel.count === 0 || !envId) return;
    if (sel.count > ARCHIVE_KEYS_MAX) {
      enqueueSnackbar(
        `Select ${ARCHIVE_KEYS_MAX} or fewer scenarios to archive at once.`,
        { variant: "warning" },
      );
      return;
    }
    const count = sel.count;
    setPendingBulkAction({
      title: `Archive ${count} ${count === 1 ? "scenario" : "scenarios"}?`,
      description:
        "Out of new runs · kept in history. Find archived scenarios with State: Archived.",
      confirmLabel: `Archive · ${count}`,
      confirmColor: "error",
      command: `archive ${count} selected ${count === 1 ? "scenario" : "scenarios"}`,
      run: async () => {
        const keys = (await resolveSelection(runnableScenarioKey)).filter(
          Boolean,
        );
        if (!keys.length) return;
        const result = await bulkArchiveMutation.mutateAsync({
          scenarioKeys: keys,
        });
        sel.clear();
        const archivedCountResult = result.archived.length;
        const skippedCount = result.skipped.length;
        const baseText = `Archived ${archivedCountResult} ${archivedCountResult === 1 ? "scenario" : "scenarios"}`;
        enqueueSnackbar(
          skippedCount > 0 ? `${baseText} (${skippedCount} skipped)` : baseText,
          { variant: skippedCount > 0 ? "warning" : "success" },
        );
      },
    });
  };

  const openBulkPromote = () => {
    if (sel.count === 0 || !envId) return;
    const count = sel.count;
    setPendingBulkAction({
      title: `Promote ${count} ${count === 1 ? "scenario" : "scenarios"} to regression?`,
      description:
        "Marks each scenario as must-pass and adds it to the Regression suite.",
      confirmLabel: `Promote · ${count}`,
      command: `promote ${count} selected ${count === 1 ? "scenario" : "scenarios"} to regression`,
      run: async () => {
        const selectedRows = await resolveSelection((row) => ({
          name: row.name,
          key: runnableScenarioKey(row),
          dropped: row?.draft_change === "dropped",
          archived: isArchived(row),
        }));
        const promotable = selectedRows.filter(
          (item) =>
            Boolean(item.name) &&
            Boolean(item.key) &&
            !item.dropped &&
            !item.archived,
        );
        if (!promotable.length) {
          enqueueSnackbar(
            "Save unsaved scenarios before promoting them to regression.",
            { variant: "info" },
          );
          return;
        }
        const regressionSuite = versioningEnabled
          ? namedSuites.find(
              (suite) =>
                suite.name.toLowerCase() ===
                REGRESSION_SUITE_NAME.toLowerCase(),
            )
          : null;
        const projectedKeys = new Set([
          ...(regressionSuite?.scenario_keys || []),
          ...promotable.map((item) => item.key),
        ]);
        if (
          promotable.length > NAMED_SUITE_KEYS_MAX ||
          (versioningEnabled && projectedKeys.size > NAMED_SUITE_KEYS_MAX)
        ) {
          enqueueSnackbar(
            `Regression suite can hold at most ${NAMED_SUITE_KEYS_MAX} scenarios. Select fewer scenarios and try again.`,
            { variant: "error" },
          );
          return;
        }
        const data = await amend.mutateAsync({
          rework: false,
          changes: promotable.map((item) => ({
            op: "set_field",
            scenario: item.name,
            field: "must_pass",
            value: true,
          })),
        });
        const receipts = data?.receipts || [];
        const refused = receipts.filter(
          (receipt) => receipt.outcome === "refused",
        );
        const refusedNames = new Set(
          refused.map((receipt) => receipt.scenario).filter(Boolean),
        );
        const accepted =
          refused.length > 0 && refusedNames.size === 0
            ? []
            : promotable.filter((item) => !refusedNames.has(item.name));
        const acceptedKeys = accepted.map((item) => item.key);
        if (acceptedKeys.length && versioningEnabled) {
          if (regressionSuite) {
            await updateNamedSuite.mutateAsync({
              suiteId: regressionSuite.id,
              add_keys: acceptedKeys,
            });
          } else {
            await createNamedSuite.mutateAsync({
              name: REGRESSION_SUITE_NAME,
              scenario_keys: acceptedKeys,
            });
          }
        }
        if (acceptedKeys.length > 0) {
          sel.clear();
        }
        surfaceReceipts(
          data,
          `Promoted ${accepted.length} ${accepted.length === 1 ? "scenario" : "scenarios"} to regression`,
        );
      },
    });
  };

  return {
    bulkDelete,
    openBulkMustPass,
    validateBlockedReason,
    openBulkValidate,
    openBulkArchive,
    openBulkPromote,
  };
}

export type BulkScenarioActions = ReturnType<typeof useBulkScenarioActions>;

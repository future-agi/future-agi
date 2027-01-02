import { useCallback } from "react";
import { STORED_ONLY_CHECKS } from "../../constants/storedOnlyChecks";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";

import axios, { endpoints } from "src/utils/axios";

import {
  buildConfigPatch,
  guardrailsForSave,
  guardrailsWithPlaintextSecrets,
  isConfigConflict,
  isStoredChecksMap,
  postConfigPatch,
  postGuardrailsWithCredential,
  refreshAfterConfigSave,
  reportConfigWarnings,
  saveErrorMessage,
} from "../../hooks/useConfigPatch";
import {
  SavedButNotAppliedError,
  asRequestError,
  isSavedButNotApplied,
} from "../../providers/hooks/useGatewayConfig";
import {
  draftCheck,
  mapEditForSave,
  normalizeGuardrails,
  policyOwnerOf,
  RULE_TO_CATALOG,
  ruleBodyForSave,
  sectionHasChecks,
} from "../catalog/rule-model";

// The writes here report a missing plan or license themselves.
const REQUEST_CONFIG = { timeout: 30000, upgradeRefusalHandled: true };

// What every guardrail write reports: a warning when Django saved the config
// but could not push it to the gateway (`gateway_synced: false`), in the
// words every gateway config write uses ("Saved, but the gateway did not
// apply it: <gateway_warning>"), a success only when the gateway has it, and
// each warning the write came back with. A save that changed nothing sent
// nothing, and says so.
function report(result, success) {
  if (result === null) {
    enqueueSnackbar("No changes to save", { variant: "info" });
    return;
  }
  if (result?.gateway_synced === false) {
    enqueueSnackbar(new SavedButNotAppliedError(result).message, {
      variant: "warning",
    });
  } else {
    enqueueSnackbar(success, { variant: "success" });
  }
  reportConfigWarnings(result?.warnings);
}

const postGateway = (url, body, action) =>
  axios
    .post(url, body, REQUEST_CONFIG)
    .then(({ data }) => data?.result)
    .catch((err) => {
      throw asRequestError(err, action);
    });

/**
 * The writes the Guardrails page makes. A rule is switched with
 * toggle-guardrail and non-secret edits go through update-guardrail. Because
 * dev's update-guardrail does NOT encrypt partner credentials, any save that
 * carries a new plaintext credential is NEVER sent to update-guardrail: when
 * the full orgConfig is available it routes through POST /agentcc/org-configs/
 * (which encrypts credentials into AgentccGuardrailPolicy) with every other
 * section as it is active at that moment, and otherwise it refuses to save
 * unencrypted. Array-shaped policy-synced checks cannot be
 * deleted via DELETE update-guardrail (dev accepts POST only), so removal is
 * disabled for those checks and must be done on the Policies tab.
 */
export function useRuleActions({ gatewayId, saved, orgConfig = null }) {
  const queryClient = useQueryClient();
  const write = useMutation({
    mutationFn: (fn) => {
      if (!gatewayId) {
        throw new Error("No gateway is connected yet, so nothing was saved.", {
          cause: "missing_gateway",
        });
      }
      return fn();
    },
    onSuccess: (result) =>
      result === null ? undefined : refreshAfterConfigSave(queryClient),
    meta: { errorHandled: true },
  });

  // `rejectUnapplied`: an edit the gateway did not apply rejects with
  // SavedButNotAppliedError after its one warning, so the drawer that made it
  // stays open and shows why; it is never reported as an error.
  const run = useCallback(
    (fn, success, fallback, { rejectUnapplied = false } = {}) =>
      write
        .mutateAsync(fn)
        .then((result) => {
          report(result, success);
          if (rejectUnapplied && result?.gateway_synced === false) {
            throw new SavedButNotAppliedError(result);
          }
          return result;
        })
        .catch((err) => {
          if (!isSavedButNotApplied(err)) {
            enqueueSnackbar(saveErrorMessage(err, fallback), {
              variant: "error",
            });
          }
          if (isConfigConflict(err)) refreshAfterConfigSave(queryClient);
          throw err;
        }),
    [queryClient, write],
  );

  // The whole section, edited as a checks map, saved through update-config.
  const saveSection = useCallback(
    (edit, action) => {
      // A rule's switch leaves an empty `checks` beside the rules. With it, a
      // draft without the last rule equals the stored section and the removal
      // would send nothing, so an empty `checks` is left out here.
      const { checks: _noChecks, ...rulesOnly } = saved || {};
      const base = sectionHasChecks(saved) ? saved : rulesOnly;
      const normalized = normalizeGuardrails(base);
      const edited = { ...normalized, checks: edit({ ...normalized.checks }) };
      const toSave = guardrailsForSave(edited, base);
      const patch = buildConfigPatch(
        { guardrails: base },
        { guardrails: toSave },
        ["guardrails"],
      );
      const exposed = guardrailsWithPlaintextSecrets(patch.guardrails, saved);
      if (exposed.length) {
        throw new Error(
          `New credentials for ${exposed.join(", ")} can't be saved this way: they would be stored unencrypted. Nothing was saved.`,
          { cause: "guardrail_secret_unencrypted" },
        );
      }
      return postConfigPatch(gatewayId, patch, action);
    },
    [gatewayId, saved],
  );

  const saveRule = useCallback(
    ({ catalogName, meta, check, form, label = undefined }) => {
      if (STORED_ONLY_CHECKS.has(catalogName))
        return Promise.reject(new Error("This saved check is read-only."));
      if (policyOwnerOf(check))
        return Promise.reject(
          new Error(
            "Policy-owned guardrails are read-only here. Edit the owning policy instead.",
          ),
        );
      const name = label || meta?.label || catalogName;
      const body = isStoredChecksMap(saved)
        ? mapEditForSave({ check, meta, catalogName, form })
        : ruleBodyForSave({ saved, check, meta, catalogName, form });
      const exposed = body
        ? guardrailsWithPlaintextSecrets(
            { rules: [{ name: body.name, ...(body.config || {}) }] },
            saved,
          )
        : [];
      const fn = () => {
        if (body === null) return null;
        if (exposed.length) {
          if (!orgConfig) {
            throw new Error(
              `New credentials for ${exposed.join(", ")} can't be saved via update-guardrail: they would be stored unencrypted. Nothing was saved.`,
              { cause: "guardrail_secret_unencrypted" },
            );
          }
          const normalized = normalizeGuardrails(saved || {});
          const edited = {
            ...normalized,
            checks: {
              ...normalized.checks,
              [catalogName]: draftCheck(meta, form, check || {}),
            },
          };
          const toSave = guardrailsForSave(edited, saved || {});
          return postGuardrailsWithCredential(
            {
              guardrails: toSave,
              saved: orgConfig,
              changeDescription: `Update ${name} guardrail credentials`,
            },
            `Saving ${name}`,
          );
        }
        return postGateway(
          endpoints.gateway.updateGuardrail(gatewayId),
          body,
          `Saving ${name}`,
        );
      };
      return run(fn, `${name} saved`, `Could not save ${name}`, {
        rejectUnapplied: true,
      });
    },
    [gatewayId, orgConfig, run, saved],
  );

  const toggleRule = useCallback(
    (row, enabled) => {
      if (enabled && STORED_ONLY_CHECKS.has(row.id || row.ruleName))
        return Promise.reject(
          new Error("This saved check cannot be enabled here."),
        );
      if (row?.policyOwned || policyOwnerOf(row?.check))
        return Promise.reject(
          new Error(
            "Policy-owned guardrails are read-only here. Edit the owning policy instead.",
          ),
        );
      const verb = enabled ? "on" : "off";
      return run(
        () =>
          postGateway(
            endpoints.gateway.toggleGuardrail(gatewayId),
            { name: row.ruleName, enabled },
            `Turning ${row.label} ${verb}`,
          ),
        `${row.label} turned ${verb}`,
        `Could not turn ${row.label} ${verb}`,
      );
    },
    [gatewayId, run],
  );

  // Only checks-list entries tagged with `_policy` represent policy-synced
  // checks; plain `checks: [...]` (from legacy configs) and `checks: []`
  // carriers can be removed here via DELETE update-guardrail / update-config.
  const hasChecksArray = Array.isArray(saved?.checks);
  const isPolicyChecksList =
    hasChecksArray && saved.checks.some((entry) => Boolean(entry?._policy));
  const hasNonEmptyChecksArray = hasChecksArray && saved.checks.length > 0;
  const canRemoveRule = !isPolicyChecksList;

  const isRowPolicyManaged = useCallback(
    (row) => {
      if (!hasChecksArray || !row) return false;
      return saved.checks.some((entry) => {
        if (!entry?._policy || !entry?.name) return false;
        const policyName =
          typeof entry._policy_name === "string"
            ? entry._policy_name.trim()
            : "";
        if (policyName.startsWith("__")) return false;
        const catalogName = RULE_TO_CATALOG[entry.name] || entry.name;
        return (
          catalogName === row.id ||
          entry.name === row.ruleName ||
          entry.name === row.id
        );
      });
    },
    [hasChecksArray, saved],
  );

  const canRemoveRow = useCallback(
    (row) => !isRowPolicyManaged(row),
    [isRowPolicyManaged],
  );

  const removeRule = useCallback(
    (row) =>
      run(
        () => {
          if (isRowPolicyManaged(row)) {
            throw new Error(
              "Policy-managed checks cannot be removed here. Remove this check from the Policies tab.",
              { cause: "policy_managed_check_removal" },
            );
          }
          if (hasNonEmptyChecksArray) {
            return axios
              .delete(endpoints.gateway.updateGuardrail(gatewayId), {
                ...REQUEST_CONFIG,
                data: { name: row.ruleName },
              })
              .then(({ data }) => data?.result)
              .catch((err) => {
                throw asRequestError(err, `Removing ${row.label}`);
              });
          }
          return saveSection((checks) => {
            const next = { ...checks };
            delete next[row.id];
            return next;
          }, `Removing ${row.label}`);
        },
        `${row.label} removed`,
        `Could not remove ${row.label}`,
        { rejectUnapplied: true },
      ),
    [gatewayId, hasNonEmptyChecksArray, isRowPolicyManaged, run, saveSection],
  );

  const saveTimeout = useCallback(
    (timeoutMs) =>
      run(
        () =>
          postConfigPatch(
            gatewayId,
            { guardrails: { timeout_ms: timeoutMs } },
            "Saving the check timeout",
          ),
        "Check timeout saved",
        "Could not save the check timeout",
      ),
    [gatewayId, run],
  );

  return {
    saveRule,
    toggleRule,
    removeRule,
    canRemoveRule,
    canRemoveRow,
    saveTimeout,
    isSaving: write.isPending,
  };
}

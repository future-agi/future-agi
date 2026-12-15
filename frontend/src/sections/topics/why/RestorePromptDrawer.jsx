import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  Drawer,
  IconButton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { useQueryClient } from "@tanstack/react-query";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import Iconify from "src/components/iconify";
import { enqueueSnackbar } from "src/components/snackbar";
import { coveredDrawerSx, useDrawerCovered } from "src/hooks/use-drawer-stack";
import { actionErrorMessage } from "src/sections/projects/requestErrors";
import { Events, trackEvent } from "src/utils/Mixpanel";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import {
  ACTION,
  changeOf,
  comparisonFor,
  formatValue,
  metricLabel,
  setDefaultPromptVersion,
  unitOf,
  whyKeys,
} from "./whyApi";

// Restore: makes the version before the prompt that caused the change its
// template's default again, through Prompts' own Set as default, after the
// person confirms it here. Only new sessions use it, and versions pinned by
// a label stay where they are.

const isText = (value) => typeof value === "string" && value.trim() !== "";
const isNumber = (value) => typeof value === "number" && Number.isFinite(value);

/**
 * Whether this person's workspace role may change prompts, as Prompts
 * decides it (PROMPTS.UPDATE). A role not known yet holds nothing back:
 * the server has the last word.
 */
export function useCanEditPrompts() {
  const { role } = useSafeAuthContext();
  if (!role) return true;
  return Boolean(RolePermission.PROMPTS[PERMISSIONS.UPDATE][role]);
}

/**
 * The drawer's one "After restoring" row, `{ name, text }`: the number by
 * its topic or its name, now and as the sessions without the change held
 * it, "61% → ~91%". Null with no level without the change.
 */
export function restoreRow(explanation) {
  const result = explanation?.result;
  const without = comparisonFor(result, result?.cause_event_id)?.withoutValue;
  if (!isNumber(without)) return null;
  const unit = unitOf(result);
  const after = changeOf(result)?.after;
  const metric = explanation?.request?.metric ?? {};
  const topic = metric.type === "topic_measure" && isText(metric.name);
  const name = topic ? metric.name : metricLabel(explanation) || "This number";
  const estimate = `~${formatValue(without, unit)}`;
  return {
    name: `${name.charAt(0).toUpperCase()}${name.slice(1)}`,
    text: isNumber(after)
      ? `${formatValue(after, unit)} → ${estimate}`
      : estimate,
  };
}

export default function RestorePromptDrawer({
  open,
  onClose,
  plan,
  explanation,
  projectId,
  onRestored,
}) {
  const covered = useDrawerCovered(open);
  const titleId = useId();
  const queryClient = useQueryClient();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const version = plan?.restore?.version ?? "";
  const row = restoreRow(explanation);

  const close = () => {
    if (busy) return;
    setError("");
    onClose();
  };

  const restore = async () => {
    if (busy || !plan) return;
    setBusy(true);
    setError("");
    try {
      await setDefaultPromptVersion(plan.template_id, plan.restore.id);
      // Ids and fixed words only, as the page's other actions.
      trackEvent(Events.whyActionClicked, {
        project_id: projectId ?? null,
        explanation_id: explanation?.id ?? null,
        action: ACTION.RESTORE_PROMPT,
        verdict_kind: explanation?.result?.verdict?.kind ?? null,
      });
      [plan.cause?.id, plan.restore.id].filter(isText).forEach((id) => {
        queryClient.invalidateQueries({ queryKey: whyKeys.promptVersion(id) });
      });
      onRestored?.();
      enqueueSnackbar(`Restored ${version} in Prompts`, { variant: "success" });
      setBusy(false);
      onClose();
    } catch (err) {
      setBusy(false);
      setError(
        actionErrorMessage(err, { fallback: `Couldn't restore ${version}.` }),
      );
    }
  };

  return (
    <Drawer
      anchor="right"
      open={open}
      onClose={close}
      sx={coveredDrawerSx(covered)}
      PaperProps={{
        role: "dialog",
        "aria-modal": true,
        "aria-labelledby": titleId,
        sx: { width: { xs: "100%", sm: 560 }, maxWidth: "100%" },
      }}
    >
      <Stack
        gap={2.5}
        sx={{ p: 3, minHeight: 0, height: "100%", overflowY: "auto" }}
        data-testid="why-restore-drawer"
      >
        <Stack direction="row" alignItems="flex-start" gap={1}>
          <Box sx={{ flex: 1, minWidth: 0 }}>
            <Typography id={titleId} variant="m3" component="h2">
              {`Restore ${version}`}
            </Typography>
            <Typography
              variant="s1"
              sx={{ color: "text.secondary", overflowWrap: "anywhere" }}
            >
              {["Prompts", plan?.template_name].filter(isText).join(" · ")}
            </Typography>
          </Box>
          <IconButton aria-label="Close" onClick={close}>
            <Iconify icon="solar:close-linear" />
          </IconButton>
        </Stack>
        <Tooltip title="Past sessions stay as they are." describeChild>
          <Typography
            variant="s3"
            tabIndex={0}
            data-testid="why-restore-new-only"
            sx={{ color: "text.tertiary", alignSelf: "flex-start" }}
          >
            New sessions only
          </Typography>
        </Tooltip>
        {row && (
          <Stack gap={1} component="section" aria-label="After restoring">
            <Typography variant="s1" sx={{ fontWeight: 600 }}>
              After restoring
            </Typography>
            <Stack
              direction="row"
              alignItems="baseline"
              justifyContent="space-between"
              gap={2}
              data-testid="why-restore-row"
            >
              <Typography variant="s1" sx={{ minWidth: 0 }} noWrap>
                {row.name}
              </Typography>
              <Typography
                variant="s1"
                sx={{ fontVariantNumeric: "tabular-nums", flexShrink: 0 }}
              >
                {row.text}
              </Typography>
            </Stack>
          </Stack>
        )}
        <Typography variant="s1" sx={{ color: "text.secondary" }}>
          {`${version} becomes the default. Label-pinned versions stay.`}
        </Typography>
        {error && (
          <Alert severity="error" data-testid="why-restore-error">
            {error}
          </Alert>
        )}
        <Stack
          direction="row"
          justifyContent="flex-end"
          gap={1}
          sx={{ mt: "auto" }}
        >
          <Button color="inherit" disabled={busy} onClick={close}>
            Cancel
          </Button>
          <Button
            variant="contained"
            color="primary"
            disabled={busy || !plan}
            onClick={restore}
          >
            {busy ? "Restoring…" : `Restore ${version}`}
          </Button>
        </Stack>
      </Stack>
    </Drawer>
  );
}

RestorePromptDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  /**
   * The server's plan (`prompt_restore`): `{ template_id, template_name,
   * cause: { id, version }, restore: { id, version, is_default } }`.
   */
  plan: PropTypes.object,
  /** The completed explanation, for the level the row names. */
  explanation: PropTypes.object.isRequired,
  projectId: PropTypes.string,
  /** Called once Prompts made the version the default. */
  onRestored: PropTypes.func,
};

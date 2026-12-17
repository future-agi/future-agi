import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Button,
  FormControlLabel,
  Link,
  Stack,
  Switch,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import Section from "src/components/section";
import { paths } from "src/routes/paths";
import { getInlineActionErrorMessage } from "src/utils/errorUtils";
import { RouterLink } from "src/routes/components";
import { useUpdateConfig } from "../providers/hooks/useGatewayConfig";
import EventTime from "../components/EventTime";
import useCardLayout from "../components/useCardLayout";
import { EMPTY, formatCostUpperBound } from "../utils/formatters";
import CopyReference from "./CopyReference";
import { useApiKeys } from "../keys/hooks/useApiKeys";
import GatewayAdminOnly from "../components/GatewayAdminOnly";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import { budgetsEnabled, budgetsEnabledIsExplicit } from "./budgetLevels";
import { normalizeBudgets, normalizeCap } from "./admission/admissionAliases";
import { CAPS_ON_MESSAGE, UNBOUND_KEY_MESSAGE } from "./admission/capsWording";

// One cap: who it caps, its daily limit and since when it counts spend.
function CapLine({ label, cap: stored, reference }) {
  const cap = normalizeCap(stored);
  return (
    <Typography variant="body2" color="text.primary">
      {label}: {formatCostUpperBound(cap.limit)} daily —{" "}
      {cap.activated_at ? (
        <>
          counts spend admitted since{" "}
          <EventTime value={cap.activated_at} fallback={EMPTY} />
        </>
      ) : (
        "Activation unavailable; capped requests are refused."
      )}
      {reference && (
        <>
          {" "}
          <CopyReference value={reference} label={label} />
        </>
      )}
    </Typography>
  );
}
CapLine.propTypes = {
  label: PropTypes.string.isRequired,
  cap: PropTypes.any,
  reference: PropTypes.string,
};

// Key caps are named by the key's name from the key list (read only while a
// key cap shows); the raw key id stays behind Copy reference (A6).
function KeyCapLines({ gatewayId, caps }) {
  const { data: apiKeys } = useApiKeys(gatewayId, {
    meta: { errorHandled: true },
  });
  const names = new Map(
    (Array.isArray(apiKeys) ? apiKeys : [])
      .filter((key) => key?.gatewayKeyId && typeof key.name === "string")
      .map((key) => [key.gatewayKeyId, key.name.trim()]),
  );
  // A key with no name reads "API key", as on the admission policy card;
  // several such keys are numbered among themselves.
  const named = (id) => {
    const name = names.get(id);
    return name && name !== id ? name : "";
  };
  const unnamed = caps.map(([id]) => id).filter((id) => !named(id));
  return caps.map(([id, cap]) => {
    let label = `Key ${named(id)}`;
    if (!named(id))
      label =
        unnamed.length > 1 ? `API key ${unnamed.indexOf(id) + 1}` : "API key";
    return <CapLine key={id} label={label} cap={cap} reference={id} />;
  });
}
KeyCapLines.propTypes = {
  gatewayId: PropTypes.string,
  caps: PropTypes.array.isRequired,
};

// The org's budgets switch (the same budgets.enabled as Org config >
// Budgets) and whether this gateway enforces budgets at all, from the
// gateway's org_sections_enforced (absent: unknown). The switch changes the
// org's gateway config: Owner or Admin only (useGatewayAdmin).
const BudgetEnforcementCard = ({ gatewayId, budgets, sectionsEnforced }) => {
  const updateConfig = useUpdateConfig();
  const [updateError, setUpdateError] = useState("");
  const errorId = useId();
  const updateWarning = updateConfig.error?.savedButNotApplied
    ? updateConfig.error.message
    : "";
  const { canEdit } = useGatewayAdmin();
  const normalizedBudgets = normalizeBudgets(budgets);
  const enabled = budgetsEnabled(normalizedBudgets);
  const explicit = budgetsEnabledIsExplicit(normalizedBudgets);
  const admissionActive = normalizedBudgets.admission_caps_enabled === true;

  const handleToggle = (event) => {
    if (!canEdit || admissionActive || updateConfig.isPending) return;
    const next = event.target.checked;
    setUpdateError("");
    updateConfig.mutate(
      { gatewayId, config: { budgets: { enabled: next } } },
      {
        onSuccess: () =>
          enqueueSnackbar(next ? "Budgets turned on" : "Budgets turned off", {
            variant: "success",
          }),
        onError: (error) => {
          setUpdateError(
            getInlineActionErrorMessage(
              error,
              "Couldn't change budget enforcement. Try again.",
              { allowPermissionDenied: true },
            ),
          );
          enqueueSnackbar(
            `Failed to update budgets${error?.message ? `: ${error.message}` : ""}`,
            { variant: "error" },
          );
        },
      },
    );
  };

  let caption = "Off until a budget level is set or you switch it on.";
  if (explicit) {
    caption = "Set for this organization here or in Org config > Budgets.";
  } else if (enabled) {
    caption =
      "On because a budget level is set; switch it off to stop enforcing every level.";
  }
  // While caps are on the switch is locked, so the reason replaces the
  // caption (plain text, not a callout of its own).
  if (admissionActive) {
    caption = (
      <>
        Deactivate daily admission caps before turning budget enforcement off.{" "}
        <Link
          component={RouterLink}
          href={`${paths.dashboard.gateway.settings}?tab=org-config&section=budgets&focus=admission`}
        >
          Manage admission policy
        </Link>
      </>
    );
  }

  const reported = Array.isArray(sectionsEnforced);
  const notEnforced = reported && !sectionsEnforced.includes("budgets");

  // One callout at most: the notice that matters most. Any other is said as
  // plain text under it.
  const notices = [
    notEnforced && {
      severity: "error",
      text: "Not enforced on this gateway: it does not run the budget plugin, so these budgets are stored but no request is checked against them.",
    },
    explicit &&
      !enabled && {
        severity: "warning",
        text: "Budgets are off for this organization: no level below is enforced until you switch them on.",
      },
    !reported && {
      severity: "info",
      text: "Enforcement unknown: this gateway does not report which org config sections it enforces.",
    },
  ].filter(Boolean);

  const agentCaps = Object.entries(normalizedBudgets.agents || {});
  const keyCaps = Object.entries(normalizedBudgets.key_ids || {});
  // Below 640px the caps fold behind Show caps under a one-line summary, so
  // a budget level is still on the first screen.
  const compact = useCardLayout();
  const [capsOpen, setCapsOpen] = useState(false);
  const capsShown = !compact || capsOpen;
  const capCount = (count, kind) =>
    `${count} ${kind} cap${count === 1 ? "" : "s"}`;
  const capsSummary = `Daily caps are on: ${[
    agentCaps.length > 0 && capCount(agentCaps.length, "agent"),
    keyCaps.length > 0 && capCount(keyCaps.length, "key"),
  ]
    .filter(Boolean)
    .join(", ")}.`;

  return (
    <Section variant="panel">
      <Stack spacing={1.5}>
          <GatewayAdminOnly allowed={canEdit}>
            <FormControlLabel
              control={
                <Switch
                  checked={enabled}
                  onChange={handleToggle}
                  inputProps={{
                    "aria-describedby":
                      updateError || updateWarning ? errorId : undefined,
                  }}
                  disabled={
                    updateConfig.isPending || !canEdit || admissionActive
                  }
                />
              }
              label="Enforce budgets"
            />
          </GatewayAdminOnly>
          {(updateError || updateWarning) && (
            <Alert id={errorId} severity={updateError ? "error" : "warning"}>
              {updateError || updateWarning}
            </Alert>
          )}
          <Typography variant="body2" color="text.secondary">
            {caption}
          </Typography>
          {notices.length > 0 && (
            <Alert severity={notices[0].severity}>{notices[0].text}</Alert>
          )}
          {notices.slice(1).map((notice) => (
            <Typography
              key={notice.severity}
              variant="body2"
              color="text.secondary"
            >
              {notice.text}
            </Typography>
          ))}
          {admissionActive && (
            <Stack
              spacing={0.75}
              component="section"
              aria-label="Admission caps"
            >
              <Stack
                direction="row"
                alignItems="center"
                justifyContent="space-between"
                spacing={1}
              >
                <Typography
                  component="h3"
                  sx={{ fontSize: 14, fontWeight: 600, lineHeight: "20px" }}
                >
                  Daily admission caps
                </Typography>
                {compact && (
                  <Button variant="outlined"
                    size="small"
                    aria-expanded={capsOpen}
                    aria-controls="budget-caps-details"
                    onClick={() => setCapsOpen((open) => !open)}
                    sx={{ flexShrink: 0 }}
                  >
                    {capsOpen ? "Hide caps" : "Show caps"}
                  </Button>
                )}
              </Stack>
              {compact && !capsOpen && (
                <Typography
                  variant="body2"
                  color="text.secondary"
                  data-testid="budget-caps-summary"
                >
                  {capsSummary}
                </Typography>
              )}
              {capsShown && (
                <Stack spacing={0.75} id="budget-caps-details">
                  <Typography
                    variant="body2"
                    color="text.secondary"
                    data-testid="budget-caps-on-notice"
                  >
                    {CAPS_ON_MESSAGE}
                  </Typography>
                  <Typography variant="body2" color="text.secondary">
                    Daily admission caps use UTC and include BYOK model spend.
                    No historical spend is imported.
                  </Typography>
                  {/* An agent cap is named by the agent name its requests send. */}
                  {agentCaps.map(([id, cap]) => (
                    <CapLine key={id} label={`Agent ${id}`} cap={cap} />
                  ))}
                  {keyCaps.length > 0 && (
                    <KeyCapLines gatewayId={gatewayId} caps={keyCaps} />
                  )}
                  {Object.keys(normalizedBudgets.agents || {}).length > 0 && (
                    <Typography
                      variant="body2"
                      color="text.secondary"
                      data-testid="budget-unbound-key-note"
                    >
                      {UNBOUND_KEY_MESSAGE}
                    </Typography>
                  )}
                </Stack>
              )}
            </Stack>
          )}
        </Stack>
    </Section>
  );
};

BudgetEnforcementCard.propTypes = {
  gatewayId: PropTypes.string,
  budgets: PropTypes.object,
  sectionsEnforced: PropTypes.arrayOf(PropTypes.string),
};

export default BudgetEnforcementCard;

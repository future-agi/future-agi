import { type ReactNode, useEffect } from "react";
import { Box, Button, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { CreditExhaustionBanner } from "src/components/CreditExhaustionBanner";
import DisabledReason from "../../../components/DisabledReason";
import KeysNotChecked from "../../../components/KeysNotChecked";
import useSimulationAccess from "../../../hooks/useSimulationAccess";
import {
  MAX_PARALLELISM,
  isParallelismOverLimit,
} from "../../../parallelism.constants";
import { DISABLED_FALLBACK } from "../../../panels/preflightCopy";
import {
  MAX_SCENARIOS,
  isValidScenarioCount,
} from "../../../panels/scenarioCountRules";
import { sampleAgentFor, useConnectMode } from "../../connectNewAgent";
import { BTN_SX, FILL_SX, T12 } from "../../drawerStyles";
import RefusedValuesForm from "../RefusedValuesForm";
import BuildSourceFields from "../shared/BuildSourceFields";
import { FormFooter } from "./FormFooter";
import { PreflightRow } from "./PreflightRow";
import { UiOnlyNotice } from "./UiOnlyNotice";
import { ParallelRow, ScenarioRow } from "./numberRows";
import type { FormBuild } from "./panelBuild.types";
import { useUiOnlyBuild } from "./useUiOnlyBuild";

const CONNECT_NOTICE =
  "Connecting an agent here isn't wired to the API yet. Connect agent adds a sample agent to finish this setup.";

interface FormCardProps {
  intro?: ReactNode;
  children?: ReactNode;
  build: FormBuild;
  scenarioCount?: string;
  onScenarioCount: (count: string) => void;
  canRun?: boolean;
  blockedReason?: string;
  onRun: () => void;
  onSelectSubfolder?: (folder: string) => void;
  hint?: string | null;
  onBusyChange?: (busy: boolean) => void;
  /** The design without its API yet: sample preflight, no real build. */
  uiOnly?: boolean;
  fill?: boolean;
  valuesInline?: boolean;
}

/**
 * The card every setup form sits in: its intro, its fields, the scenario
 * count, parallel worlds and preflight, then a footer that stays at the
 * drawer's bottom edge. `hint` says why the build can't start yet; preflight's
 * own state is added here. While the build is being created the drawer is told
 * (`onBusyChange`) so nothing closes it mid-request.
 *
 * Opened to connect an agent (in connect mode), the form only connects: no
 * scenario count or parallel worlds, a sample preflight that's optional, and
 * "Connect agent" adds a sample agent once the fields are filled. Nothing
 * reaches the build API.
 */
export function FormCard({
  intro,
  children,
  build,
  scenarioCount,
  onScenarioCount,
  canRun,
  blockedReason,
  onRun,
  onSelectSubfolder,
  hint,
  onBusyChange,
  uiOnly = false,
  fill = false,
  valuesInline = false,
}: FormCardProps) {
  const connect = useConnectMode();
  // An environment's Connect agent (UI only) finishes with a sample agent.
  const sampleConnect = connect?.sample ? connect : null;
  const sample = useUiOnlyBuild(
    sampleConnect
      ? [
          {
            label: sampleConnect.item.name,
            detail: "Reached with these details",
          },
        ]
      : [],
  );
  const { canEdit } = useSimulationAccess();
  const supported = !connect && !uiOnly;
  const filled = fill && !connect;
  const reviewingSources = Boolean(build.sources?.selection);
  useEffect(() => {
    onBusyChange?.(build.committing);
  }, [build.committing, onBusyChange]);
  useEffect(() => () => onBusyChange?.(false), [onBusyChange]);

  const countOk = isValidScenarioCount(scenarioCount);
  const parallelOk = !(
    build.parallelismEnabled !== false &&
    isParallelismOverLimit(build.parallelismInput)
  );
  const footerHint = sampleConnect
    ? hint || null
    : !supported
      ? "This setup is unavailable."
      : hint ||
        (!countOk
          ? `Scenarios to generate: 1 to ${MAX_SCENARIOS.toLocaleString()}`
          : !parallelOk
            ? `Parallel worlds: 1 to ${MAX_PARALLELISM}`
            : !build.canCommit
              ? build.status === "done" &&
                !build.valuesRefusedAtBuild &&
                build.keys?.blocked
                ? build.keys.reason
                : build.valuesToFix?.length || build.agentValuesToFix?.length
                  ? valuesInline && !build.agentValuesToFix?.length
                    ? "Update the highlighted values above, then run preflight again"
                    : "Update the values above to continue"
                  : build.status === "done" || build.status === "error"
                    ? "Fix what preflight found, then run it again"
                    : "Run preflight first"
              : null);
  const uncheckedKeys =
    build.status === "done" &&
    !build.readyToSubmit &&
    build.canCommit &&
    build.keys?.unchecked?.length
      ? build.keys.unchecked
      : null;
  const disabled = !canEdit || !!footerHint || build.sources?.blocked;
  const disabledReason =
    footerHint ||
    (!canEdit
      ? "You don't have permission to build environments"
      : DISABLED_FALLBACK);

  return (
    <Box
      data-testid="form-card"
      sx={
        filled
          ? FILL_SX
          : {
              border: "1px solid",
              borderColor: "divider",
              borderRadius: "8px",
              bgcolor: "background.paper",
              overflow: "clip",
            }
      }
    >
      <Box sx={{ p: 2.5, ...(filled && { flex: 1 }) }}>
        {connect ? (
          <UiOnlyNotice text={CONNECT_NOTICE} />
        ) : (
          uiOnly && <UiOnlyNotice />
        )}
        {intro && (
          <Typography sx={{ ...T12, color: "text.secondary", mb: 1.75 }}>
            {intro}
          </Typography>
        )}
        <Stack spacing={1.75}>{children}</Stack>
        <Stack spacing={1.25} sx={{ mt: 1.75 }}>
          {sampleConnect && (
            <PreflightRow
              build={sample}
              canRun={canRun && canEdit}
              blockedReason={blockedReason}
              onRun={sample.runPreflight}
              readyTitle="Ready to connect"
            />
          )}
          {supported && (
            <>
              <ScenarioRow value={scenarioCount} onChange={onScenarioCount} />
              <ParallelRow build={build} />
              {canEdit && build.sources && (
                <BuildSourceFields
                  sources={build.sources}
                  disabled={build.committing}
                />
              )}
              <PreflightRow
                build={build}
                canRun={canRun && canEdit && parallelOk}
                blockedReason={blockedReason}
                onRun={onRun}
                onSelectSubfolder={onSelectSubfolder}
              />
              {uncheckedKeys && <KeysNotChecked names={uncheckedKeys} />}
              <RefusedValuesForm
                build={build}
                canEdit={canEdit}
                valuesInline={valuesInline}
              />
              <CreditExhaustionBanner
                error={build.creditExhaustion.error}
                onUpgrade={build.creditExhaustion.onUpgrade}
                onDismiss={build.creditExhaustion.onDismiss}
              />
            </>
          )}
        </Stack>
      </Box>
      <FormFooter
        hint={disabled ? footerHint : null}
        busyLabel={
          build.committing
            ? reviewingSources
              ? "Preparing source review…"
              : "Building the environment…"
            : null
        }
      >
        <DisabledReason
          disabled={disabled && !build.committing}
          reason={disabledReason}
        >
          <Button
            size="medium"
            variant="contained"
            color="primary"
            disabled={disabled || build.committing}
            onClick={
              sampleConnect
                ? () =>
                    sampleConnect.onConnected(
                      sampleAgentFor(
                        sampleConnect.item,
                        sampleConnect.modality,
                      ),
                    )
                : build.commitBuild
            }
            startIcon={<Iconify icon="solar:link-circle-linear" width={13} />}
            sx={{ ...BTN_SX, flexShrink: 0 }}
          >
            {sampleConnect
              ? "Connect agent"
              : reviewingSources
                ? "Review sources"
                : "Connect and build environment"}
          </Button>
        </DisabledReason>
      </FormFooter>
    </Box>
  );
}

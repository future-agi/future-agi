import { startTransition, useRef } from "react";
import { Alert, Button, Stack, TextField, Typography } from "@mui/material";
import { Controller, useForm, useWatch } from "react-hook-form";
import { useNavigate } from "react-router-dom";
import { z } from "zod";
import Iconify from "src/components/iconify";
import { harnessIdempotencyKey } from "src/api/harness/harness";
import { useStartCustomization } from "src/api/harness/startEnvironment";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { paths } from "src/routes/paths";
import ViewerLock from "../../../components/ViewerLock";
import useSimulationAccess from "../../../hooks/useSimulationAccess";
import { takeReturnToTopic } from "../../../workspace/returnToTopic";
import { WORKSPACE_COPY } from "../../../workspace/workspace.constants";
import { BTN_SX, INPUT_SX, T12 } from "../../drawerStyles";
import BuildSourceFields from "../../forms/shared/BuildSourceFields";
import useBuildSources from "../../forms/shared/useBuildSources";
import { StartCard } from "../startBits";
import { cardFooterSx } from "./cardFooterSx";
import { buildCustomizationRequest, isKeyConflict } from "./readyWorldRequests";
import { displayNameOf, isLockedBenchmark } from "./readyWorldText";
import type { ReadyWorld } from "./readyWorld.types";

const customizeFormSchema = z.object({ change: z.string().trim() });

/**
 * A private copy of the ready world with the person's change. The builder starts from this
 * world's records, tools and rules and adds the change; its design opens at once and nothing is
 * sealed until it's approved. No agent is needed: the copy is the organization's own ready
 * environment, listed as Private and used with any agent once it's saved.
 */
export default function CustomizeTab({ world }: { world: ReadyWorld }) {
  const navigate = useNavigate();
  const { canEdit } = useSimulationAccess();
  const lockedBenchmark = isLockedBenchmark(world);
  const { control } = useForm({ defaultValues: { change: "" } });
  const { change } = customizeFormSchema.parse({
    change: useWatch({ control, name: "change" }),
  });
  const sources = useBuildSources();
  const starting = useStartCustomization({ onStarted: takeReturnToTopic });
  const submitting = starting.isPending || starting.isSuccess;
  const sent = useRef(false);
  // Retry an unchanged request; edits to the text or sources start a new request.
  const submission = useRef<{ signature: string; key: string } | null>(null);
  const described = Boolean(change || sources.selection);
  const ready = canEdit && described && !sources.blocked && !submitting;

  const build = () => {
    if (submitting || sent.current) return;
    sent.current = true;
    const request = buildCustomizationRequest(world, change, sources.selection);
    const signature = JSON.stringify(request);
    if (submission.current?.signature !== signature) {
      submission.current = { signature, key: harnessIdempotencyKey() };
    }
    starting.mutate(
      { ...request, idempotency_key: submission.current.key },
      {
        onSuccess: ({ job }) =>
          startTransition(() => {
            navigate(paths.dashboard.simulate.environments.detail(job.job_id));
          }),
        onError: (failure) => {
          if (isKeyConflict(failure)) submission.current = null;
        },
        onSettled: () => {
          sent.current = false;
        },
      },
    );
  };

  return (
    <StartCard
      title={lockedBenchmark ? "Copy to edit" : "Customize a private copy"}
      subtitle="Your own editable copy. Its scores won't compare with this release."
    >
      <Stack sx={{ p: 2 }} spacing={1.5}>
        {(world.lock || lockedBenchmark) && (
          <Alert severity="info">
            {lockedBenchmark
              ? "Creates an editable private copy without modifying the locked benchmark. Scores on the copy are separate from the locked benchmark baseline."
              : "You will create an unlocked private copy. The locked source stays unchanged; validate and lock the resulting environment separately for a new comparison baseline."}
          </Alert>
        )}
        <Controller
          control={control}
          name="change"
          render={({ field }) => (
            <TextField
              multiline
              minRows={3}
              fullWidth
              size="small"
              value={field.value}
              disabled={submitting}
              onChange={field.onChange}
              placeholder={`What should change in ${displayNameOf(world)}? For example: refunds over $500 need a supervisor.`}
              inputProps={{
                "aria-label": "What should change",
                maxLength: 4000,
              }}
              sx={INPUT_SX}
            />
          )}
        />
        <BuildSourceFields
          sources={sources}
          disabled={submitting || !canEdit}
        />
        <Typography sx={{ ...T12, color: "text.secondary" }}>
          You approve the design before it builds, then use the copy with any
          agent. Attached sources are reviewed first, including how personal
          data is handled.
        </Typography>
        {starting.isError && (
          <Alert severity="error">{errorMessage(starting.error)}</Alert>
        )}
      </Stack>
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.5}
        sx={cardFooterSx}
      >
        <ViewerLock locked={!canEdit} title={WORKSPACE_COPY.viewer.create}>
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={!ready}
            onClick={build}
            startIcon={
              <Iconify icon="solar:pen-new-square-linear" width={13} />
            }
            sx={BTN_SX}
          >
            {submitting ? "Starting…" : "Build my copy"}
          </Button>
        </ViewerLock>
        {canEdit && !described && (
          <Typography sx={{ ...T12, color: "text.secondary" }}>
            Describe a change or attach your policies.
          </Typography>
        )}
      </Stack>
    </StartCard>
  );
}

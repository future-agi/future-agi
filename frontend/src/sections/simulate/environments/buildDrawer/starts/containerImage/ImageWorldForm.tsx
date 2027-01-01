import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Stack,
  Typography,
} from "@mui/material";
import { useEventCallback } from "@mui/material/utils";
import { useForm, useWatch } from "react-hook-form";
import { useBuildImageWorld } from "src/api/harness/startEnvironment";
import { useReviewImageWorld } from "src/api/simulate-environments/imageWorlds";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { paths } from "src/routes/paths";
import { takeReturnToTopic } from "../../../workspace/returnToTopic";
import { BTN_SX, OUTLINED_BTN_SX, T12 } from "../../drawerStyles";
import {
  InspectionRefusalPanel,
  InspectionStepper,
} from "../containerImageBits";
import {
  normalizeInspectionStages,
  parseInspectionFailure,
} from "../containerImageUtils";
import { StartCard, StartFooter } from "../startBits";
import ImageSourceFields from "./ImageSourceFields";
import ImageWorldChecks from "./ImageWorldChecks";
import ImageWorldReview from "./ImageWorldReview";
import ImageWorldStatus from "./ImageWorldStatus";
import OptionalSection from "./OptionalSection";
import RegistryCredentialFields from "./RegistryCredentialFields";
import SuppliedArtifactFields from "./SuppliedArtifactFields";
import { clearActiveWorldId } from "./activeImageWorld";
import {
  BLANK_IMAGE_WORLD_FORM,
  type ImageWorldFormValues,
  checkImageForm,
  knownRuntime,
} from "./imageWorldFormSchema";
import {
  type ImageWorld,
  type ReviewSection,
  footerHintFor,
  isBuilding,
  isLocked,
  isPublished,
  missingReviews,
  personalDataActions,
} from "./imageWorldRules";
import { useInspectImageWorld } from "./useInspectImageWorld";

function BusyLine({ children }: { children: string }) {
  return (
    <Stack direction="row" alignItems="center" spacing={1}>
      <CircularProgress size={14} thickness={5} />
      <Typography sx={{ ...T12, color: "text.secondary" }}>
        {children}
      </Typography>
    </Stack>
  );
}

const buildLabel = (world: ImageWorld | null, starting: boolean) => {
  if (starting) return "Starting build…";
  if (isBuilding(world)) return "Building…";
  return isPublished(world) ? "Published" : "Build environment";
};

interface ImageWorldFormProps {
  initialWorld: ImageWorld | null;
  initialValues: Pick<
    ImageWorldFormValues,
    "imageRef" | "runtime" | "worldName"
  >;
  /** The last inspection is still being read back. */
  resuming: boolean;
  onBusyChange?: (busy: boolean) => void;
}

export default function ImageWorldForm({
  initialWorld,
  initialValues,
  resuming,
  onBusyChange,
}: ImageWorldFormProps) {
  const navigate = useNavigate();
  const bannerRef = useRef<HTMLDivElement>(null);
  const [world, setWorld] = useState(initialWorld);
  const [showCredentials, setShowCredentials] = useState(false);
  const [showSupplied, setShowSupplied] = useState(false);
  const form = useForm<ImageWorldFormValues>({
    defaultValues: { ...BLANK_IMAGE_WORLD_FORM, ...initialValues },
  });
  const { control, getValues, reset, setValue } = form;
  const { valid, errors } = useWatch({
    control,
    name: ["imageRef", "worldName"],
    compute: ([imageRef, worldName]) => checkImageForm({ imageRef, worldName }),
  });

  const inspect = useInspectImageWorld(form);
  const inspectFailure = inspect.error
    ? parseInspectionFailure(inspect.error)
    : null;
  const review = useReviewImageWorld();
  const savingSection = review.isPending ? review.variables.section : null;
  const build = useBuildImageWorld({ onStarted: takeReturnToTopic });
  const buildSent = useRef(false);
  // Stays busy once accepted: this page is about to be replaced by the new environment.
  const starting = build.isPending || build.isSuccess;
  const busy =
    resuming || inspect.isPending || Boolean(savingSection) || starting;

  useEffect(() => {
    onBusyChange?.(busy);
  }, [busy, onBusyChange]);
  useEffect(() => () => onBusyChange?.(false), [onBusyChange]);

  const published = isPublished(world);
  useEffect(() => {
    if (!published) return;
    bannerRef.current?.scrollIntoView?.({ block: "nearest" });
    bannerRef.current?.focus?.({ preventScroll: true });
  }, [published]);

  const forgetAnswers = () => {
    // Resetting one that is still running would drop its answer.
    if (!inspect.isIdle && !inspect.isPending) inspect.reset();
    if (review.error) review.reset();
    if (!build.isIdle) build.reset();
  };

  // An edit can also arrive after a file was read, so this has to see the form as it is then.
  const clearInspectedWorld = useEventCallback(() => {
    if (world) {
      setWorld(null);
      clearActiveWorldId();
    }
    forgetAnswers();
  });

  const nameInvalid = errors.worldName !== undefined;
  const canInspect = valid && !busy;
  const locked = isLocked(world);
  const canBuild =
    world !== null &&
    missingReviews(world).length === 0 &&
    !nameInvalid &&
    !busy &&
    !locked;

  const inspectImage = () => {
    if (!canInspect) return;
    review.reset();
    build.reset();
    inspect.mutate(undefined, {
      onSuccess: (inspected) => {
        setWorld(inspected);
        if (inspected.image_ref) {
          setValue("imageRef", inspected.image_ref);
        }
        setShowCredentials(false);
      },
      onError: () => setWorld(null),
    });
  };

  const reviewSection = (section: ReviewSection, approved: boolean) => {
    if (!world?.id || busy) return;
    review.mutate({ id: world.id, section, approved }, { onSuccess: setWorld });
  };

  const changePersonalDataAction = (columnKey: string, action: string) => {
    if (!world?.id || busy || locked) return;
    review.mutate(
      {
        id: world.id,
        section: "personal_data",
        approved: Boolean(world.reviews?.personal_data),
        personal_data_actions: personalDataActions(world, columnKey, action),
      },
      { onSuccess: setWorld },
    );
  };

  const buildEnvironment = () => {
    if (!world?.id || !canBuild || buildSent.current) return;
    buildSent.current = true;
    build.mutate(
      { id: world.id, name: getValues("worldName").trim() },
      {
        onSuccess: (created) =>
          navigate(
            paths.dashboard.simulate.environments.detail(created.job.job_id),
          ),
        onSettled: () => {
          buildSent.current = false;
        },
      },
    );
  };

  const openEnvironment = () => {
    if (!world?.design_job_id) return;
    navigate(paths.dashboard.simulate.environments.detail(world.design_job_id));
  };

  const startOver = () => {
    reset({
      ...BLANK_IMAGE_WORLD_FORM,
      runtime: knownRuntime(world?.runtime || getValues("runtime")),
      worldName: world?.name || getValues("worldName"),
    });
    setWorld(null);
    clearActiveWorldId();
    forgetAnswers();
    setShowCredentials(false);
    setShowSupplied(false);
  };

  const stages = normalizeInspectionStages({
    stages: world?.stages || inspectFailure?.stages || null,
    failedStage: inspectFailure?.failedStage || null,
    inspecting: inspect.isPending,
    inspected: Boolean(world),
  });

  return (
    <Box sx={{ display: "flex", flexDirection: "column", minHeight: "100%" }}>
      <Stack spacing={2.25} sx={{ p: 2.5, flex: 1 }}>
        {world && (
          <ImageWorldStatus
            world={world}
            bannerRef={bannerRef}
            onReinspect={startOver}
            onOpenEnvironment={openEnvironment}
          />
        )}

        <StartCard
          title="1. The image"
          subtitle="Read-only metadata inspection: only table schemas and tool definitions are stored — no row values or secrets."
        >
          <Stack spacing={1.75} sx={{ p: 2 }}>
            <ImageSourceFields
              control={control}
              disabled={busy}
              errors={errors}
              onEdited={clearInspectedWorld}
            />
            {!inspectFailure?.needsRegistryAuth && (
              <OptionalSection
                title="Private registry credentials (read-only)"
                open={showCredentials}
                disabled={busy}
                onToggle={() => setShowCredentials((open) => !open)}
              >
                <RegistryCredentialFields control={control} disabled={busy} />
              </OptionalSection>
            )}
            <OptionalSection
              title="Supply OpenAPI, schema, or MCP tools (optional)"
              open={showSupplied}
              disabled={busy}
              onToggle={() => setShowSupplied((open) => !open)}
            >
              <SuppliedArtifactFields
                control={control}
                setValue={setValue}
                disabled={busy}
                onEdited={clearInspectedWorld}
              />
            </OptionalSection>

            <Stack direction="row" alignItems="center" spacing={1.5}>
              {world ? (
                <Button
                  size="small"
                  variant="outlined"
                  color="primary"
                  disabled={!canInspect}
                  onClick={inspectImage}
                  sx={OUTLINED_BTN_SX}
                >
                  Inspect again
                </Button>
              ) : (
                <Button
                  size="small"
                  variant="contained"
                  color="primary"
                  disabled={!canInspect}
                  onClick={inspectImage}
                  sx={BTN_SX}
                >
                  Inspect image
                </Button>
              )}
              {inspect.isPending && (
                <BusyLine>
                  Reading the image&apos;s files (the image is never started)…
                </BusyLine>
              )}
              {resuming && (
                <BusyLine>Restoring your last image inspection…</BusyLine>
              )}
            </Stack>

            {stages.length > 0 && <InspectionStepper stages={stages} />}

            {inspectFailure && (
              <InspectionRefusalPanel
                failure={inspectFailure}
                busy={busy}
                control={control}
                onRetry={inspectImage}
              />
            )}
          </Stack>
        </StartCard>

        {review.error && (
          <Alert severity="error">{errorMessage(review.error)}</Alert>
        )}

        {world && (
          <ImageWorldReview
            world={world}
            disabled={busy || locked}
            savingSection={savingSection}
            onReview={reviewSection}
            onPersonalDataAction={changePersonalDataAction}
          />
        )}

        {world && <ImageWorldChecks world={world} />}

        {build.isError && (
          <Alert severity="error">{errorMessage(build.error)}</Alert>
        )}
      </Stack>

      <StartFooter
        hint={footerHintFor(world, nameInvalid)}
        alwaysShowHint
        disabled={!canBuild}
        onClick={buildEnvironment}
        label={buildLabel(world, starting)}
        icon="solar:box-minimalistic-linear"
      />
    </Box>
  );
}

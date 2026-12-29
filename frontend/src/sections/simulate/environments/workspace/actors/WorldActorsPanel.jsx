import PropTypes from "prop-types";
import { useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { harnessEnvironmentQuery } from "src/api/simulate-environments/environment";
import { Alert, Box, Button, Stack, Typography } from "@mui/material";
import { ConfirmDialog } from "src/components/custom-dialog";
import {
  useActors,
  useEditActor,
  useSetActorLimits,
  useAcceptUnresolved,
  useUploadEnvironmentFile,
} from "src/api/simulate-environments/versions";
import ErrorState from "src/components/error-state";
import Iconify from "src/components/iconify";
import SectionCard from "../../components/SectionCard";
import FileRoles from "./FileRoles";
import { refusalText } from "../evals/refusalText";
import ActorForm from "./ActorForm";
import ActorLimits from "./ActorLimits";
import ActorRelations from "./ActorRelations";
import ActorRow from "./ActorRow";
import ActorsSkeleton from "./ActorsSkeleton";
import InScenarios from "./InScenarios";
import CustomTooltip from "src/components/tooltip";
import { ACTORS_COPY } from "./actors.constants";
import { groupsByRole } from "./actorUtils";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../workspace.constants";

const C = ACTORS_COPY.worldActors;
const CALLER_ID = "caller";
const OUTLINED = {
  color: "text.primary",
  borderColor: "divider",
  flexShrink: 0,
};

// Edits go to the draft; a version changes only when the draft is saved.
export default function WorldActorsPanel({
  envId,
  locked = false,
  lockReason = null,
}) {
  const { canEdit } = useSimulationAccess();
  const reason = lockReason || (canEdit ? null : WORKSPACE_COPY.viewer.actors);
  const held = Boolean(reason);
  const { data, isPending, isError, refetch } = useActors(envId);
  const { data: detail } = useQuery(harnessEnvironmentQuery(envId));
  const personas = detail?.overview?.personas_count;
  const edit = useEditActor(envId);
  const limits = useSetActorLimits(envId);
  const accept = useAcceptUnresolved(envId);
  // One request at a time: a double click lands before the pending state disables the button.
  const sending = useRef(false);
  const once = (mutation, variables, options = {}) => {
    if (sending.current) return;
    sending.current = true;
    mutation.mutate(variables, {
      ...options,
      onSettled: () => {
        sending.current = false;
      },
    });
  };
  const upload = useUploadEnvironmentFile(envId);
  const [inUse, setInUse] = useState(null);
  // Pins the revision when the form opens so a refresh cannot move it under the open form.
  const [editing, setEditing] = useState(null);
  const [uploadMoved, setUploadMoved] = useState(false);
  const openForm = (actor) => {
    edit.reset();
    upload.reset();
    setInUse(null);
    setUploadMoved(false);
    setEditing({ actor, revision });
  };
  // A new actor starts as the cast's `new_actor`; how it takes part is picked in the form.
  const addNew = () => openForm(data.new_actor);
  const addButton = (variant) => (
    <CustomTooltip show arrow size="small" title={reason || ""}>
      <Box component="span" sx={{ display: "inline-flex", flexShrink: 0 }}>
        <Button
          size="small"
          variant={variant}
          color={variant === "contained" ? "primary" : undefined}
          disabled={edit.isPending || held}
          onClick={addNew}
          startIcon={<Iconify icon="solar:add-circle-linear" width={14} />}
          sx={variant === "outlined" ? OUTLINED : { flexShrink: 0 }}
        >
          {C.add}
        </Button>
      </Box>
    </CustomTooltip>
  );
  const cast = data?.actors || [];
  const revision = data?.revision;
  // On a refused save or upload the form moves onto the refreshed record, keeping what was typed.
  const conflicted =
    Boolean(editing) && (edit.error?.error === "draft_changed" || uploadMoved);
  const fresh = conflicted
    ? cast.find((one) => one.id === editing.actor.id)
    : null;
  const gone = conflicted && Boolean(editing.actor.id) && !fresh;
  const form = conflicted
    ? { actor: fresh || editing.actor, revision }
    : editing;
  const context = data && {
    actions: data.actions,
    channelOptions: data.channel_options,
    triggerFields: data.trigger_fields,
    fieldOptions: data.field_options,
    loudness: data.loudness,
    uploadRules: data.upload,
    idHint: data.id_hint,
    knowledgeSources: data.knowledge_sources,
    others: cast,
    actorModels: data.actor_models,
    uploading: upload.isPending,
    uploadFailure: upload.error,
    upload: locked
      ? null
      : async (file) => {
          try {
            const next = await upload.mutateAsync({
              file,
              kind: "knowledge",
              revision: form.revision,
            });
            // Another actor may have been opened while it uploaded; that form keeps its actor.
            setEditing(
              (open) =>
                open && {
                  actor:
                    open.actor.id === form.actor.id ? form.actor : open.actor,
                  revision: next.revision,
                },
            );
            setUploadMoved(false);
            return next.uploaded_path;
          } catch (failure) {
            if (failure?.error === "draft_changed") setUploadMoved(true);
            throw failure;
          }
        },
  };

  // Kept after close so the dialog title doesn't blank while it fades out.
  const [removing, setRemoving] = useState(null);
  const [confirmRemove, setConfirmRemove] = useState(false);
  const remove = (actor) => {
    if (!actor.removable) {
      setInUse(actor);
      return;
    }
    setInUse(null);
    setRemoving(actor);
    setConfirmRemove(true);
  };
  const loudChannels = (data ? data.channel_options : [])
    .filter((one) => one.loudness)
    .map((one) => one.channel);
  const roleGroups = groupsByRole(cast);
  const deletingId =
    edit.isPending && edit.variables?.op === "delete"
      ? edit.variables.actorId
      : null;
  const callerLine =
    personas != null ? C.callerTask(personas) : C.callerTaskOnly;
  const rows = (group, byName = false) =>
    group.map((actor) => (
      <ActorRow
        key={actor.id}
        byName={byName}
        envId={envId}
        actor={actor}
        callerLine={actor.id === CALLER_ID ? callerLine : null}
        locked={locked}
        onEdit={() => openForm(actor)}
        onRemove={() => remove(actor)}
        loudChannels={loudChannels}
        deleting={actor.id === deletingId}
        busy={edit.isPending || held}
        busyReason={reason}
      />
    ));

  // A cast already read stays on screen when a refresh fails.
  const failed = isError && !data;
  if (failed)
    return (
      <Box sx={{ p: 2 }}>
        <SectionCard title={C.title} subtitle={C.subtitle}>
          <ErrorState
            title={C.loadFailedTitle}
            detail={C.loadFailed}
            onRetry={() => refetch()}
          />
        </SectionCard>
      </Box>
    );
  // A first read that has not come back, or is paused offline (pending with no data, not loading), shows the skeleton.
  if (isPending || !data) return <ActorsSkeleton locked={locked} />;

  return (
    <Box sx={{ p: 2 }}>
      <Typography
        sx={{ typography: "s2", color: "text.secondary", maxWidth: 780, mb: 2 }}
      >
        {C.intro}
      </Typography>
      <Stack spacing={1} sx={{ mb: 2, "&:empty": { display: "none" } }}>
        {(edit.isPaused || limits.isPaused) && (
          <Alert severity="info">{C.offline}</Alert>
        )}
        {data?.source === "draft" && <Alert severity="info">{C.unsaved}</Alert>}
        {cast.length > 0 && !data.has_caller && (
          <Alert severity="info">{ACTORS_COPY.noCaller}</Alert>
        )}
        {inUse && (
          <Alert severity="warning" onClose={() => setInUse(null)}>
            {inUse.scenario_names?.length > 0 && (
              <InScenarios
                name={inUse.name}
                names={inUse.scenario_names}
                then="remove"
              />
            )}
            {/* The backend puts its own in-use sentence first; the line above says it with the names. */}
            {inUse.removal_blocked_by
              .slice(inUse.scenario_names?.length > 0 ? 1 : 0)
              .map((reason) => ` ${reason}`)}
          </Alert>
        )}
        {edit.error && !editing && (
          <Alert severity="error" onClose={() => edit.reset()}>
            {edit.error.scenario_names?.length > 0 &&
            edit.variables?.op === "delete" ? (
              <InScenarios
                name={
                  cast.find((one) => one.id === edit.variables.actorId)?.name ||
                  edit.variables.actorId
                }
                names={edit.error.scenario_names}
                then="remove"
              />
            ) : (
              refusalText(edit.error, C.saveFailed)
            )}
          </Alert>
        )}
      </Stack>
      {(data?.unresolved || []).length > 0 && (
        <Box sx={{ mb: 2 }} data-testid="needs-decision">
          <SectionCard title={C.unresolved.title} subtitle={C.unresolved.about}>
            <Stack spacing={1.5}>
              {data.unresolved.map((point) => {
                const about = cast.find((one) => one.id === point.actor);
                return (
                  <Box key={point.policy}>
                    <Typography sx={{ typography: "s1", fontWeight: 600 }}>
                      {point.policy}
                    </Typography>
                    <Typography
                      sx={{ typography: "s2", color: "text.secondary" }}
                    >
                      {point.why}
                      {about
                        ? ` · ${C.unresolved.about_actor(about.name || about.id)}`
                        : ""}
                    </Typography>
                    {!locked && (
                      <Stack direction="row" spacing={1} sx={{ mt: 0.75 }}>
                        <Button
                          size="small"
                          variant="outlined"
                          sx={OUTLINED}
                          disabled={accept.isPending || held}
                          onClick={() =>
                            once(accept, { policy: point.policy, revision })
                          }
                        >
                          {C.unresolved.accept}
                        </Button>
                        {about ? (
                          <Button
                            size="small"
                            variant="outlined"
                            sx={OUTLINED}
                            disabled={held}
                            onClick={() => openForm(about)}
                          >
                            {C.unresolved.edit}
                          </Button>
                        ) : (
                          addButton("outlined")
                        )}
                      </Stack>
                    )}
                  </Box>
                );
              })}
              {accept.error && (
                <Alert severity="error" onClose={() => accept.reset()}>
                  {refusalText(accept.error, C.saveFailed)}
                </Alert>
              )}
            </Stack>
          </SectionCard>
        </Box>
      )}
      <FileRoles
        envId={envId}
        sources={data.knowledge_sources}
        revision={revision}
        locked={locked || Boolean(lockReason)}
      />
      <SectionCard
        title={C.groupTitle(C.title, cast.length)}
        subtitle={C.inThisEnvironment}
        sx={{ mb: 2 }}
        action={!locked && addButton("contained")}
      >
        {cast.length === 0 ? (
          <Typography
            sx={{ px: 1.5, py: 1.5, typography: "s2", color: "text.secondary" }}
          >
            {C.empty}
          </Typography>
        ) : (
          <Stack
            divider={
              <Box sx={{ borderBottom: "1px solid", borderColor: "divider" }} />
            }
          >
            {/* Actors alone in their role first, then each role with several people, so a group is never
                followed by a row outside it. */}
            {[
              ...roleGroups.filter((group) => group.actors.length < 2),
              ...roleGroups.filter((group) => group.actors.length > 1),
            ].flatMap((group) =>
              group.actors.length > 1
                ? [
                    <Typography
                      key={`role:${group.role}`}
                      noWrap
                      sx={{
                        px: 1.5,
                        py: 0.75,
                        typography: "s2",
                        fontWeight: 600,
                        bgcolor: "background.neutral",
                      }}
                    >
                      {group.role}
                      <Box
                        component="span"
                        sx={{ color: "text.secondary", fontWeight: 400 }}
                      >{` · ${C.people(group.actors.length)}`}</Box>
                    </Typography>,
                    ...rows(group.actors, true),
                  ]
                : rows(group.actors),
            )}
          </Stack>
        )}
      </SectionCard>
      {cast.length > 1 && (
        <Box sx={{ mt: 2 }}>
          <ActorRelations cast={cast} />
        </Box>
      )}
      <Box sx={{ mt: 2 }}>
        {/* Not keyed on the revision, so typed limits survive a cast refresh. */}
        <ActorLimits
          limits={data.limits}
          fields={data.limit_fields}
          models={data.actor_models}
          locked={locked || !canEdit}
          busy={limits.isPending || held}
          error={limits.error}
          onSave={(next, done) =>
            once(limits, { limits: next, revision }, { onSuccess: done })
          }
        />
      </Box>
      <ActorForm
        key={form ? form.actor.id || "new" : "closed"}
        envId={envId}
        actor={form ? form.actor : null}
        context={context}
        busy={edit.isPending}
        offline={edit.isPaused}
        error={
          editing && edit.error && !conflicted
            ? refusalText(edit.error, C.saveFailed)
            : null
        }
        conflict={gone ? "removed" : conflicted ? "changed" : null}
        onClose={() => {
          setEditing(null);
          setUploadMoved(false);
          edit.reset();
        }}
        onSave={(request, shareActions) => {
          setEditing(form);
          setUploadMoved(false);
          once(
            edit,
            { ...request, revision: form.revision, shareActions },
            { onSuccess: () => setEditing(null) },
          );
        }}
      />
      <ConfirmDialog
        open={confirmRemove}
        onClose={() => setConfirmRemove(false)}
        title={removing ? C.removeTitle(removing.name || removing.id) : ""}
        content={C.removeBody}
        action={
          <Button
            size="small"
            variant="contained"
            color="error"
            onClick={() => {
              once(edit, { op: "delete", actorId: removing.id, revision });
              setConfirmRemove(false);
            }}
          >
            {C.remove}
          </Button>
        }
      />
    </Box>
  );
}

WorldActorsPanel.propTypes = {
  envId: PropTypes.string.isRequired,
  locked: PropTypes.bool,
  lockReason: PropTypes.string,
};

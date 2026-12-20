import PropTypes from "prop-types";
import {
  Alert,
  Box,
  ButtonBase,
  InputBase,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { useController } from "react-hook-form";
import Iconify from "src/components/iconify";
import { ACTORS_COPY } from "./actors.constants";
import { ACTOR_FORM_SHAPE } from "./actors.shapes";
import InScenarios from "./InScenarios";
import { MONO, Problems, TextView, problemId } from "./ActorSentence";

const C = ACTORS_COPY.worldActors;
const F = C.form;
const ALERT = { mx: 2.5, mt: 1.5, flexShrink: 0 };

const initialsOf = (name) =>
  name
    .trim()
    .split(/\s+/)
    .map((one) => one[0])
    .join("")
    .slice(0, 2)
    .toUpperCase();

// Who they are at a glance: their name, their id, and how they take part, which decides everything under it.
export default function ActorFormHeader({
  form,
  actor,
  idTyped,
  suggestedId,
  idHint,
  channelOptions,
  chosen,
  error,
  offline,
  conflict,
}) {
  const existing = Boolean(actor.id);
  const { field: name } = useController({ name: "name" });
  const channelLock = existing
    ? actor.locked_fields.find((one) => one.field === "channel")
    : null;
  const channel = form.value("channel");
  const start = form.initial.channel;
  // A stored way of joining the cast no longer offers stays listed by its own name.
  const ways = [
    ...channelOptions.map((one) => ({
      value: one.channel === null ? "" : one.channel,
      label: one.channel === null ? F.noChannel : one.label,
    })),
    ...(start && !channelOptions.some((one) => one.channel === start)
      ? [{ value: start, label: start }]
      : []),
  ];
  const typedName = String(name.value ?? "");
  return (
    <>
      <Stack
        spacing={1.75}
        sx={{
          px: 2.5,
          pt: 2,
          pb: 1.75,
          // Clears the drawer's own close button.
          pr: 6,
          flexShrink: 0,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <Stack direction="row" alignItems="center" spacing={1.5}>
          <Box
            aria-hidden
            sx={{
              width: 36,
              height: 36,
              flexShrink: 0,
              borderRadius: "50%",
              bgcolor: "background.neutral",
              color: "text.secondary",
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              typography: "s2",
              fontWeight: 600,
            }}
          >
            {typedName.trim() ? (
              initialsOf(typedName)
            ) : (
              <Iconify icon="solar:user-linear" width={16} />
            )}
          </Box>
          <Box flex={1} minWidth={0}>
            <InputBase
              fullWidth
              autoFocus={!existing}
              value={typedName}
              inputRef={name.ref}
              onChange={(event) => form.put("name", event.target.value)}
              placeholder={F.namePlaceholder}
              error={Boolean(form.problems.name)}
              inputProps={{
                "aria-label": F.name,
                "aria-required": true,
                "aria-describedby": form.problems.name
                  ? problemId("name")
                  : undefined,
              }}
              sx={{
                typography: "m2",
                fontWeight: 600,
                borderBottom: "1px solid",
                borderColor: form.problems.name ? "error.main" : "transparent",
                "&:hover, &.Mui-focused": {
                  borderColor: form.problems.name ? "error.main" : "divider",
                },
                "& input": { p: 0, height: 24 },
              }}
            />
            <Stack
              direction="row"
              alignItems="center"
              spacing={0.5}
              sx={{ typography: "s3", color: "text.secondary", minHeight: 24 }}
            >
              <Box component="span">
                {existing ? F.editing : F.newActor}
                {" · "}
                {F.idWord}
              </Box>
              {existing ? (
                <Tooltip arrow title={F.idFixed}>
                  <Box
                    component="span"
                    tabIndex={0}
                    sx={{ fontFamily: MONO, color: "text.primary" }}
                  >
                    {actor.id}
                  </Box>
                </Tooltip>
              ) : (
                <TextView
                  label={F.id}
                  value={idTyped ? form.value("id") : suggestedId}
                  onChange={(next) => form.put("id", next)}
                  emptyLabel={F.idEmpty}
                  placeholder={suggestedId}
                  helper={F.idHelp(idHint)}
                  danger={Boolean(form.problems.id)}
                  describedBy={form.problems.id ? problemId("id") : undefined}
                  mono
                />
              )}
            </Stack>
            <Problems form={form} names={["name", "id"]} />
          </Box>
        </Stack>

        <Box>
          <Typography
            id="actor-take-part"
            sx={{ typography: "s3", color: "text.secondary", mb: 0.5 }}
          >
            {F.channel}
          </Typography>
          <Stack
            role="radiogroup"
            aria-labelledby="actor-take-part"
            direction="row"
            sx={{
              p: 0.25,
              gap: 0.25,
              borderRadius: 1,
              bgcolor: "background.neutral",
            }}
          >
            {ways.map((one) => {
              const on = one.value === channel;
              return (
                <ButtonBase
                  key={one.value || "world"}
                  role="radio"
                  aria-checked={on}
                  disabled={Boolean(channelLock)}
                  onClick={() => form.put("channel", one.value)}
                  sx={{
                    flex: 1,
                    minWidth: 0,
                    height: 28,
                    px: 0.75,
                    borderRadius: 0.75,
                    typography: "s2",
                    lineHeight: "25px",
                    display: "block",
                    whiteSpace: "nowrap",
                    overflow: "hidden",
                    textOverflow: "ellipsis",
                    fontWeight: on ? 500 : 400,
                    color: on ? "text.primary" : "text.secondary",
                    bgcolor: on ? "background.paper" : "transparent",
                    boxShadow: (theme) =>
                      on ? `0 0 0 1px ${theme.palette.divider}` : "none",
                    "&.Mui-disabled": {
                      color: on ? "text.primary" : "text.disabled",
                    },
                  }}
                >
                  {one.label}
                </ButtonBase>
              );
            })}
          </Stack>
          <Typography
            sx={{ typography: "s3", color: "text.secondary", mt: 0.75 }}
          >
            {channelLock && actor.scenario_names?.length ? (
              <InScenarios
                name={actor.name || actor.id}
                names={actor.scenario_names}
                then="rejoin"
              />
            ) : (
              channelLock?.reason ?? chosen?.description
            )}
          </Typography>
          <Problems form={form} names={["channel"]} />
        </Box>
      </Stack>
      {error && (
        <Alert severity="error" sx={ALERT}>
          {error}
        </Alert>
      )}
      {offline && (
        <Alert severity="info" sx={ALERT}>
          {C.offline}
        </Alert>
      )}
      {conflict && (
        <Alert severity="warning" sx={ALERT}>
          {conflict === "removed" ? F.removedElsewhere : F.changedElsewhere}
        </Alert>
      )}
    </>
  );
}

ActorFormHeader.propTypes = {
  form: ACTOR_FORM_SHAPE.isRequired,
  // `{side}` for a new actor.
  actor: PropTypes.object.isRequired,
  // True even when the typed id is empty.
  idTyped: PropTypes.bool.isRequired,
  suggestedId: PropTypes.string.isRequired,
  idHint: PropTypes.string,
  channelOptions: PropTypes.arrayOf(PropTypes.object).isRequired,
  chosen: PropTypes.object,
  error: PropTypes.string,
  offline: PropTypes.bool,
  conflict: PropTypes.oneOf(["changed", "removed"]),
};

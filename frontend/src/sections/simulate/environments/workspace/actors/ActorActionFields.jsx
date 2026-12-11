import PropTypes from "prop-types";
import {
  Box,
  Checkbox,
  FormControlLabel,
  Stack,
  Typography,
} from "@mui/material";
import { useController } from "react-hook-form";
import { ACTORS_COPY } from "./actors.constants";
import { ACTOR_FORM_SHAPE, OPTIONS_SHAPE } from "./actors.shapes";
import {
  ChoiceView,
  FieldToken,
  Hint,
  Problems,
  Sentence,
  Step,
  Words,
} from "./ActorSentence";

const F = ACTORS_COPY.worldActors.form;
const REMOVE = "__remove";

// While in the run: the world actions they may take, how they act, and how quickly they answer. Sharing an action
// another actor holds alone asks for a yes here.
export default function ActorActionFields({
  form,
  actions,
  unknownActions,
  conflicts,
  shareConfirmed,
  onShare,
  fieldOptions,
}) {
  const { field } = useController({ name: "permitted" });
  const permitted = field.value;
  const describe = (id) =>
    actions.find((one) => one.action === id)?.description || "";
  const left = actions.filter((one) => !permitted.includes(one.action));
  const speaks = Boolean(form.value("channel"));
  const delayed = form.value("timing") === "delayed";
  return (
    <Step n={2} label={speaks ? F.whileSpeaking : F.whileInWorld}>
      <Sentence>
        <Words>{F.mayTake}</Words>
        {permitted.map((id, index) => (
          <Box component="span" key={id}>
            {index > 0 && <Words>{F.andWord}</Words>}
            <ChoiceView
              label={F.heldAction(id)}
              value={id}
              mono
              sentenceCase={false}
              danger={unknownActions.includes(id)}
              options={[
                {
                  value: id,
                  label: id,
                  note: unknownActions.includes(id)
                    ? F.permittedUnknown([id])
                    : describe(id),
                },
                { value: REMOVE, label: F.removeAction },
              ]}
              onPick={(next) =>
                next === REMOVE &&
                form.put(
                  "permitted",
                  permitted.filter((one) => one !== id),
                )
              }
            />
          </Box>
        ))}
        {permitted.length > 0 && left.length > 0 && <Words> </Words>}
        {left.length > 0 ? (
          <ChoiceView
            label={F.permitted}
            value=""
            emptyLabel={permitted.length ? F.anotherAction : F.anAction}
            options={left.map((one) => ({
              value: one.action,
              label: one.action,
              note: one.description,
            }))}
            onPick={(next) => form.put("permitted", [...permitted, next])}
            note={F.permittedHelp}
            mono
            width={340}
          />
        ) : (
          permitted.length === 0 && <Words>{F.noActionsWords}</Words>
        )}
        <Words>.</Words>
      </Sentence>
      <Sentence>
        <Words>{F.howTheyAct}</Words>
        <FieldToken
          form={form}
          name="play"
          label={F.play}
          options={fieldOptions.play}
          note={F.playHelp}
          sentenceCase={false}
          width={340}
        />
        <Words>.</Words>
      </Sentence>
      <Sentence>
        <Words>{F.theyAnswer}</Words>
        <FieldToken
          form={form}
          name="timing"
          label={F.answers}
          options={fieldOptions.response_timing}
        />
        {delayed && (
          <>
            <Words>{F.ofWord}</Words>
            <FieldToken
              form={form}
              name="seconds"
              label={F.seconds}
              type="number"
              suffix={F.secondsSuffix}
              emptyLabel={F.howLong}
              inputProps={{ min: 0 }}
            />
          </>
        )}
        <Words>.</Words>
      </Sentence>
      <Problems
        form={form}
        names={["permitted", "play", "timing", "seconds"]}
        extra={[
          unknownActions.length ? F.permittedUnknown(unknownActions) : "",
        ]}
      />
      {actions.length === 0 && permitted.length === 0 && (
        <Hint>{F.noWorldActions}</Hint>
      )}
      {conflicts.length > 0 && (
        <Stack
          data-testid="actor-permission-conflict"
          spacing={0.5}
          sx={{
            mt: 1,
            p: 1.25,
            borderRadius: 0.75,
            border: "1px solid",
            borderColor: "warning.main",
          }}
        >
          {conflicts.map((one) => (
            <Typography key={one.action} sx={{ typography: "s2" }}>
              {F.permittedConflict(one.action, one.holder_name)}
            </Typography>
          ))}
          <FormControlLabel
            control={
              <Checkbox
                size="small"
                checked={shareConfirmed}
                onChange={(event) => onShare(event.target.checked)}
              />
            }
            label={
              <Typography sx={{ typography: "s2" }}>
                {F.permittedShare}
              </Typography>
            }
          />
        </Stack>
      )}
    </Step>
  );
}

ActorActionFields.propTypes = {
  form: ACTOR_FORM_SHAPE.isRequired,
  actions: PropTypes.arrayOf(
    PropTypes.shape({
      action: PropTypes.string,
      tool: PropTypes.string,
      description: PropTypes.string,
    }),
  ).isRequired,
  // Held actions the world no longer has.
  unknownActions: PropTypes.arrayOf(PropTypes.string).isRequired,
  // Actions only one other actor holds.
  conflicts: PropTypes.arrayOf(
    PropTypes.shape({
      action: PropTypes.string,
      holder_name: PropTypes.string,
    }),
  ).isRequired,
  shareConfirmed: PropTypes.bool,
  // (checked)
  onShare: PropTypes.func.isRequired,
  fieldOptions: PropTypes.shape({
    play: OPTIONS_SHAPE.isRequired,
    response_timing: OPTIONS_SHAPE.isRequired,
  }).isRequired,
};

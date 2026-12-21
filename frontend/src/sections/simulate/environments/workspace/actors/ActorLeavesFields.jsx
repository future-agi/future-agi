import PropTypes from "prop-types";
import { ACTORS_COPY } from "./actors.constants";
import { ACTOR_FORM_SHAPE } from "./actors.shapes";
import { FieldToken, Problems, Sentence, Step, Words } from "./ActorSentence";

const F = ACTORS_COPY.worldActors.form;

// Leaves: their own cap on a trial (lines for someone who speaks, turns for the world), and when they give up or
// hand over.
export default function ActorLeavesFields({ form, capField }) {
  return (
    <Step n={4} label={F.leaves} last>
      <Sentence>
        <Words>{F.giveUp}</Words>
        {capField && (
          <>
            <Words>{F.afterWord}</Words>
            <FieldToken
              form={form}
              name={capField}
              label={F.caps[capField]}
              type="number"
              suffix={F.capUnits[capField]}
              emptyLabel={F.noCap[capField]}
              helper={F.noLimitHelp}
              inputProps={{ min: 1, step: 1 }}
            />
            <Words>{F.orWord}</Words>
          </>
        )}
        <Words>{F.whenWord}</Words>
        <FieldToken
          form={form}
          name="stop_when"
          label={F.stopWhen}
          multiline
          emptyLabel={F.addCondition}
          placeholder={F.stopWhenPlaceholder}
        />
        <Words>.</Words>
      </Sentence>
      <Sentence>
        <Words>{F.handOver}</Words>
        <FieldToken
          form={form}
          name="escalate_when"
          label={F.escalateWhen}
          multiline
          emptyLabel={F.addCondition}
          placeholder={F.escalatePlaceholder}
        />
        <Words>.</Words>
      </Sentence>
      <Problems
        form={form}
        names={[...(capField ? [capField] : []), "stop_when", "escalate_when"]}
      />
    </Step>
  );
}

ActorLeavesFields.propTypes = {
  form: ACTOR_FORM_SHAPE.isRequired,
  // The chosen way of joining's own cap, if it has one.
  capField: PropTypes.oneOf(["max_turns", "max_lines"]),
};

import PropTypes from "prop-types";
import { ACTORS_COPY } from "./actors.constants";
import { ACTOR_FORM_SHAPE, OPTIONS_SHAPE } from "./actors.shapes";
import {
  ChoiceView,
  FieldToken,
  Problems,
  SectionLabel,
  Sentence,
  Words,
} from "./ActorSentence";

const F = ACTORS_COPY.worldActors.form;
const percent = (ratio) => `${Math.round(ratio * 100)}%`;

// The loudness a fixed ratio can take, within the server's bounds and step.
const ratios = ({ min, max, step }) => {
  const out = [];
  for (let at = min; at <= max + 1e-9; at += step)
    out.push(Math.round(at * 1000) / 1000);
  return out;
};

// Who they are, as one sentence, and for someone who speaks how they sound.
export default function ActorWhoFields({
  form,
  chosen,
  fieldOptions,
  loudness,
}) {
  const first = String(form.value("name") ?? "")
    .trim()
    .split(/\s+/)[0];
  const roleRequired = Boolean(chosen?.required_fields?.includes("role"));
  const speaks = Boolean(form.value("channel"));
  const ratio = form.value("loudness_ratio");
  // An accent is a name, so it keeps its capital.
  const voice = (name, label, any) => (
    <FieldToken
      form={form}
      name={name}
      label={label}
      options={[{ value: "", label: any }, ...fieldOptions[name]]}
      sentenceCase={name !== "accent"}
    />
  );
  return (
    <div>
      <SectionLabel>{F.whoTheyAre}</SectionLabel>
      <Sentence>
        <Words>{first ? F.isWord(first) : F.theyAre}</Words>
        <FieldToken
          form={form}
          name="kind"
          label={F.kind}
          options={fieldOptions.kind}
          emptyLabel={F.kindEmpty}
        />
        <Words>, </Words>
        <FieldToken
          form={form}
          name="role"
          label={roleRequired ? F.roleRequired : F.role}
          required={roleRequired}
          emptyLabel={F.roleEmpty}
          placeholder={F.rolePlaceholder}
          helper={F.roleHelp}
        />
        <Words>, </Words>
        <FieldToken
          form={form}
          name="style"
          label={F.style}
          emptyLabel={F.styleEmpty}
          placeholder={F.stylePlaceholder}
          helper={F.styleHelp}
        />
        <Words>.</Words>
      </Sentence>
      <Problems form={form} names={["kind", "role", "style"]} />
      {speaks && (
        <>
          <Sentence>
            <Words>{F.soundsLike}</Words>
            {voice("gender", F.gender, F.anyGender)}
            <Words> </Words>
            {voice("age_group", F.ageGroup, F.anyAge)}
            <Words>{F.withWord}</Words>
            {voice("accent", F.accent, F.anyAccent)}
            {loudness && (
              <>
                <Words>{F.atWord}</Words>
                <ChoiceView
                  label={F.loudness}
                  value={typeof ratio === "number" ? String(ratio) : ""}
                  danger={Boolean(form.problems.loudness_ratio)}
                  options={[
                    {
                      value: "",
                      label: F.loudnessAutomaticShort,
                      note: F.loudnessAutomatic(
                        percent(loudness.automatic[0]),
                        percent(loudness.automatic[1]),
                      ),
                    },
                    ...ratios(loudness).map((one) => ({
                      value: String(one),
                      label: F.loudnessFixed(percent(one)),
                    })),
                  ]}
                  onPick={(next) =>
                    form.put(
                      "loudness_ratio",
                      next === "" ? null : Number(next),
                    )
                  }
                  width={320}
                />
              </>
            )}
            <Words>.</Words>
          </Sentence>
          <Problems
            form={form}
            names={["gender", "age_group", "accent", "loudness_ratio"]}
          />
        </>
      )}
    </div>
  );
}

ActorWhoFields.propTypes = {
  form: ACTOR_FORM_SHAPE.isRequired,
  chosen: PropTypes.object,
  fieldOptions: PropTypes.shape({
    kind: OPTIONS_SHAPE.isRequired,
    gender: OPTIONS_SHAPE.isRequired,
    age_group: OPTIONS_SHAPE.isRequired,
    accent: OPTIONS_SHAPE.isRequired,
  }).isRequired,
  // The loudness bounds when the chosen way of joining has a loudness, else null.
  loudness: PropTypes.shape({
    automatic: PropTypes.arrayOf(PropTypes.number).isRequired,
    min: PropTypes.number.isRequired,
    max: PropTypes.number.isRequired,
    step: PropTypes.number.isRequired,
  }),
};

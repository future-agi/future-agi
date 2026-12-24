import { COMPARE_COPY } from "../../workspace.constants";

// A call our side broke (the simulated caller or its environment) is no test
// of the agent, so it isn't scored: the column says so and where to fix it.
const SIDE_NOTES = {
  simulator: {
    tag: COMPARE_COPY.simulatorTag,
    title: COMPARE_COPY.simulatorTitle,
    fix: COMPARE_COPY.simulatorFix,
  },
  environment: {
    tag: COMPARE_COPY.environmentTag,
    title: COMPARE_COPY.environmentTitle,
    fix: COMPARE_COPY.environmentFix,
  },
  artifact: {
    tag: COMPARE_COPY.artifactTag,
    title: COMPARE_COPY.artifactTitle,
    fix: COMPARE_COPY.artifactFix,
  },
};
export const sideNoteOf = (task) => {
  if (task?.failureCode === "evidence_missing") {
    return SIDE_NOTES.artifact;
  }
  return SIDE_NOTES[task?.failureDomain] ?? null;
};

// The design's purple: dark mode keeps it in primary.darker, not primary.main.
export const purple = (theme) =>
  theme.palette.mode === "dark"
    ? theme.palette.primary.darker
    : theme.palette.primary.main;

import { alpha, darken, lighten } from "@mui/material/styles";
import { dsPalette } from "src/theme/ds-tokens";
import { ANSWER_TYPES } from "../instantEvalPayloads";
import { ERROR_ANSWER, SKIPPED_ANSWER } from "../instantEvalAnswers";

// Stable slots follow the authored label order, not the current count/rank.
// Categories take blue, teal, pink and lime from the data set, each mode with
// its own step: never a status hue (red reads as "couldn't answer") and never
// the Yes or No hue, so a cross-tab of a Yes/No question against a category
// question gives each colour one meaning. Labels and legends still carry
// identity. Never cycle overflow labels onto an earlier categorical slot.
const lightPalette = dsPalette("light");
const darkPalette = dsPalette("dark");
export const CATEGORY_SLOTS = [1, 2, 4, 6];
export const CATEGORY_COLORS = CATEGORY_SLOTS.map((i) => lightPalette.data[i]);
export const CATEGORY_COLORS_DARK = CATEGORY_SLOTS.map(
  (i) => darkPalette.data[i],
);
// Eight category hues per mode, for a view that names up to eight categories
// (a report's category share): the four above, then a lighter step of each.
// Lightening keeps each hue, so none moves toward a status, Yes or No hue,
// and slots five to eight are told apart from the first four and from the
// grey that the catch-all keeps for itself. Each still carries text at 4.5:1
// with one of the two inks. Instant eval's own answers keep the four.
const LIGHTER_STEP = { light: 0.35, dark: 0.5 };
const eightHues = (palette) => {
  const hues = CATEGORY_SLOTS.map((i) => palette.data[i]);
  return [
    ...hues,
    ...hues.map((hue) => lighten(hue, LIGHTER_STEP[palette.mode])),
  ];
};
export const EXTENDED_CATEGORY_COLORS = {
  light: eightHues(lightPalette),
  dark: eightHues(darkPalette),
};
// Twelve per mode for the Insights hub, whose report bar names a report's
// largest categories whatever their slot, so a report saved with more than
// eight categories still needs a hue for the ones past the eighth: the eight
// above, then a darker step of the four. Darkening keeps each hue as well,
// and each darker step carries the light ink at 4.5:1.
const DARKER_STEP = { light: 0.35, dark: 0.5 };
const twelveHues = (palette) => [
  ...eightHues(palette),
  ...CATEGORY_SLOTS.map((i) =>
    darken(palette.data[i], DARKER_STEP[palette.mode]),
  ),
];
export const HUB_CATEGORY_COLORS = {
  light: twelveHues(lightPalette),
  dark: twelveHues(darkPalette),
};
// The catch-all answer stays neutral and explicitly named.
export const CATCH_ALL_COLOR = lightPalette.text.disabled;
export const CATCH_ALL_COLOR_DARK = darkPalette.text.disabled;
const CATCH_ALL =
  /^(something else|anything else|other|others|other reason|none|none of (these|the above)|n\/a|unknown|unclear|not sure|misc(ellaneous)?)$/i;
export const isCatchAll = (label) => CATCH_ALL.test(String(label ?? "").trim());
// Labels beyond the four category slots share neutral marks, never another
// category's hue; names, tooltips and small multiples still expose each label
// separately with unchanged counts/actions.
export const OTHER_CATEGORY_COLOR = lightPalette.text.disabled;

// Boolean answers use two fixed brand slots, not success/failure colours:
// "No" is not necessarily bad ("Did the user ask for a human?"), so Yes is the
// brand purple and No the guide's amber.
export const YES_COLOR = lightPalette.dataBrand[0];
export const NO_COLOR = lightPalette.dataBrand[3];
export const YES_COLOR_DARK = darkPalette.dataBrand[0];
export const NO_COLOR_DARK = darkPalette.dataBrand[3];

/**
 * The hue of the label at `index` (0-based), for a light or dark surface; a
 * catch-all label (`label`) is neutral.
 */
export function categoryColor(index, mode = "light", label) {
  if (isCatchAll(label))
    return mode === "dark" ? CATCH_ALL_COLOR_DARK : CATCH_ALL_COLOR;
  const colors = mode === "dark" ? CATEGORY_COLORS_DARK : CATEGORY_COLORS;
  return index >= 0 && index < colors.length
    ? colors[index]
    : mode === "dark"
      ? darkPalette.text.disabled
      : OTHER_CATEGORY_COLOR;
}

// One answer's color: Yes in purple, No in amber (each mode's own step),
// categories by position, failures and skips muted.
export function answerColor(item, answer, theme) {
  if (answer === ERROR_ANSWER)
    return alpha(theme.palette.status.danger.solid, 0.45);
  if (answer === SKIPPED_ANSWER)
    return alpha(theme.palette.status.neutral.solid, 0.45);
  if (item.answerType === ANSWER_TYPES.CATEGORY)
    return categoryColor(
      item.labels.indexOf(answer),
      theme.palette.mode,
      answer,
    );
  const dark = theme.palette.mode === "dark";
  if (answer === "Yes") return dark ? YES_COLOR_DARK : YES_COLOR;
  return dark ? NO_COLOR_DARK : NO_COLOR;
}

/**
 * An answer's colour where the question names the answer you want less of
 * (a Yes/No question's problem answer): that one in the danger colour and
 * the other grey, as the hub's question rail draws them. Without a problem
 * answer, and for anything but Yes or No, its own colour.
 */
export function problemAnswerColor(item, answer, theme) {
  const problem = item?.problemAnswer;
  const yesNo = answer === "Yes" || answer === "No";
  if (item?.answerType !== ANSWER_TYPES.YES_NO || !problem || !yesNo)
    return answerColor(item, answer, theme);
  return answer === problem
    ? theme.palette.status.danger.solid
    : theme.palette.text.disabled;
}

// The distribution's entries in display order: labels, then failures, then
// skips.
export function distributionEntries(summary) {
  return [
    ...summary.labels.map((entry) => ({ ...entry, answer: entry.label })),
    ...(summary.errors.count
      ? [{ ...summary.errors, answer: ERROR_ANSWER, muted: true }]
      : []),
    ...(summary.skipped.count
      ? [{ ...summary.skipped, answer: SKIPPED_ANSWER, muted: true }]
      : []),
  ];
}

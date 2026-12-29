import _ from "lodash";
import { AGENT_TYPES } from "src/sections/agents/constants";
import {
  AccentOptions,
  chatOptionSettings,
  LanguageOptions,
} from "../PersonaCreateEdit/common";

// Label / value rows for the Persona info drawer. Every row has a label;
// rows with no value are left out so nothing shows up unlabelled or blank.

const toList = (value) => {
  if (Array.isArray(value)) return value;
  if (value === null || value === undefined) return [];
  return [value];
};

const joinValues = (value, format = (item) => item) =>
  toList(value)
    .map((item) => (typeof item === "string" ? item.trim() : item))
    .filter((item) => item !== null && item !== undefined && item !== "")
    .map((item) => format(String(item)))
    .join(", ");

const upperFirst = (item) => _.upperFirst(item);

const sentenceCase = (text) =>
  text ? text.charAt(0).toUpperCase() + text.slice(1).toLowerCase() : text;

const accentLabel = (value) =>
  AccentOptions.find((option) => option.value === value)?.label ??
  upperFirst(value);

// Saved languages are option values ("chinese"); show the option label.
// Values outside the list (e.g. "en") are shown as saved.
const languageLabel = (value) =>
  LanguageOptions.find((option) => option.value === value)?.label ?? value;

const onOff = (value) => {
  if (value === true) return "On";
  if (value === false) return "Off";
  return "";
};

const yesNo = (value) => {
  if (value === true) return "Yes";
  if (value === false) return "No";
  return "";
};

const withValues = (rows) => rows.filter((row) => Boolean(row.value));

export const getBasicInfoRows = (persona) =>
  withValues([
    { label: "Gender", value: joinValues(persona?.gender, upperFirst) },
    { label: "Age", value: joinValues(persona?.ageGroup) },
    { label: "Location", value: joinValues(persona?.location) },
    { label: "Profession", value: joinValues(persona?.occupation) },
    { label: "Languages", value: joinValues(persona?.languages, languageLabel) },
  ]);

export const getBehaviourRows = (persona) =>
  withValues([
    { label: "Personality", value: joinValues(persona?.personality) },
    {
      label: "Communication style",
      value: joinValues(persona?.communicationStyle),
    },
    ...(persona?.simulationType === AGENT_TYPES.CHAT
      ? []
      : [{ label: "Accent", value: joinValues(persona?.accent, accentLabel) }]),
  ]);

export const getConversationRows = (persona) =>
  withValues([
    { label: "Multilingual", value: onOff(persona?.multilingual) },
    {
      label: "Conversation speed",
      value: joinValues(persona?.conversationSpeed),
    },
    { label: "Background noise", value: yesNo(persona?.backgroundSound) },
    {
      label: "Finished speaking sensitivity",
      value: joinValues(persona?.finishedSpeakingSensitivity),
    },
    {
      label: "Interrupt sensitivity",
      value: joinValues(persona?.interruptSensitivity),
    },
  ]);

export const getChatRows = (persona) =>
  withValues(
    chatOptionSettings.map((setting) => ({
      label: sentenceCase(setting.title),
      value: joinValues(persona?.[setting.fieldName], upperFirst),
    })),
  );

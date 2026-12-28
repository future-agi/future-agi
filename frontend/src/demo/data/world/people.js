/* Invented people and ids several sample areas share. */
import { uid } from "../../ids";

const persona = (
  name,
  age,
  occupation,
  personality,
  style,
  accent = "American",
) => ({
  name,
  age,
  occupation,
  personality,
  style,
  accent,
  gender: "",
  location: "United States",
});

export const PERSONAS = [
  persona("Nora Bell", "32-40", "Teacher", "Patient", "Polite and brief"),
  persona("Theo Grant", "25-32", "Chef", "Impatient", "Short, direct messages"),
  persona(
    "Ines Duarte",
    "40-50",
    "Nurse",
    "Friendly",
    "Chatty, adds extra detail",
    "Portuguese",
  ),
  persona(
    "Walter Finch",
    "60+",
    "Retired",
    "Confused",
    "Asks the same thing twice",
  ),
  persona(
    "Kofi Mensah",
    "32-40",
    "Engineer",
    "Analytical",
    "Precise, gives order numbers",
  ),
  persona("Lena Voss", "18-25", "Student", "Casual", "Informal, no capitals"),
  persona(
    "Ravi Nair",
    "40-50",
    "Shop owner",
    "Sceptical",
    "Questions every answer",
    "Indian",
  ),
];

export const AGENT_IDS = Object.fromEntries(
  ["store", "clinic", "hotel", "parcel", "picking"].map((key) => [
    key,
    uid(`agent:${key}`),
  ]),
);

const IDS = {
  "Demo user": uid("user:me"),
  "Priya Shah": uid("user:priya"),
  "Marcus Reid": uid("user:marcus"),
};
/** `{id, name}` for someone who did something; null when it was the product. */
export const actorRef = (name) => (IDS[name] ? { id: IDS[name], name } : null);

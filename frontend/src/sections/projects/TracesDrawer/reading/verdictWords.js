import { grouped } from "../reader/readerText";
import { cap, clock, dateOf, dayOf } from "../reader/words";
import { isPlaced, isWrong } from "./verdictModel";

// What the screen, a list and the cards say of a reading that somebody
// checked. `broke` is the number of the turn where the reading says it broke,
// as the reading counts. That number is never shown: `numberOf(turn)` gives
// the turn's number on the screen, or null where that is not known.

/** Who said it, inside a sentence: "you", a name. */
export function whoOf(said) {
  if (said.mine) return "you";
  if (!said.by) return "a former member";
  return said.by.name || "a teammate";
}

const unknown = () => null;

/** Where it broke instead, as the end of a sentence: "nothing broke", "broke
 * in turn 6". Empty when they left it at "wrong". */
export function placeOf(said, broke, numberOf = unknown) {
  if (!isWrong(said)) return "";
  if (said.nothing_broke) return "nothing broke";
  if (!isPlaced(said)) return "";
  if (said.turn === broke) return "another reason";
  const n = numberOf(said.turn);
  return n === null ? "broke in another turn" : `broke in turn ${n}`;
}

/** What a person said, after their name: "right", "wrong, nothing broke". */
const wordOf = (said, broke, numberOf) =>
  [said.verdict, placeOf(said, broke, numberOf)].filter(Boolean).join(", ");

/** Who says what of a reading, as `[name, rest]`: only a name may be cut.
 * "Asha: wrong, nothing broke.", "Found wrong by you: nothing broke." */
export function stateParts(said, broke, numberOf) {
  if (!said) return ["", "AI reading, not reviewed."];
  if (!said.mine) {
    return [cap(whoOf(said)), `: ${wordOf(said, broke, numberOf)}.`];
  }
  if (!isWrong(said)) return ["", "AI reading, found right by you."];
  const place = placeOf(said, broke, numberOf);
  return ["", `Found wrong by you${place ? `: ${place}` : ""}.`];
}

export const stateWords = (said, broke, numberOf) =>
  stateParts(said, broke, numberOf).join("");

/** Every person's word on a reading, one line each, with its moment. */
export const everyWord = (list, broke, numberOf) =>
  list.map((said) => {
    const at = dateOf(said.at);
    const when = at ? `, ${dayOf(at)}, ${clock(at)}` : "";
    return `${cap(whoOf(said))}: ${wordOf(said, broke, numberOf)}${when}`;
  });

/** What a row of a list, or a card, says of a conversation somebody
 * checked. */
export function rowWords(said, broke) {
  if (!said) return "";
  if (!isWrong(said)) return "Found right";
  if (said.nothing_broke) return "Nothing broke";
  return isPlaced(said) && said.turn !== broke
    ? "Broke in another turn"
    : "Found wrong";
}

/** "9 of 58 checked, 8 right, 1 wrong", for the head of a list; nothing
 * before the first one is checked. */
export function tally(checked, total) {
  if (!(checked?.total > 0)) return "";
  const wrong = checked.total - checked.right;
  return [
    `${grouped(checked.total)} of ${grouped(total)} checked`,
    checked.right > 0 && `${grouped(checked.right)} right`,
    wrong > 0 && `${grouped(wrong)} wrong`,
  ]
    .filter(Boolean)
    .join(", ");
}

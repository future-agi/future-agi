import { grouped } from "../reader/readerText";
import { cap, clock, dateOf, dayOf } from "../reader/words";
import { isPlaced, isQuiet, isWrong } from "./verdictModel";

// What the reader, the list and the cards say of a reading that somebody
// checked. `broke` is the number of the turn where the reading says it broke.

/** Who said it, inside a sentence: "you", a name. */
export function whoOf(said) {
  if (said.mine) return "you";
  if (!said.by) return "a former member";
  return said.by.name || "a teammate";
}

/** Where it broke instead, as the end of a sentence: "nothing broke", "broke
 * in turn 6". Empty when they left it at "wrong". */
export function placeOf(said, broke) {
  if (!isWrong(said)) return "";
  if (said.nothing_broke) return "nothing broke";
  if (!isPlaced(said)) return "";
  return said.turn === broke ? "another reason" : `broke in turn ${said.turn}`;
}

/** What a person said, after their name: "right", "wrong, nothing broke". */
const wordOf = (said, broke) =>
  [said.verdict, placeOf(said, broke)].filter(Boolean).join(", ");

/** Who says what of a reading, as `[name, rest]`: only a name may be cut.
 * "Asha: wrong, nothing broke." */
export const stateParts = (said, broke) =>
  said
    ? [cap(whoOf(said)), `: ${wordOf(said, broke)}.`]
    : ["", "AI reading, not reviewed."];

export const stateWords = (said, broke) => stateParts(said, broke).join("");

/** Every person's word on a reading, one line each, with its moment. */
export const everyWord = (list, broke) =>
  list.map((said) => {
    const at = dateOf(said.at);
    const when = at ? `, ${dayOf(at)}, ${clock(at)}` : "";
    return `${cap(whoOf(said))}: ${wordOf(said, broke)}${when}`;
  });

/** What a row of a list, or a card, says of a conversation somebody
 * checked. */
export function rowWords(said, broke) {
  if (!said) return "";
  if (!isWrong(said)) return "Found right";
  if (said.nothing_broke) return "Nothing broke";
  return isPlaced(said) && said.turn !== broke
    ? `Moved to turn ${said.turn}`
    : "Found wrong";
}

/** "9 of 108 checked, 8 right", for the head of a list; nothing before the
 * first one is checked. */
export const tally = (checked, total) =>
  checked?.total > 0
    ? `${grouped(checked.total)} of ${grouped(total)} checked, ${grouped(checked.right)} right`
    : "";

/** Of a reading nobody can judge here. */
export const UNJUDGED = {
  list: [],
  newest: null,
  mine: null,
  broke: null,
  wrong: false,
  quiet: false,
  at: null,
  by: "",
  can: false,
  places: false,
};

/**
 * People's words (useVerdicts) on the conversation `model` shows: `wrong` and
 * `quiet` by the newest one, `at` the turn it names, as the page counts them,
 * `by` whose it is; `can`: whether one may answer here, `places`: whether a
 * turn can be named. A recorded call is one turn for the server.
 */
export function readVerdict(model, verdict) {
  if (!verdict || model.unread) return UNJUDGED;
  const { list, newest, mine } = verdict;
  const { turns } = model;
  const broke = model.brokeAt ? turns[model.brokeAt - 1].no : null;
  const wrong = isWrong(newest);
  const named = wrong && isPlaced(newest) ? newest.turn : null;
  return {
    list,
    newest,
    mine,
    broke,
    wrong,
    quiet: isQuiet(newest, broke),
    at: turns.find((x) => x.no === named)?.n ?? null,
    by: newest ? whoOf(newest) : "",
    can: verdict.can && model.msgs.length > 0,
    places: !turns.some((x, k) => k > 0 && x.turn === turns[k - 1].turn),
  };
}

/** The turn where it broke by the best knowledge there is, as the page counts
 * them: a person's place goes before the reading's. */
export const brokeNow = (model, verdict) =>
  verdict?.quiet ? verdict.at : model.brokeAt;

/** What stands at a turn: "Broke here", "Broke here, by Asha", "The reading
 * says it broke here", or nothing. */
export function hereWords(model, n, verdict) {
  if (verdict?.at === n) return `Broke here, by ${verdict.by}`;
  if (n !== model.brokeAt) return "";
  return verdict?.quiet ? "The reading says it broke here" : "Broke here";
}

/** The same at the end of a turn's name: ", broke here". */
export function hereName(model, n, verdict) {
  const words = hereWords(model, n, verdict);
  if (!words) return "";
  return verdict?.quiet && verdict.at !== n
    ? ", where the reading says it broke"
    : `, b${words.slice(1)}`;
}

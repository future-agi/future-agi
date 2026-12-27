// What people's words on a reading do to it. A word is what the server sends:
// `{verdict: "right" | "wrong", nothing_broke, turn, by, mine, at}`; everybody
// has one, and the newest one stands for the reading. Red is the best
// knowledge there is, and a person's goes before the AI's: once the newest
// word is "wrong" the red of the reading is quiet for everybody, unless that
// person means the same place.

export const isWrong = (said) => said?.verdict === "wrong";

/** Whether a word names the turn where it really broke. */
export const isPlaced = (said) =>
  said?.turn !== null && said?.turn !== undefined;

/** Whether the red of the reading goes quiet. `broke` is the number of the
 * turn where the reading says it broke. */
export const isQuiet = (said, broke) =>
  isWrong(said) && !(isPlaced(said) && said.turn === broke);

export const RIGHT = { verdict: "right", nothing_broke: false, turn: null };
export const WRONG = { verdict: "wrong", nothing_broke: false, turn: null };

/** What one says by pressing Right or Wrong: the same again takes it back. */
export const pressed = (mine, word) =>
  mine?.verdict === word.verdict ? null : word;

/** What one says by naming the place, after Wrong: that nothing broke, or a
 * turn. The same again leaves it at "wrong". */
export function placed(mine, place) {
  const same = place.nothing_broke
    ? mine?.nothing_broke
    : isPlaced(mine) && mine.turn === place.turn;
  return same ? WRONG : { ...WRONG, ...place };
}

/** The words on a reading with one's own as `word` (null: taken back), before
 * the server has answered. */
export function withMine(list, word, at) {
  const others = list.filter((said) => !said.mine);
  return word ? [{ ...word, by: null, mine: true, at }, ...others] : others;
}

/** How many are checked, and right, once the newest word on one of them is
 * `now` and no longer `was`. */
export function counted(checked, was, now) {
  if (!checked) return checked;
  const right = (said) => (said?.verdict === "right" ? 1 : 0);
  return {
    total: checked.total + (now ? 1 : 0) - (was ? 1 : 0),
    right: checked.right + right(now) - right(was),
  };
}

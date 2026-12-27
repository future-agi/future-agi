import { createContext, useContext } from "react";
import { UNJUDGED } from "./verdictWords";

/** What people say of the reading of the open conversation (readVerdict) and
 * `answer(word)`. Beside the reader's own context: a word changes nothing of
 * the conversation, so only what speaks of it is drawn again. */
export const VerdictContext = createContext({ ...UNJUDGED, answer: () => {} });
export const useVerdict = () => useContext(VerdictContext);

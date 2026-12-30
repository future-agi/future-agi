import { createContext, useContext } from "react";

/**
 * What the page's owner (OmegaReauth.jsx) offers. Without an owner nothing is
 * needed and there is no button, so every reader works on its own as well.
 */
export const ReauthContext = createContext(
  Object.freeze({
    /** Omega wants a confirmation now. */
    needed: false,
    /** How often that ended since the page opened. */
    confirmed: 0,
    /** { title, body, notice } for this person's session, or null. */
    copy: null,
    /** { label, onClick } */
    action: null,
    /** A second way, for those who have one. */
    secondaryAction: null,
    /** Signs out, then opens the sign-in page with the way back here. */
    signIn: null,
  }),
);

export const useOmegaReauth = () => useContext(ReauthContext);

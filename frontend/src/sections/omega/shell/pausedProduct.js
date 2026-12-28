import { createContext, useContext } from "react";

// True below the gate of a product that is paused and whose pages stay open
// all the same (ProductGate.jsx), so that they can say so.
export const PausedProductContext = createContext(false);

export const useIsProductPaused = () => useContext(PausedProductContext);

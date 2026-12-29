// Phone means narrower than 640px (the board switches from a table to cards).
import { useMediaQuery } from "@mui/material";

export const PHONE_QUERY = "(max-width:639.95px)";

export default function useIsPhone() {
  return useMediaQuery(PHONE_QUERY, { noSsr: true });
}

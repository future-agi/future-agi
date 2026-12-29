import { useMediaQuery } from "@mui/material";

/** One phone width for page layouts: under 640 px. */
export const PHONE_QUERY = "(max-width:639.95px)";

/** True when the viewport is a phone (< 640 px). */
export default function usePhone() {
  return useMediaQuery(PHONE_QUERY, { noSsr: true });
}

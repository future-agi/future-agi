import { useRef } from "react";

// The last answer stays on screen while a new filter loads, so rows never flash to a skeleton.
export default function useShownData(query) {
  const last = useRef(undefined);
  if (query.data !== undefined) last.current = query.data;
  return query.isError ? query.data : last.current;
}

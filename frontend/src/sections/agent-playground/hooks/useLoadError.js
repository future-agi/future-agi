import { useState } from "react";

export default function useLoadError(query) {
  const { data, error, isError, isFetching, errorUpdateCount } = query;
  const [lastError, setLastError] = useState(null);
  if (error && error !== lastError) setLastError(error);

  const retrying = !data && errorUpdateCount > 0 && isFetching;

  return {
    failed: retrying || (isError && !data),
    error: error ?? lastError,
    retrying,
  };
}

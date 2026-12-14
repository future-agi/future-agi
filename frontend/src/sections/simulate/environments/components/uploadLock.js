import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useId,
  useState,
} from "react";

// Uploads in flight under a drawer, so it can't close and lose them. Outside a
// provider, reporting does nothing.
export const UploadLockContext = createContext(null);

export function useReportUpload(active) {
  const report = useContext(UploadLockContext);
  const id = useId();
  useEffect(() => {
    report?.(id, Boolean(active));
  }, [report, id, active]);
  useEffect(() => () => report?.(id, false), [report, id]);
}

/** [anything uploading, report] — pass report to UploadLockContext. */
export function useUploadLock() {
  const [active, setActive] = useState({});
  const report = useCallback(
    (id, flag) =>
      setActive((was) =>
        Boolean(was[id]) === flag ? was : { ...was, [id]: flag },
      ),
    [],
  );
  return [Object.values(active).some(Boolean), report];
}

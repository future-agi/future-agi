import { useCallback } from "react";
import { useSearchParams } from "react-router-dom";

import { REPLACES_PARAM } from "../../buildDrawer/buildDraft";
import ReplacedEnvPrompt from "../ReplacedEnvPrompt";

export default function ReplacedEnvironmentOffer({
  currentId,
}: {
  currentId?: string;
}) {
  const [searchParams, setSearchParams] = useSearchParams();
  // Set by New build on a stopped build; offers to delete the environment it replaces.
  const replacedId = searchParams.get(REPLACES_PARAM);
  const clearReplaced = useCallback(
    () =>
      setSearchParams(
        (current) => {
          const q = new URLSearchParams(current);
          q.delete(REPLACES_PARAM);
          return q;
        },
        { replace: true },
      ),
    [setSearchParams],
  );

  return (
    <ReplacedEnvPrompt
      replacedId={replacedId}
      currentId={currentId}
      onDone={clearReplaced}
    />
  );
}

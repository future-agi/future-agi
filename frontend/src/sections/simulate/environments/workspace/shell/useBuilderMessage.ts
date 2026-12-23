import { useEffect } from "react";
import { useLocation, useNavigate } from "react-router-dom";

import { injectComposerScaffold } from "../../buildEnvironment/console/composerScaffoldBus";

// A message another page left for the builder (Add cases on the launch form):
// pinned once the chat is mounted, then dropped so a reload doesn't pin it again.
export default function useBuilderMessage(chatMounted: boolean) {
  const navigate = useNavigate();
  const location = useLocation();
  const builderMessage = location.state?.builderMessage;
  useEffect(() => {
    if (!builderMessage || !chatMounted) return;
    injectComposerScaffold(builderMessage);
    navigate(`${location.pathname}${location.search}`, {
      replace: true,
      state: null,
    });
  }, [
    builderMessage,
    chatMounted,
    location.pathname,
    location.search,
    navigate,
  ]);
}

import { useEffect, useState } from "react";

import { BUILD_COPY, elapsedWords } from "./designReview.constants";

interface BuildElapsedProps {
  // When the attempt started, in ms.
  since: number;
  attempt: number;
}

/** How long the build has run. It ticks here so the strip around it doesn't. */
export default function BuildElapsed({ since, attempt }: BuildElapsedProps) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  const elapsed = elapsedWords(now - since);
  return (
    <>
      {attempt > 1
        ? BUILD_COPY.retryAfter(attempt, elapsed)
        : BUILD_COPY.after(elapsed)}
    </>
  );
}

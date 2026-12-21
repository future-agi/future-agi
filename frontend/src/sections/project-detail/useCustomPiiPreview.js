import { useEffect, useMemo, useState } from "react";

import { previewCustomPiiRules } from "./customPiiRules";

export const CUSTOM_PII_PREVIEW_TIMEOUT_MS = 1000;

const EMPTY_PREVIEW = { text: "", invalid: [] };

/**
 * Preview of the custom rules over a sample. ``payload`` is the JSON of
 * ``[sample, rules]`` (compared by value). The evaluation runs in a Web Worker
 * that is terminated after CUSTOM_PII_PREVIEW_TIMEOUT_MS, so a rule that
 * backtracks catastrophically in JavaScript cannot freeze the tab. Without
 * Worker support (older test environments) it evaluates inline.
 */
export function useCustomPiiPreview(payload) {
  const supportsWorker = typeof Worker !== "undefined";
  const inline = useMemo(() => {
    if (supportsWorker) return null;
    const [sample, rules] = JSON.parse(payload);
    return previewCustomPiiRules(sample, rules);
  }, [payload, supportsWorker]);
  const [result, setResult] = useState(EMPTY_PREVIEW);

  useEffect(() => {
    if (!supportsWorker) return undefined;
    const [sample, rules] = JSON.parse(payload);
    let worker;
    try {
      worker = new Worker(
        new URL("./customPiiPreview.worker.js", import.meta.url),
        { type: "module" },
      );
    } catch {
      setResult({ text: sample, invalid: ["the preview is unavailable"] });
      return undefined;
    }
    const finish = (next) => {
      clearTimeout(timer);
      worker.terminate();
      setResult(next);
    };
    worker.onmessage = (event) => finish(event.data);
    worker.onerror = () =>
      finish({ text: sample, invalid: ["a pattern the preview cannot run"] });
    const timer = setTimeout(
      () =>
        finish({
          text: sample,
          invalid: ["a pattern that took too long to evaluate"],
        }),
      CUSTOM_PII_PREVIEW_TIMEOUT_MS,
    );
    worker.postMessage({ sample, rules });
    return () => {
      clearTimeout(timer);
      worker.terminate();
    };
  }, [payload, supportsWorker]);

  return inline ?? result;
}

// Runs the custom PII preview off the main thread: a pattern the server
// accepts can still backtrack for a very long time in a JavaScript engine, and
// the page terminates this worker when it does not answer in time.
import { previewCustomPiiRules } from "./customPiiRules";

self.onmessage = (event) => {
  const { sample, rules } = event.data;
  self.postMessage(previewCustomPiiRules(sample, rules));
};

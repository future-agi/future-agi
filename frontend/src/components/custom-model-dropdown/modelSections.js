import { providerDisplayName } from "src/utils/providerDisplayName";
import { pickerEligibility } from "./common";

// "Needs an OpenAI key": the line that heads the models of one provider that
// cannot run until its key is added. The provider reads as its key card does.
export const keyGroupLine = (provider) => {
  const name = providerDisplayName(provider);
  return `Needs ${/^[AEIOU]/i.test(name) ? "an" : "a"} ${name} key`;
};

export const READY_HEADING = "Ready to run";

const isModel = (option) => option && option.value !== "no";

/**
 * Splits a model list into the groups the menu draws.
 *
 * With `requireUserApiKey`, models that can run come first (under "Ready to
 * run" once some model needs a key), then one group per provider whose key is
 * missing: its line is said once there, never on each row. Models that cannot
 * run for another reason keep their own row text and come last. Every group
 * keeps the server's order. Without `requireUserApiKey`, or when no model
 * needs a key, the list is one group with no heading.
 *
 * @returns {{key: string, kind: "plain"|"ready"|"needs-key", provider?: string,
 *   line?: string, items: {option: object, index: number}[]}[]}
 */
export function modelSections(options, { requireUserApiKey } = {}) {
  const items = (options ?? []).map((option, index) => ({ option, index }));
  if (!requireUserApiKey) return [{ key: "all", kind: "plain", items }];

  const runnable = [];
  const refused = [];
  const byProvider = new Map();
  items.forEach((item) => {
    if (!isModel(item.option)) return runnable.push(item);
    const { selectable, needsProviderSetup } = pickerEligibility(item.option);
    if (selectable) return runnable.push(item);
    if (!needsProviderSetup) return refused.push(item);
    const provider = item.option.providers ?? "";
    if (!byProvider.has(provider)) byProvider.set(provider, []);
    byProvider.get(provider).push(item);
  });

  if (!byProvider.size) {
    return [{ key: "all", kind: "plain", items: [...runnable, ...refused] }];
  }
  const sections = [];
  if (runnable.some((item) => isModel(item.option))) {
    sections.push({ key: "ready", kind: "ready", items: runnable });
  } else if (runnable.length) {
    sections.push({ key: "ready", kind: "plain", items: runnable });
  }
  byProvider.forEach((group, provider) =>
    sections.push({
      key: `needs-${provider}`,
      kind: "needs-key",
      provider,
      line: keyGroupLine(provider),
      items: group,
    }),
  );
  if (refused.length) {
    sections.push({ key: "refused", kind: "plain", items: refused });
  }
  return sections;
}

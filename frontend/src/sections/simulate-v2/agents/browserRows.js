/*
  What the Definition tab shows for a browser or computer-use agent (T36):
  how it works the browser, what it runs on, and the sites each environment
  lets it open. Read from what was saved at connect; nothing is guessed.
*/
import { BROWSER_FRAMEWORKS, VIEWPORTS, allowedSitesOf } from "../_mock/browserAgents";
import { CONTROL, controlOf } from "../_mock/computerUse";

const FRAMEWORK_EXTRA = { cua: "OpenAI computer use", puppeteer: "Puppeteer", custom: "Custom CDP" };

export const browserRowsOf = (agent, state) => {
  const v = agent?.values || {};
  const c = CONTROL[controlOf(agent)];
  const fw = v.framework || agent?.framework;
  const view = VIEWPORTS.find((x) => x.id === v.viewport);
  const model = v.model || agent?.model;
  const rows = [
    { label: "Works by", value: `${c.label} · ${c.sees.toLowerCase()}` },
    { label: "Sends", value: c.sends },
  ];
  if (fw) rows.push({ label: "Framework", value: BROWSER_FRAMEWORKS[fw]?.label || FRAMEWORK_EXTRA[fw] || fw });
  if (model) rows.push({ label: "Model", value: model });
  if (view) rows.push({ label: "Window", value: view.label });
  if (v.startUrl) rows.push({ label: "First page", value: v.startUrl.replace(/^https?:\/\//, "") });
  (agent?.usedIn || []).forEach((u) => {
    const env = (state?.myEnvironments || []).find((e) => e.id === u.envId) || { id: u.envId };
    const sites = allowedSitesOf(env, state?.byEnv?.[u.envId]);
    rows.push({
      label: `Sites · ${u.envName}`,
      value: sites.length ? sites.join(", ") : "None allowed yet",
    });
  });
  return rows;
};

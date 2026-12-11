import { paths } from "src/routes/paths";

const PAGE_TITLES = [
  [`${paths.dashboard.gateway.root}/monitoring/rules`, "Alerts"],
  [paths.dashboard.gateway.models, "Models"],
  [paths.dashboard.gateway.providers, "Providers"],
  [paths.dashboard.gateway.accounts, "Connected accounts"],
  [paths.dashboard.gateway.keys, "Gateway keys"],
  [paths.dashboard.gateway.logs, "Logs"],
  [paths.dashboard.gateway.guardrails.root || paths.dashboard.gateway.guardrails, "Guardrails"],
  [paths.dashboard.gateway.budgets, "Budgets"],
  [paths.dashboard.gateway.playground, "Playground"],
  [paths.dashboard.gateway.settings, "Settings"],
  [paths.dashboard.gateway.overview, "Overview"],
];

export function gatewayPageTitle(pathname) {
  if (!pathname) return null;
  if (pathname === paths.dashboard.gateway.overview) return "Overview";
  const match = PAGE_TITLES.find(
    ([path]) =>
      typeof path === "string" &&
      path !== paths.dashboard.gateway.overview &&
      (pathname === path || pathname.startsWith(`${path}/`)),
  );
  return match ? match[1] : null;
}

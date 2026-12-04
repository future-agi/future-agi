/*
  Verification on simulated sites (T47): the held-back scenarios re-run on the
  same sites the search ran on, each reset to its seed first, and what the
  agent changed is checked against the site's recorded state. This is the
  one line every place that shows verification evidence says it with.
*/
import { browserAppOf } from "./runStream";
import { simSitesOf, siteChangesOf, siteHostOfApp, siteReleaseOf } from "./simSites";

const APPS = ["todo", "game", "admin"];
const appOfHost = (host) => APPS.find((a) => siteHostOfApp(a) === host) || "admin";

/**
 * One line per site the held-back scenarios ran on:
 * "Acme Admin 1.1 · reset before each trial · 2 changes checked".
 * Empty for an environment with no simulated sites. With no scenarios to go
 * by, every site of the environment is named.
 */
export const siteChecksOf = (env, tasks = []) => {
  if (!env) return [];
  const sites = simSitesOf(env.templateId || env.id);
  if (!sites.length) return [];
  const hosts = new Set(
    (tasks || []).map((t) => siteHostOfApp(browserAppOf(t))),
  );
  const used = sites.filter((s) => hosts.has(s.host));
  return (used.length ? used : sites).map((site) => {
    const n = siteChangesOf(appOfHost(site.host), []).length;
    return `${siteReleaseOf(site)} · reset before each trial · ${n} ${n === 1 ? "change" : "changes"} checked`;
  });
};

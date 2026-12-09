import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import process from "node:process";
import { describe, expect, it } from "vitest";

import noneAdded from "../__fixtures__/catalog-none-added.json";
import { filterApps, rankBySearch, searchMatch } from "../catalog-model";

// The catalogue bundled with the backend, read as the API's app card reads
// it: id, name, description, vendor, tags and categories.
// Tests run from frontend/, beside the backend's tree.
const bundle = JSON.parse(
  readFileSync(
    resolve(
      process.cwd(),
      "../futureagi/agentcc/connector_catalog/catalog.json",
    ),
    "utf8",
  ),
);
const realApps = bundle.apps.map((app) => ({
  id: app.id,
  name: app.name,
  description: app.description,
  vendor: { name: app.vendor?.name },
  tags: app.tags || [],
  ee_category: app.eeCategory,
  categories: app.categories || [],
}));

const ALL = { view: "all", search: "", category: null, auth: null };
const names = (apps) => apps.map((app) => app.name);
const byName = (name) => realApps.find((app) => app.name === name);

describe("search relevance on the bundled catalogue", () => {
  it("puts GitHub, then GitLab, first for 'git'", () => {
    const found = names(filterApps(realApps, { ...ALL, search: "git" }));
    expect(found.slice(0, 2)).toEqual(["GitHub", "GitLab"]);
    // Every app named for the term comes before one that only mentions it.
    const lastNamed = Math.max(
      ...["GitBook", "GitGuardian"].map((n) => found.indexOf(n)),
    );
    expect(lastNamed).toBeGreaterThan(-1);
    expect(found.indexOf("Bitbucket")).toBeGreaterThan(lastNamed);
    expect(found).not.toContain("DigitalOcean");
    expect(found).not.toContain("Fullstory");
  });

  it("puts Google Calendar first for 'calendar', and Outlook before a description match", () => {
    const found = names(filterApps(realApps, { ...ALL, search: "calendar" }));
    expect(found[0]).toBe("Google Calendar");
    expect(found.indexOf("Microsoft Outlook")).toBeLessThan(
      found.indexOf("Recall.ai"),
    );
  });

  it("is not changed by letter case or spaces around the term", () => {
    expect(
      names(filterApps(realApps, { ...ALL, search: "  GIT " })).slice(0, 2),
    ).toEqual(["GitHub", "GitLab"]);
  });

  it("says why a row with no match in its name is listed", () => {
    expect(searchMatch(byName("Bitbucket"), "git").reason).toBe(
      "Matches tag: git",
    );
    expect(searchMatch(byName("Microsoft Outlook"), "calendar").reason).toBe(
      "Matches tag: calendar",
    );
    // A mid-word-only match no longer produces a row or an explanation.
    expect(searchMatch(byName("Fullstory"), "git")).toBeNull();
    // A match in the name is visible already: no reason.
    expect(searchMatch(byName("GitHub"), "git").reason).toBeNull();
    expect(searchMatch(byName("DigitalOcean"), "git")).toBeNull();
  });
});

describe("search ranking", () => {
  const app = (fields) => ({
    tags: [],
    vendor: {},
    description: "",
    ...fields,
  });

  it("ranks exact name, name start, a word's start, a whole tag, then description and drops mid-word names", () => {
    const apps = [
      app({ id: "d", name: "Alpha", description: "Works with notes." }),
      app({ id: "t", name: "Beta", tags: ["notes"] }),
      app({ id: "p", name: "Keynotes" }),
      app({ id: "w", name: "Team Notes" }),
      app({ id: "s", name: "Notes Pro" }),
      app({ id: "e", name: "Notes" }),
    ];
    expect(rankBySearch(apps, "notes").map((a) => a.id)).toEqual([
      "e",
      "s",
      "w",
      "t",
      "d",
    ]);
  });

  it("names the vendor or id a match came from", () => {
    expect(
      searchMatch(
        app({ id: "x", name: "Docs", vendor: { name: "Acme" } }),
        "acme",
      ).reason,
    ).toBe("Matches vendor: Acme");
    expect(
      searchMatch(app({ id: "acme-x", name: "Docs" }), "acme").reason,
    ).toBe("Matches id: acme-x");
  });

  it("keeps the catalogue order with no search", () => {
    const apps = noneAdded.results;
    expect(filterApps(apps, ALL).map((a) => a.id)).toEqual(
      apps.map((a) => a.id),
    );
    expect(searchMatch(apps[0], "  ")).toBeNull();
  });
});

it("ranks the confirmed slice without using relevance as connection evidence", () => {
  const exact = {
    name: "Notes",
    servers: [{ catalog_ref: "notes/oauth@1", connected: true }],
  };
  const partial = { name: "Team Notes" };
  const confirmed = (app) => app === partial;
  expect(
    filterApps(
      [partial, exact],
      { ...ALL, view: "all", search: "notes" },
      { confirmed },
    ),
  ).toEqual([exact, partial]);
  expect(
    filterApps(
      [partial, exact],
      { ...ALL, view: "connected", search: "notes" },
      { confirmed },
    ),
  ).toEqual([partial]);
});

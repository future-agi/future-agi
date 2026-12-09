import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import process from "node:process";
import { describe, expect, it } from "vitest";

import { filterApps, rankBySearch, searchMatch } from "../catalog-model";

const { apps } = JSON.parse(
  readFileSync(
    resolve(
      process.cwd(),
      "../futureagi/agentcc/connector_catalog/catalog.json",
    ),
    "utf8",
  ),
);
const catalog = apps.map((app) => ({ ...app, ee_category: app.eeCategory }));
const app = (name) => catalog.find((record) => record.name === name);
const namesFor = (query) =>
  rankBySearch(catalog, query).map(({ name }) => name);

describe("catalog search word boundaries", () => {
  it("finds Git apps and Bitbucket without matching digital", () => {
    const names = namesFor("git");
    expect(names.slice(0, 4)).toEqual([
      "GitHub",
      "GitLab",
      "GitBook",
      "GitGuardian",
    ]);
    expect(names).toContain("Bitbucket");
    for (const name of ["DigitalOcean", "Gumroad", "Fullstory"]) {
      expect(names).not.toContain(name);
    }
  });

  it("finds the scheduling alternatives after direct calendar matches", () => {
    const names = namesFor("calendar");
    const expected = [
      "Google Calendar",
      "Microsoft Outlook",
      "Recall.ai",
      "Cal.com",
      "Calendly",
    ];
    expect(names[0]).toBe("Google Calendar");
    expect(names.filter((name) => expected.includes(name))).toEqual(expected);
    expect(searchMatch(app("Cal.com"), "calendar")?.reason).toBe(
      "Matches category: Scheduling",
    );
    expect(namesFor("calendly")).not.toContain("Google Calendar");
  });

  it("ranks mail name prefixes before Gmail and explains the Gmail match", () => {
    const names = namesFor("mail");
    const gmailIndex = names.indexOf("Gmail");
    expect(gmailIndex).toBeGreaterThan(0);
    for (const prefixApp of ["Mailchimp", "MailerLite"]) {
      expect(names.indexOf(prefixApp)).toBeGreaterThanOrEqual(0);
      expect(names.indexOf(prefixApp)).toBeLessThan(gmailIndex);
    }
    expect(
      names
        .slice(0, gmailIndex)
        .every((name) => name.toLowerCase().startsWith("mail")),
    ).toBe(true);
    expect(searchMatch(app("Gmail"), "mail")?.reason).toBe("Matches tag: mail");
    expect(names).toContain("AgentMail");
  });

  it("puts exact names first and keeps later word prefixes after name prefixes", () => {
    expect(namesFor("  PLANE  ").slice(0, 2)).toEqual(["Plane", "PlanetScale"]);
    expect(namesFor("cal.com")[0]).toBe("Cal.com");
    const names = namesFor("cal");
    expect(names.slice(0, 2)).toEqual(["Cal.com", "Calendly"]);
    expect(names.indexOf("Google Calendar")).toBeGreaterThanOrEqual(2);
    expect(searchMatch(app("Google Calendar"), "cal")?.reason).toBeNull();
  });

  it("uses whole category values and describes a whole-word match in the blurb", () => {
    expect(searchMatch(app("Calendly"), "scheduling")?.reason).toBe(
      "Matches category: Scheduling",
    );
    expect(searchMatch(app("Recall.ai"), "calendar")?.reason).toBe(
      "Matches: calendar",
    );
    expect(searchMatch(app("Recall.ai"), "cal")).toBeNull();
  });

  it("explains the matching word even when an earlier substring is not a match", () => {
    const described = {
      ...app("Fullstory"),
      description: "Digital experience reports for Git repositories.",
    };
    expect(searchMatch(described, "git")?.reason).toBe("Matches: Git");
  });
});

it("keeps word-boundary matching independent of a confirmed slice", () => {
  const bitbucket = app("Bitbucket");
  const unrelated = app("DigitalOcean");
  expect(
    filterApps(
      [unrelated, bitbucket],
      { view: "connected", search: "git" },
      { confirmed: () => true },
    ),
  ).toEqual([bitbucket]);
  expect(searchMatch(bitbucket, "git").reason).toBe("Matches tag: git");
});

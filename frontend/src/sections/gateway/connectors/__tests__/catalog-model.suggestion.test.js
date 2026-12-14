import { describe, expect, it } from "vitest";

import { suggestAppName } from "../catalog-model";

const apps = [
  {
    id: "google-calendar",
    name: "Google Calendar",
    ee_category: "productivity",
  },
  { id: "google-drive", name: "Google Drive", ee_category: "productivity" },
  { id: "github", name: "GitHub", ee_category: "developer" },
];

const suggest = (search, options = {}, catalog = apps) =>
  suggestAppName(catalog, { view: "all", search, ...options });

describe("catalog spelling suggestions", () => {
  it("finds one plausible full name with a typo in each word", () => {
    expect(suggest("  GOGLE calender ")).toBe("Google Calendar");
    expect(suggest("githbu")).toBe("GitHub");
  });

  it("leaves existing name or tag results alone", () => {
    expect(suggest("Google Cal")).toBeNull();
    expect(
      suggest("githbu", {}, [...apps, { name: "Notes", tags: ["githbu"] }]),
    ).toBeNull();
  });

  it("skips distant, too-short, and equally likely matches", () => {
    expect(suggest("zzqxnotanapp")).toBeNull();
    expect(suggest("pla", {}, [{ name: "Plan" }])).toBeNull();
    expect(
      suggest("plar", {}, [{ name: "Plan" }, { name: "Play" }]),
    ).toBeNull();
  });

  it("does not suggest apps outside the current filters", () => {
    expect(suggest("gogle calender", { category: "developer" })).toBeNull();
    expect(suggest("gogle calender", { view: "connected" })).toBeNull();
    expect(suggest("gogle calender", { auth: "api_key" })).toBeNull();
    expect(suggest("gogle calender", { category: "productivity" })).toBe(
      "Google Calendar",
    );
  });
});

it("does not suggest an OAuth app on the strength of its old connected flag", () => {
  const app = {
    ...apps[0],
    servers: [{ catalog_ref: "calendar/oauth@1", connected: true }],
  };
  const filters = { view: "connected", search: "gogle calender" };
  expect(suggestAppName([app], filters, { confirmed: () => false })).toBeNull();
  expect(
    suggestAppName(
      [app],
      { ...filters, view: "all" },
      { confirmed: () => false },
    ),
  ).toBe("Google Calendar");
});

import { describe, expect, it } from "vitest";

import {
  AGENT_INFRASTRUCTURE_SUBHEADER,
  agentInfrastructureOffPath,
  withAgentInfrastructure,
} from "../agent-infrastructure-nav";

const HOST_SECTIONS = [
  { items: [{ title: "Falcon AI", path: "/dashboard/falcon-ai" }] },
  { subheader: "BUILD", items: [{ title: "Dataset", path: "/x" }] },
  { subheader: "OBSERVE", items: [{ title: "Tracing", path: "/y" }] },
];

describe("withAgentInfrastructure", () => {
  it("leaves the host sidebar untouched when the flag is off", () => {
    expect(withAgentInfrastructure(HOST_SECTIONS, false)).toBe(HOST_SECTIONS);
  });

  it("adds Studio, Deployments, Sandboxes and Hub right after BUILD", () => {
    const sections = withAgentInfrastructure(HOST_SECTIONS, true);
    expect(sections.map((s) => s.subheader)).toEqual([
      undefined,
      "BUILD",
      AGENT_INFRASTRUCTURE_SUBHEADER,
      "OBSERVE",
    ]);
    expect(sections[2].items.map((i) => [i.title, i.path])).toEqual([
      ["Studio", "/dashboard/studio"],
      ["Deployments", "/dashboard/deployments"],
      ["Sandboxes", "/dashboard/sandboxes"],
      ["Hub", "/dashboard/hub"],
    ]);
    // The input list is not mutated.
    expect(HOST_SECTIONS).toHaveLength(3);
  });

  it("appends the group when there is no BUILD group", () => {
    const sections = withAgentInfrastructure([{ items: [] }], true);
    expect(sections.at(-1).subheader).toBe(AGENT_INFRASTRUCTURE_SUBHEADER);
  });

  it("attaches the Set up badge only to listed items where needsSetup is true", () => {
    const sections = withAgentInfrastructure(HOST_SECTIONS, true, () => true, {
      needsSetup: (product) =>
        product === "sandboxes" || product === "deployments",
    });
    const group = sections.find(
      (s) => s.subheader === AGENT_INFRASTRUCTURE_SUBHEADER,
    );
    const byTitle = Object.fromEntries(
      group.items.map((item) => [item.title, item]),
    );
    expect(byTitle.Sandboxes.path).toBe("/dashboard/sandboxes");
    expect(byTitle.Sandboxes.info?.props?.["data-testid"]).toBe(
      "nav-setup-badge",
    );
    expect(byTitle.Sandboxes.info?.props?.children).toBe("Set up");
    expect(byTitle.Deployments.info?.props?.children).toBe("Set up");
    expect(byTitle.Studio.info).toBeUndefined();
    expect(byTitle.Hub.info?.props?.["data-testid"]).toBe("nav-product-badge");
  });

  it("labels the Hub's row Preview, and no other", () => {
    const group = withAgentInfrastructure(HOST_SECTIONS, true)[2];
    for (const { title, info, infoDescription } of group.items) {
      expect([title, info?.props?.children, infoDescription]).toEqual(
        title === "Hub"
          ? ["Hub", "Preview", "Preview"]
          : [title, undefined, undefined],
      );
    }
  });

  it("shows neither the Hub's row nor its label where the Hub is not admitted", () => {
    const group = withAgentInfrastructure(
      HOST_SECTIONS,
      true,
      (product) => product !== "hub",
    )[2];
    expect(group.items.map((item) => item.title)).not.toContain("Hub");
    expect(group.items.some((item) => item.info)).toBe(false);
    // With the switch off, the row of the open page carries no label either.
    const off = withAgentInfrastructure(HOST_SECTIONS, false, undefined, {
      offPath: "/dashboard/hub",
    })[2];
    expect(off.items).toHaveLength(1);
    expect(off.items[0].info).toBeUndefined();
  });
});

// With the switch off each of these paths shows the not-enabled page in the
// app shell. The sidebar keeps that page's own row, so it still marks where
// the user is, and lists none of the other products.
describe("withAgentInfrastructure with the switch off", () => {
  it.each([
    ["/dashboard/sandboxes", "Sandboxes", "/dashboard/sandboxes"],
    ["/dashboard/sandboxes/sbx_1/files", "Sandboxes", "/dashboard/sandboxes"],
    ["/dashboard/deployments/new", "Deployments", "/dashboard/deployments"],
    ["/dashboard/studio", "Studio", "/dashboard/studio"],
    ["/dashboard/hub/entries", "Hub", "/dashboard/hub"],
  ])(
    "keeps one row for the page at %s, after BUILD",
    (pathname, title, path) => {
      const offPath = agentInfrastructureOffPath(pathname);
      expect(offPath).toBe(path);
      const sections = withAgentInfrastructure(
        HOST_SECTIONS,
        false,
        undefined,
        {
          offPath,
        },
      );
      expect(sections.map((s) => s.subheader)).toEqual([
        undefined,
        "BUILD",
        AGENT_INFRASTRUCTURE_SUBHEADER,
        "OBSERVE",
      ]);
      expect(sections[2].items.map((i) => [i.title, i.path])).toEqual([
        [title, path],
      ]);
      expect(HOST_SECTIONS).toHaveLength(3);
    },
  );

  it("adds nothing on any other page", () => {
    expect(agentInfrastructureOffPath("/dashboard/develop")).toBeNull();
    expect(
      agentInfrastructureOffPath("/dashboard/sandboxes-archive"),
    ).toBeNull();
    expect(
      agentInfrastructureOffPath("/dashboard/settings/sandboxes"),
    ).toBeNull();
    expect(
      withAgentInfrastructure(HOST_SECTIONS, false, undefined, {
        offPath: null,
      }),
    ).toBe(HOST_SECTIONS);
  });
});

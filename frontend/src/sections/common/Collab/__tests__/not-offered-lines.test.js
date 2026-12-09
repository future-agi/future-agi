// Five parts the launch registry lists are not offered by a deployment yet.
// Where the registry does not offer one, it says the shared line every
// turned-off part says (NOT_IN_RELEASE), whatever the show-unreleased switch
// shows; prototype builds and the unit-test profile offer every part.
import { afterEach, describe, expect, it, vi } from "vitest";
import { NOT_IN_RELEASE } from "src/components/NotInRelease/notInRelease";
import { setCollabOfferForTest } from "../collabOffer";
import * as notOffered from "../notOffered";

const { notOfferedLine } = notOffered;

// Every one of these parts ships "shown" in the registry. A deployment that
// holds them back lists them as hidden until a group makes them real; the
// registry stands in as that deployment where a case needs it.
const registry = vi.hoisted(() => ({ held: false, ids: [] }));
vi.mock("src/launch/launchSurfaces", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    SURFACE_BY_ID: new Proxy(
      {},
      {
        get: (_t, id) =>
          registry.held && registry.ids.includes(id)
            ? { ...actual.SURFACE_BY_ID[id], ships: "hidden" }
            : actual.SURFACE_BY_ID[id],
      },
    ),
  };
});

const PARTS = [
  "list.organize.metadata",
  "list.organize.agents",
  "dataset.collab.translate",
  "dataset.rowExtras.runs",
  "evals.remote",
];

const holdBack = () => {
  registry.held = true;
  registry.ids = PARTS;
};

afterEach(() => {
  setCollabOfferForTest(null);
  registry.held = false;
  registry.ids = [];
});

describe("the five parts' words", () => {
  it("the module spells no sentence of its own", () => {
    const spelled = Object.entries(notOffered).filter(
      ([, value]) => typeof value === "string",
    );
    expect(spelled).toEqual([]);
  });
});

describe("which part says the line", () => {
  it("each part a deployment does not offer says the shared line", () => {
    holdBack();
    setCollabOfferForTest({ all: false, madeReal: [] });
    PARTS.forEach((surface) =>
      expect([surface, notOfferedLine(surface)]).toEqual([
        surface,
        NOT_IN_RELEASE,
      ]),
    );
  });

  it("a part the registry makes real says nothing; the others still say the shared line", () => {
    holdBack();
    setCollabOfferForTest({ all: false, madeReal: ["dataset.rowExtras.runs"] });
    expect(notOfferedLine("dataset.rowExtras.runs")).toBeNull();
    expect(notOfferedLine("dataset.collab.translate")).toBe(NOT_IN_RELEASE);
  });

  it("a build offering only runs across experiments keeps the other four unavailable", () => {
    holdBack();
    setCollabOfferForTest({ all: false, madeReal: ["dataset.rowExtras.runs"] });
    expect(notOfferedLine("dataset.rowExtras.runs")).toBeNull();
    const others = PARTS.filter((s) => s !== "dataset.rowExtras.runs");
    others.forEach((surface) =>
      expect([surface, notOfferedLine(surface)]).toEqual([
        surface,
        NOT_IN_RELEASE,
      ]),
    );
  });

  it("a part the registry ships shown says nothing, while hidden evals.remote says the shared line", () => {
    setCollabOfferForTest({ all: false, madeReal: [] });
    PARTS.filter((s) => s !== "evals.remote").forEach((surface) =>
      expect([surface, notOfferedLine(surface)]).toEqual([surface, null]),
    );
    expect(notOfferedLine("evals.remote")).toBe(NOT_IN_RELEASE);
  });

  it("prototype builds and the unit-test profile offer every part", () => {
    PARTS.forEach((surface) =>
      expect([surface, notOfferedLine(surface)]).toEqual([surface, null]),
    );
  });

  it("a part outside the five says nothing", () => {
    setCollabOfferForTest({ all: false });
    expect(notOfferedLine("list.organize.folders")).toBeNull();
  });
});

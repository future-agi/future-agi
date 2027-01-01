import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import process from "node:process";
import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: () => null,
}));
vi.mock("src/sections/gateway/connectors/tool-router-client", () => ({
  registerCatalogHostSelectors: () => {},
}));

import {
  clearTwoFactorChallenge,
  isValidChallengeToken,
  readTwoFactorChallenge,
  storeTwoFactorChallenge,
} from "src/utils/twoFactorChallenge";
import { CATALOG_QUERY_KEY } from "src/sections/gateway/connectors/hooks/connectorCatalogQueryKey";
import { CATALOG_QUERY_KEY as REEXPORTED_CATALOG_QUERY_KEY } from "src/sections/gateway/connectors/hooks/useConnectorCatalog";
import { connectorAppCommandsOf } from "src/sections/gateway/connectors/connector-app-commands";
import { SimulatedTag } from "src/sections/common/RunSources/SimulatedTag";
import { SimulatedTag as ReexportedSimulatedTag } from "src/sections/common/RunSources/TodayStatus";
import { STAND_IN_EVENTS } from "src/sections/common/Connect/connectCopy";
import { VOCAB } from "src/sections/common/vocab";

const readSrc = (relPath) =>
  readFileSync(resolve(process.cwd(), relPath), "utf8");

afterEach(() => {
  cleanup();
  sessionStorage.clear();
});

describe("dev shell bundle import hygiene", () => {
  it("validates GUID challenge tokens via zod without importing api.zod", () => {
    const valid = "123e4567-e89b-42d3-a456-426614174000";
    expect(isValidChallengeToken(valid)).toBe(true);
    expect(isValidChallengeToken(valid.toUpperCase())).toBe(true);
    expect(isValidChallengeToken("00000000-0000-0000-0000-000000000000")).toBe(
      true,
    );
    expect(isValidChallengeToken("not-a-guid")).toBe(false);
    expect(isValidChallengeToken("")).toBe(false);
    expect(isValidChallengeToken(12345)).toBe(false);
    expect(isValidChallengeToken(null)).toBe(false);

    storeTwoFactorChallenge({ challengeToken: valid, methods: ["totp"] });
    expect(readTwoFactorChallenge()).toEqual({
      challengeToken: valid,
      methods: ["totp"],
    });
    clearTwoFactorChallenge();
    expect(readTwoFactorChallenge()).toEqual({});

    const source = readSrc("src/utils/twoFactorChallenge.js");
    expect(source).toContain('from "zod"');
    expect(source).not.toContain("api.zod");
    expect(source).not.toContain("generated/api-contracts");
  });

  it("shares CATALOG_QUERY_KEY from a leaf module without pulling useConnectorCatalog", () => {
    expect(CATALOG_QUERY_KEY).toEqual(["gateway-connector-catalog"]);
    expect(REEXPORTED_CATALOG_QUERY_KEY).toBe(CATALOG_QUERY_KEY);
    expect(
      connectorAppCommandsOf([{ id: "slack", name: "Slack" }])[0],
    ).toMatchObject({
      id: "gateway.connector-app:slack",
      label: "Slack in Connectors",
    });

    const leafSrc = readSrc(
      "src/sections/gateway/connectors/hooks/connectorCatalogQueryKey.js",
    );
    expect(leafSrc).not.toMatch(/^\s*import\s+/m);

    const commandsSrc = readSrc(
      "src/sections/gateway/connectors/connector-app-commands.js",
    );
    expect(commandsSrc).toContain("./hooks/connectorCatalogQueryKey");
    expect(commandsSrc).not.toContain("useConnectorCatalog");
    expect(commandsSrc).not.toContain("tool-router-client");
    expect(commandsSrc).not.toContain("parity-tools-catalog.generated");
    expect(commandsSrc).not.toContain("app-tools.generated");
  });

  it("exports SimulatedTag from a leaf module without pulling TodayStatus into RunChip", () => {
    expect(ReexportedSimulatedTag).toBe(SimulatedTag);

    render(<SimulatedTag event={STAND_IN_EVENTS.terminal} />);
    expect(screen.getByTestId("simulated-tag").textContent).toBe(
      VOCAB.SIMULATED,
    );

    const runChipSrc = readSrc("src/sections/common/Runs/RunChip.jsx");
    expect(runChipSrc).toContain("src/sections/common/RunSources/SimulatedTag");
    expect(runChipSrc).not.toContain("TodayStatus");
    expect(runChipSrc).not.toContain("TraceDetailDrawerV2");

    const simTagSrc = readSrc(
      "src/sections/common/RunSources/SimulatedTag.jsx",
    );
    expect(simTagSrc).not.toContain("TodayStatus");
    expect(simTagSrc).not.toContain("TraceDetailDrawerV2");
    expect(simTagSrc).not.toContain("ag-grid");
    expect(simTagSrc).not.toContain("apexcharts");
  });
});

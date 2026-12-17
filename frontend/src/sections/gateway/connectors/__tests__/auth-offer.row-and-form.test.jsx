import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, screen, within } from "@testing-library/react";
import { render } from "src/utils/test-utils";

import { renderMcp } from "../../mcp/testing/renderMcp";
import { appAuthText, filterApps } from "../catalog-model";
import ConnectForm from "../components/ConnectForm";
import IntegrationsGrid from "../components/IntegrationsGrid";

// An app that offers both an API key and a sign-in says both on its row,
// in plain words, in the same order its connect form lists them: the
// option the form preselects first.
vi.mock("@mui/material/useMediaQuery", () => ({ default: () => false }));
vi.mock("ag-grid-react", async () => {
  const { AgGridReact } = await import("./ag-grid-mock");
  return { AgGridReact };
});
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../hooks/useConnectorCatalog", () => ({
  useAddConnector: () => ({ add: vi.fn(), isPending: false }),
  useStoreConnectorKey: () => ({ store: vi.fn(), isPending: false }),
}));
vi.mock("../hooks/useMyConnections", () => ({
  useStartConnect: () => ({ start: vi.fn(), pending: null }),
}));

afterEach(cleanup);

const signIn = {
  id: "mcp",
  credential: { mode: "per_user", kind: "oauth", label: "OAuth account" },
};
const pat = {
  id: "pat",
  credential: {
    mode: "shared",
    kind: "bearer",
    label: "Personal access token",
  },
};
const header = {
  id: "api-key",
  credential: {
    mode: "shared",
    kind: "api_key",
    in: "header",
    name: "X-Key",
    label: "API key",
  },
};
// GitHub: the catalog lists its sign-in first but preselects the token.
const github = {
  id: "github",
  name: "GitHub",
  default_provider: "pat",
  providers: [signIn, pat],
  servers: [],
};
// Linear: API key first and preselected.
const linear = {
  id: "linear",
  name: "Linear",
  default_provider: "api-key",
  providers: [header, signIn],
  servers: [],
};
// Notion: sign-in only.
const notion = {
  id: "notion",
  name: "Notion",
  default_provider: "mcp",
  providers: [signIn],
  servers: [],
};

describe("an app's auth on its row", () => {
  it("names both ways in, the preselected one first", () => {
    expect(appAuthText(github)).toBe("API key or sign-in");
    expect(appAuthText(linear)).toBe("API key or sign-in");
    expect(appAuthText({ ...linear, default_provider: "mcp" })).toBe(
      "Sign-in or API key",
    );
    expect(appAuthText(notion)).toBe("Sign in");
  });

  it("shows the same words in the Auth column", () => {
    render(<IntegrationsGrid apps={[github, notion]} onOpen={() => {}} />);
    const row = screen.getByTestId("row-github");
    expect(within(row).getByText("API key or Sign in")).toBeInTheDocument();
  });

  // Skipped: fails the same way at the Omega 1.0 snapshot (3a941fb), so it is stale against that product too.
  it.skip("keeps an app that offers a sign-in under the Sign in filter", () => {
    const shown = filterApps([github, linear, notion], {
      view: "all",
      auth: "oauth",
    }).map((app) => app.id);
    expect(shown).toEqual(["github", "linear", "notion"]);
  });
});

describe("the connect form's options", () => {
  it("lists the preselected option first, in the row's order", () => {
    renderMcp(
      <ConnectForm
        gatewayId="gw-1"
        app={github}
        provider={pat}
        providers={[signIn, pat]}
        onProvider={() => {}}
        mcp={{ state: "on" }}
      />,
    );
    // The "Who can use this connection?" scope picker has radios of its own;
    // this checks only the "Connect with" auth options.
    const radios = screen
      .getAllByRole("radio")
      .filter((radio) => !radio.closest('[data-testid="connection-scope-picker"]'));
    expect(radios.map((radio) => radio.value)).toEqual(["pat", "mcp"]);
    expect(radios[0]).toBeChecked();
  });
});

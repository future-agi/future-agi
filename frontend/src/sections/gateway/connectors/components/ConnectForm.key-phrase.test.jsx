import React from "react";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import process from "node:process";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, screen } from "@testing-library/react";

import userEvent from "@testing-library/user-event";

import { renderMcp } from "../../mcp/testing/renderMcp";
import ConnectForm from "./ConnectForm";

const { add } = vi.hoisted(() => ({ add: vi.fn() }));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../hooks/useConnectorCatalog", () => ({
  useRefreshConnectorState: () => vi.fn(),
  useAddConnector: () => ({ add, isPending: false }),
  useStoreConnectorKey: () => ({ store: vi.fn(), isPending: false }),
}));
vi.mock("../hooks/useMyConnections", () => ({
  useStartConnect: () => ({ start: vi.fn(), pending: null }),
}));

afterEach(cleanup);

// The catalogue bundled with the backend. Tests run from frontend/, beside
// the backend's tree.
const bundle = JSON.parse(
  readFileSync(
    resolve(
      process.cwd(),
      "../futureagi/agentcc/connector_catalog/catalog.json",
    ),
    "utf8",
  ),
);
const catalogApps = new Map(bundle.apps.map((app) => [app.id, app]));

// Every provider that asks for one shared secret, with its key field as the
// API's provider card gives it.
const keyed = bundle.providers.flatMap((provider) => {
  const parts = provider.auth?.credentialParts || [];
  const secrets = parts.filter((part) => part.secret === true);
  if (provider.auth?.kind !== "api_key" || secrets.length !== 1) return [];
  const part = secrets[0];
  const app = catalogApps.get(provider.app);
  return [
    {
      app: { id: app.id, name: app.name, docs_url: app.docsUrl },
      provider: {
        id: provider.id,
        credential: {
          mode: "shared",
          kind: part.prefix ? "bearer" : "header",
          in: part.in,
          name: part.name,
          label: part.label || "",
          help: part.help || "",
          help_url: part.helpUrl || "",
        },
      },
    },
  ];
});

function show({ app, provider }) {
  add.mockReset();
  return renderMcp(
    <ConnectForm
      gatewayId="gw-1"
      app={app}
      provider={provider}
      providers={[provider]}
      onProvider={() => {}}
      mcp={{ state: "on" }}
    />,
  );
}

// The app's name, counted as a whole word, case-insensitive.
function timesNamed(text, name) {
  const escaped = name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  return (text.match(new RegExp(`(^|\\W)${escaped}(?=\\W|$)`, "gi")) || [])
    .length;
}

describe("the key field names the app once", () => {
  it("covers the catalogue's keys that already name their app", () => {
    const named = keyed.filter(({ app, provider }) =>
      provider.credential.label
        .toLowerCase()
        .startsWith(app.name.split(" ")[0].toLowerCase()),
    );
    expect(named.length).toBeGreaterThan(40);
  });

  it("never repeats the app name in the placeholder or the help link", () => {
    const repeated = [];
    for (const entry of keyed) {
      const { app } = entry;
      show(entry);
      const field = document.querySelector('input[type="password"]');
      const placeholder = field.getAttribute("placeholder");
      const link = screen.queryByRole("link");
      for (const text of [placeholder, link?.textContent || ""]) {
        if (timesNamed(text, app.name) > 1) repeated.push(text);
        // No label that names the app is lowercased ("pinecone API key").
        const first = app.name.split(" ")[0];
        if (
          text.includes(` ${first.toLowerCase()} `) &&
          first !== first.toLowerCase()
        )
          repeated.push(text);
      }
      cleanup();
    }
    expect(repeated).toEqual([]);
  });

  it.each([
    ["pinecone", "Pinecone API key"],
    ["mistral-ai", "Mistral API key"],
    ["ipinfo", "IPinfo access token"],
    ["cloudinary", "Cloudinary URL"],
  ])("keeps %s's label as written", (appId, phrase) => {
    const entry = keyed.find(
      ({ app, provider }) =>
        app.id === appId && provider.credential.label === phrase,
    );
    expect(entry).toBeDefined();
    show(entry);
    expect(
      document
        .querySelector('input[type="password"]')
        .getAttribute("placeholder"),
    ).toBe(`Paste your ${phrase}`);
    expect(
      screen.getByRole("link", {
        name: `Read ${entry.app.name}'s MCP docs (opens in a new tab)`,
      }),
    ).toBeInTheDocument();
  });

  it("puts the app before a bare key name and reads it mid-sentence", () => {
    const entry = keyed.find(
      ({ provider }) => provider.credential.label === "Personal access token",
    );
    show(entry);
    expect(
      document
        .querySelector('input[type="password"]')
        .getAttribute("placeholder"),
    ).toBe(`Paste your ${entry.app.name} personal access token`);
  });
});

const MOCK_HELP = "https://mcp.e2e-public.test:8443/help/api-key";
const ECHO_INSTRUCTIONS =
  "Use the test key supplied for this E2E Echo fixture. If it was refused, ask whoever runs the fixture for the current test key.";

it.each([true, false])(
  "keeps the adjacent Echo help before and after refusal when a mock route is %s",
  async (hasRoute) => {
    show({
      app: { id: "e2e-echo", name: "E2E Echo" },
      provider: {
        id: "key",
        credential: {
          kind: "bearer",
          mode: "shared",
          label: "API key",
          help_url: hasRoute
            ? MOCK_HELP
            : "https://mcp.e2e-public.test:8443/mcp",
        },
      },
    });
    add.mockRejectedValue({ code: "connector_credential_rejected" });
    const field = screen.getByLabelText("API key");
    const user = userEvent.setup();
    expect(field).toHaveAttribute("placeholder", "Paste your E2E Echo API key");
    expect(
      screen.getByText(
        "We store the key in the vault and never show it again after it is saved.",
      ),
    ).toBeVisible();
    async function checkHelp() {
      field.focus();
      await user.tab();
      if (hasRoute) {
        const link = screen.getByRole("link", {
          name: "Get or replace your E2E Echo API key (opens in a new tab)",
        });
        expect(link).toHaveFocus();
        expect(link).toHaveAttribute("href", MOCK_HELP);
      } else {
        const disclosure = screen.getByRole("button", {
          name: "Show E2E Echo API-key instructions",
        });
        expect(disclosure).toHaveFocus();
        if (disclosure.getAttribute("aria-expanded") === "false")
          await user.keyboard("{Enter}");
        expect(screen.getByText(ECHO_INSTRUCTIONS)).toBeVisible();
        expect(screen.queryByRole("link")).not.toBeInTheDocument();
      }
    }
    await checkHelp();
    fireEvent.change(field, { target: { value: "sk-test-synthetic-0001" } });
    await user.click(screen.getByRole("button", { name: "Connect" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "E2E Echo did not accept this API key. Enter a different key to try again.",
    );
    expect(field).toHaveFocus();
    await checkHelp();
  },
);

it("uses the bundled GitHub PAT instructions rather than the MCP repository", () => {
  const entry = keyed.find(({ app }) => app.id === "github");
  show(entry);
  expect(screen.getByLabelText("API key")).toHaveAttribute(
    "placeholder",
    "Paste your GitHub personal access token",
  );
  expect(
    screen.getByRole("link", {
      name: "Get or replace your GitHub personal access token (opens in a new tab)",
    }),
  ).toHaveAttribute(
    "href",
    "https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens",
  );
});

it.each([
  [
    "resend",
    "Paste your Resend API key",
    "Create a key on Resend's API Keys page. Sending-access keys can send email; full-access keys can manage other resources. Choose only the permissions your agent needs.",
  ],
  [
    "stripe",
    "Paste your Stripe agent API key",
    "Use a Stripe agent API key, not another secret or restricted key.",
  ],
  [
    "linear",
    "Paste your Linear API key",
    "A Linear API key with only the Read permission gives read-only access.",
  ],
  [
    "airtable",
    "Paste your Airtable personal access token",
    "Use an Airtable personal access token. Follow Airtable's scope instructions, or grant fewer scopes for narrower access.",
  ],
])(
  "keeps specific help without promising a credential link for %s's MCP docs",
  (id, placeholder, advice) => {
    show(keyed.find(({ app }) => app.id === id));
    expect(screen.getByLabelText("API key")).toHaveAttribute(
      "placeholder",
      placeholder,
    );
    expect(screen.getByText(advice)).toBeVisible();
    expect(
      screen.queryByRole("link", { name: /^Get or replace/ }),
    ).not.toBeInTheDocument();
  },
);

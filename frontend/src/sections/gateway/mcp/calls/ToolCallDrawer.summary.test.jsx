import React from "react";
import { expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";

import { demoToolCall, renderMcp } from "../testing/renderMcp";
import ToolCallDrawer from "./ToolCallDrawer";

const { stored } = vi.hoisted(() => ({ stored: {} }));
vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({
    data: { enabled: true, features: { tool_call_explorer: true } },
  }),
}));
vi.mock("../hooks/useMCPToolCalls", () => ({ useMCPToolCall: () => stored }));
vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: () => null,
}));

const SEND = "mailgun__send_message";
const BODY = { to: ["ann@example.test"], subject: "Your order update" };
const RESULT = {
  _meta: { "com.futureagi/vendor": { status: 200 } },
  content: [
    {
      text: JSON.stringify({ id: "example-1", message: "Queued. Thank you." }),
    },
  ],
};

function open({
  tool = SEND,
  args = { body: BODY },
  result = RESULT,
  credential = "none",
} = {}) {
  stored.data = { arguments: args, result };
  renderMcp(
    <ToolCallDrawer
      gatewayId="gw-1"
      call={demoToolCall({
        tool,
        upstream_tool: tool.split("__")[1],
        credential_source: credential,
        outcomes: { approval: { status: "approved" } },
      })}
      onClose={() => {}}
    />,
  );
  return within(screen.getByRole("dialog"));
}

it("lets tool call details scroll clear of the assistant", () => {
  open();
  const body = screen.getByRole("dialog").children[1];
  expect(getComputedStyle(body.firstElementChild).paddingBottom).toBe("64px");
});

it("summarizes an approved send with its recipient count, subject and vendor reply", () => {
  const drawer = open();
  for (const value of [
    "1 recipient",
    BODY.subject,
    "200",
    "Queued. Thank you.",
  ]) {
    expect(drawer.getByText(value, { selector: "dd" })).toBeInTheDocument();
  }
});

it("counts mail batch recipients across To, Cc and Bcc and uses the first subject", () => {
  const drawer = open({
    tool: "mailjet__send_email",
    args: {
      body: {
        Messages: [
          {
            To: [{ Email: "ann@example.test" }],
            Cc: [{ Email: "bo@example.test" }],
            Subject: "First update",
          },
          { Bcc: [{ Email: "cy@example.test" }], Subject: "Second update" },
        ],
      },
    },
  });
  expect(drawer.getByText("3 recipients")).toBeInTheDocument();
  expect(
    drawer.getByText("First update", { selector: "dd" }),
  ).toBeInTheDocument();
});

it.each(["none", "", null])(
  "leaves out the empty key source (%s) and keeps the raw reply optional",
  (credential) => {
    const drawer = open({ credential });
    expect(drawer.queryByText("Credential")).toBeNull();
    expect(drawer.queryByLabelText("Result")).toBeNull();
    const toggle = drawer.getByRole("button", { name: "Show raw result" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(toggle);
    expect(drawer.getByLabelText("Result").textContent).toBe(
      JSON.stringify(
        { id: "example-1", message: "Queued. Thank you." },
        null,
        2,
      ),
    );
  },
);

it("shows non-send text JSON as plain pairs without promoting sensitive keys", () => {
  const body = {
    name: "<b>Example domain</b>",
    state: "active",
    authorization: "[redacted]",
  };
  const drawer = open({
    tool: "mailgun__get_domain",
    result: { ...RESULT, content: [{ text: JSON.stringify(body) }] },
  });
  const name = drawer.getByText("Name", { selector: "dt" });
  const state = drawer.getByText("State", { selector: "dt" });
  expect(name.nextElementSibling).toHaveTextContent(body.name);
  expect(name.nextElementSibling.querySelector("b")).toBeNull();
  expect(state.nextElementSibling).toHaveTextContent("active");
  expect(drawer.queryByText(/authorization/i)).toBeNull();
});

it.each([
  ['"bob@x.test" <ann@x.test>', "1 recipient"],
  ["a@x.test, b@x.test", "2 recipients"],
  ['"Ann, \\"A\\"" <ann@x.test>, b@x.test', "2 recipients"],
  [
    [
      "a@x.test, b@x.test",
      { Email: "c@x.test" },
      { email: "d@x.test" },
      { address: "e@x.test" },
    ],
    "4 recipients",
  ],
])(
  "counts recipient entries rather than address-shaped text in %j",
  (to, count) => {
    const drawer = open({ args: { body: { ...BODY, to } } });
    expect(drawer.getByText(count, { selector: "dd" })).toBeInTheDocument();
  },
);

it.each(['"Unclosed name <ann@x.test>', "Ann <ann@x.test"])(
  "omits the recipient count for an unbalanced address list (%s)",
  (to) => {
    const drawer = open({ args: { body: { ...BODY, to, cc: "cc@x.test" } } });
    expect(drawer.queryByText("Recipients", { selector: "dt" })).toBeNull();
    expect(
      drawer.getByText(BODY.subject, { selector: "dd" }),
    ).toBeInTheDocument();
  },
);

it("keeps credential labels and values out of the non-send preview and the raw result", () => {
  const body = {
    name: "Example domain",
    access_key: "not-for-preview-a",
    apiKey: "not-for-preview-b",
    token: "not-for-preview-c",
    password: "not-for-preview-d",
    "account.CliEnt SECRET.status": "not-for-preview-e",
    "profile.signature.text": "not-for-preview-f",
    settings: {
      shop_token: "not-for-preview-g",
      "PRIVATE-KEY": "not-for-preview-h",
      PWD: "not-for-preview-i",
      pin: "not-for-preview-j",
      enabled: true,
    },
  };
  const result = { ...RESULT, content: [{ text: JSON.stringify(body) }] };
  const drawer = open({ tool: "mailgun__get_domain", result });
  expect(
    drawer.getByText("Example domain", { selector: "dd" }),
  ).toBeInTheDocument();
  fireEvent.click(drawer.getByRole("button", { name: "Settings · 1 field" }));
  expect(
    drawer.getByText("Enabled", { selector: "dt" }).nextElementSibling,
  ).toHaveTextContent("true");
  expect(
    drawer.queryByText(
      /access key|api key|token|password|client secret|signature|private key|pwd|pin/i,
      { selector: "dt" },
    ),
  ).toBeNull();
  expect(drawer.queryByText(/not-for-preview/, { selector: "dd" })).toBeNull();

  const toggle = drawer.getByRole("button", { name: "Show raw result" });
  const panel = document.getElementById(toggle.getAttribute("aria-controls"));
  expect(panel).toHaveAttribute("hidden");
  expect(panel).toBeEmptyDOMElement();
  fireEvent.click(toggle);
  expect(drawer.getByLabelText("Result").textContent).toBe(
    JSON.stringify({ name: body.name, settings: { enabled: true } }, null, 2),
  );
});

it("has one raw disclosure for the parsed result", () => {
  const body = {
    items: [{ name: "mg.example.test" }, { name: "mx.example.test" }],
  };
  const drawer = open({
    tool: "mailgun__list_domains",
    result: { content: [{ text: JSON.stringify(body) }] },
  });
  expect(
    drawer.getAllByRole("button", { name: /raw result|view json/i }),
  ).toHaveLength(1);
  fireEvent.click(drawer.getByRole("button", { name: "Show raw result" }));
  const raw = drawer.getByLabelText("Result");
  expect(raw.textContent).toBe(JSON.stringify(body, null, 2));
  expect(raw.textContent).not.toContain('\\"');
});

it("expands a counted result list and displays its item fields", () => {
  const body = {
    items: [{ name: "mg.example.test" }, { name: "mx.example.test" }],
  };
  const drawer = open({
    tool: "mailgun__list_domains",
    result: { content: [{ text: JSON.stringify(body) }] },
  });
  const items = drawer.getByRole("button", { name: "Items · 2 items" });
  expect(items).toHaveAttribute("aria-expanded", "false");
  expect(drawer.queryByText("mx.example.test")).toBeNull();
  fireEvent.click(items);
  expect(drawer.getByText("mg.example.test")).toBeVisible();
  expect(drawer.getByText("mx.example.test")).toBeVisible();
});

it("shows field labels without the group prefix and titles them with the raw keys", () => {
  const body = { domain: { created_at: "2026-11-02", cdate: "2026-11-01" } };
  const drawer = open({
    tool: "mailgun__get_domain",
    result: { content: [{ text: JSON.stringify(body) }] },
  });
  fireEvent.click(drawer.getByRole("button", { name: "Domain · 2 fields" }));
  expect(drawer.getByText("Created at", { selector: "dt" })).toHaveAttribute(
    "title",
    "created_at",
  );
  expect(drawer.getByText("Created", { selector: "dt" })).toHaveAttribute(
    "title",
    "cdate",
  );
  expect(drawer.queryByText("Domain.Created at")).toBeNull();
});

it("leaves plural sensitive names out of the expanded result and the raw panel", () => {
  const body = {
    domain: {
      name: "mg.example.test",
      tokens: "mock-hidden-1",
      secrets: "mock-hidden-2",
    },
    credentials: "mock-hidden-3",
    apiKeys: "mock-hidden-4",
    api_keys: "mock-hidden-5",
    headers: { Authorization: "mock-hidden-6" },
  };
  const result = {
    content: [{ text: JSON.stringify(body) }],
    Credential: "mock-hidden-7",
  };
  const drawer = open({ tool: "mailgun__get_domain", result });
  fireEvent.click(drawer.getByRole("button", { name: "Domain · 1 field" }));
  expect(drawer.getByText("mg.example.test")).toBeVisible();
  const hidden =
    /tokens|secrets|credentials?|api.?keys|authorization|mock-hidden/i;
  expect(drawer.queryByText(hidden)).toBeNull();
  fireEvent.click(drawer.getByRole("button", { name: "Show raw result" }));
  expect(drawer.getByLabelText("Result")).toHaveTextContent("mg.example.test");
  expect(drawer.getByLabelText("Result")).not.toHaveTextContent(hidden);
  expect(drawer.queryByText(/mock-hidden/)).toBeNull();
});

it("omits indexed sensitive fields and authentication headers in the drawer", () => {
  const body = {
    name: "mg.example.test",
    "tokens[0]": "mock-hidden-1",
    "Proxy-Authenticate": "mock-hidden-2",
    "WWW-Authenticate": "mock-hidden-3",
  };
  const drawer = open({
    tool: "mailgun__get_domain",
    result: { content: [{ type: "text", text: JSON.stringify(body) }] },
  });
  expect(drawer.getByText("mg.example.test")).toBeVisible();
  expect(drawer.queryByText(/tokens|authenticate|mock-hidden/i)).toBeNull();
  fireEvent.click(drawer.getByRole("button", { name: "Show raw result" }));
  expect(drawer.getByLabelText("Result").textContent).toBe(
    JSON.stringify({ name: "mg.example.test" }, null, 2),
  );
});

it("shows truncation metadata without exposing an incomplete stored prefix", () => {
  const result = JSON.stringify({
    content: [
      {
        type: "text",
        text: JSON.stringify({
          tokens: "mock-hidden-1",
          note: "x".repeat(20_000),
        }),
      },
    ],
  });
  const drawer = open({
    tool: "mailgun__get_domain",
    result: {
      truncated: true,
      original_bytes: result.length,
      prefix: result.slice(0, 1024),
    },
  });
  fireEvent.click(drawer.getByRole("button", { name: "Show raw result" }));
  const raw = drawer.getByLabelText("Result");
  expect(raw).not.toHaveTextContent(/tokens|mock-hidden/i);
  expect(JSON.parse(raw.textContent)).toEqual({
    truncated: true,
    original_bytes: result.length,
  });
});

it("does not parse a stored text part above the size limit", () => {
  const text = JSON.stringify({ note: "x".repeat(70_000) });
  const drawer = open({
    tool: "mailgun__get_domain",
    result: { content: [{ text }] },
  });
  expect(drawer.queryByText("Note", { selector: "dt" })).toBeNull();
  fireEvent.click(drawer.getByRole("button", { name: "Show raw result" }));
  expect(drawer.getByLabelText("Result").textContent).toBe(text);
});

it("keeps plain text literal alongside a separate parsed content item", () => {
  const text = 'First line\n"plain text"';
  const result = {
    content: [
      { type: "text", text },
      { type: "text", text: '{"name":"mg.example.test"}' },
    ],
  };
  const drawer = open({ tool: "mailgun__get_domain", result });
  fireEvent.click(drawer.getByRole("button", { name: "Show raw result" }));
  expect(drawer.getByLabelText("Result").textContent).toBe(
    `${text}\n\n{\n  "name": "mg.example.test"\n}`,
  );
});

it("withholds opaque result text with a sensitive field or header", () => {
  const text = `${JSON.stringify({ note: "x".repeat(70_000), tokens: "mock-hidden-1" })}\nAuthorization: mock-hidden-2`;
  const drawer = open({
    tool: "mailgun__get_domain",
    result: { content: [{ text }] },
  });
  expect(drawer.queryByText(/mock-hidden/)).toBeNull();
  fireEvent.click(drawer.getByRole("button", { name: "Show raw result" }));
  expect(drawer.getByLabelText("Result")).not.toHaveTextContent(/mock-hidden/);
});

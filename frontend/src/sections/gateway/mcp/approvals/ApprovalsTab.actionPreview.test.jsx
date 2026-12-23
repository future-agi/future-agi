import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import { renderMcp as render } from "../testing/renderMcp";
import ApprovalsTab from "./ApprovalsTab";

const state = vi.hoisted(() => ({ rows: [], config: {}, decide: vi.fn() }));
vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({ data: { features: { approvals: true } } }),
}));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({ data: { mcp: state.config } }),
}));
vi.mock("./useApprovals", () => ({
  approvalRoutesReady: () => true,
  useApprovalDecision: () => ({ mutateAsync: state.decide, isPending: false }),
  useApprovals: () => ({ data: state.rows }),
}));

const MAILJET = "mailjet/send_email";
const MAILGUN = "mailgun/send_message";
const SHOPIFY = "shopify/shopify_graphql_mutation";
const CREATE =
  'mutation { productCreate(product: {title: "Walk Mug"}) { product { id } } }';
const field = (name, value) => ({
  name,
  value: JSON.stringify(value),
  type: Array.isArray(value) ? "array" : typeof value,
});
const approval = (tool, fields, id = "test-review") => ({
  approval_id: id,
  tool,
  virtual_server_id: "vs_test_shopify",
  status: "pending",
  requested_at: "2026-01-01T00:00:00Z",
  expires_at: "2099-01-01T00:00:00Z",
  args_hash: "f".repeat(64),
  principal: { kind: "key", key_id: "test-key" },
  call: {
    recorded: true,
    reason: "recorded",
    args_hash: "f".repeat(64),
    approvable: true,
    fields,
  },
});
const mailjetFields = [
  field("body.Messages[0].From.Email", "sender@walk.example.test"),
  field("body.Messages[0].To[0].Email", "ann@walk.example.test"),
  field("body.Messages[0].To[1].Email", "bob@walk.example.test"),
  field("body.Messages[0].Subject", "Walk introduction"),
  field(
    "body.Messages[0].TextPart",
    "First line\nSecond line\nThird line\nFourth line",
  ),
];
const shopifyApproval = (document, ...fields) =>
  approval(SHOPIFY, [field("body.query", document), ...fields]);
const shopifyConfig = (shop) => ({
  virtual_servers: {
    shopify: { id: "vs_test_shopify", members: ["shopify"] },
  },
  servers: {
    shopify: {
      catalog_ref: "shopify/futureagi-rest@1",
      url: "https://connectors.example.test/shopify/mcp",
      part_values: { "X-Shopify-Shop-URL": `https://${shop}` },
    },
  },
});
const page = () => <ApprovalsTab gatewayId="gw" />;
const preview = (scope = screen.getByRole("article")) =>
  within(within(scope).getByRole("region", { name: "Action preview" }));

beforeEach(() => {
  state.rows = [];
  state.config = {};
  state.decide.mockReset();
});

describe("approval action preview", () => {
  it("shows two Mailjet recipients and reveals the original fields in one click", () => {
    state.rows = [approval(MAILJET, mailjetFields)];
    render(page());
    const card = screen.getByRole("article");
    expect(preview().getByText("Send an email to 2 recipients")).toBeVisible();
    expect(preview().getByText("To (2 recipients)")).toBeVisible();
    expect(preview().getByText("ann@walk.example.test")).toBeVisible();
    expect(preview().getByText("bob@walk.example.test")).toBeVisible();
    expect(preview().getByText("Walk introduction")).toBeVisible();
    expect(
      preview().getByText(/First line Second line Third line/),
    ).toBeVisible();
    expect(preview().queryByText(/Fourth line/)).not.toBeInTheDocument();
    const summary = within(card).getByText("Exact arguments", {
      selector: "summary",
    });
    expect(summary.parentElement).not.toHaveAttribute("open");
    fireEvent.click(summary);
    expect(summary.parentElement).toHaveAttribute("open");
    expect(
      within(summary.parentElement)
        .getAllByTestId("approval-argument-name")
        .map((el) => el.textContent),
    ).toEqual(mailjetFields.map(({ name }) => name));
  });

  it("counts Bcc even when it is the only recipient kind", () => {
    state.rows = [
      approval(MAILGUN, [field("body.bcc[0]", "quiet@walk.example.test")]),
    ];
    render(page());
    expect(preview().getByText("Bcc (1 recipient)")).toBeVisible();
    expect(preview().getByText("quiet@walk.example.test")).toBeVisible();
  });

  it("lists all attachment filenames", () => {
    state.rows = [
      approval(MAILJET, [
        ...mailjetFields,
        field("body.Messages[0].Attachments[0].Filename", "details.txt"),
        field("body.Messages[0].Attachments[0].Base64Content", "YQ=="),
        field("body.Messages[0].Attachments[1].Filename", "walk.pdf"),
      ]),
    ];
    render(page());
    expect(preview().getByText("Attachments")).toBeVisible();
    expect(preview().getByText("details.txt")).toBeVisible();
    expect(preview().getByText("walk.pdf")).toBeVisible();
  });

  it("counts attachments when filenames are unavailable", () => {
    state.rows = [
      approval(MAILGUN, [
        field(
          "body.to[0]",
          '"Ann, A." <ann@walk.example.test>, bob@walk.example.test',
        ),
        field("body.attachments[0].content", "synthetic part A"),
        field("body.attachments[1].content", "synthetic part B"),
      ]),
    ];
    render(page());
    expect(preview().getByText("To (2 recipients)")).toBeVisible();
    expect(preview().getByText("2 attachments")).toBeVisible();
  });

  it("keeps distinct attachment paths in the generic preview when their indices overlap", () => {
    const singular = "body.attachment[0].content";
    const plural = "body.attachments[0].content";
    state.rows = [
      approval(MAILGUN, [
        field("body.to[0]", "ann@walk.example.test"),
        field(singular, "synthetic part A"),
        field(plural, "synthetic part B"),
      ]),
    ];
    render(page());
    expect(preview().getByText(singular)).toBeVisible();
    expect(preview().getByText(plural)).toBeVisible();
    expect(preview().queryByText("1 attachment")).not.toBeInTheDocument();
  });

  it("keeps recipient counts and lists every other email field by name", () => {
    state.rows = [
      approval(MAILJET, [
        ...mailjetFields,
        field("body.SandboxMode", true),
        field("body.Messages[0].ReplyTo.Email", "reply@walk.example.test"),
      ]),
    ];
    render(page());
    expect(preview().getByText(/Send an email to 2 recipients/)).toBeVisible();
    expect(preview().getByText("body.SandboxMode")).toBeVisible();
    expect(preview().getByText("true")).toBeVisible();
    expect(preview().getByText("body.Messages[0].ReplyTo.Email")).toBeVisible();
  });

  it("uses the generic preview when a send has multiple messages", () => {
    state.rows = [
      approval(MAILJET, [
        ...mailjetFields,
        field("body.Messages[1].Subject", "Another message"),
      ]),
    ];
    render(page());
    expect(preview().getByText("body.Messages[1].Subject")).toBeVisible();
    expect(preview().queryByText(/Send an email/)).not.toBeInTheDocument();
  });

  it.each([
    [
      "a quoted local part followed by an angle-bracketed address",
      '"user"@other.example.test <ann@walk.example.test>',
    ],
    ["an address with a quoted local part", '"ann, a."@walk.example.test'],
    [
      "a quoted display name containing an address",
      '"user@other.example.test" <ann@walk.example.test>',
    ],
    [
      "multiple angle-bracketed addresses in one recipient",
      "Ann <ann@walk.example.test> <bob@walk.example.test>",
    ],
  ])(
    "falls back to exact raw fields when a recipient uses %s",
    (_label, rawRecipient) => {
      state.rows = [approval(MAILGUN, [field("body.to[0]", rawRecipient)])];
      render(page());
      expect(preview().queryByText(/Send an email/)).not.toBeInTheDocument();
      expect(preview().getByText("body.to[0]")).toBeVisible();
      expect(preview().getByText(JSON.stringify(rawRecipient))).toBeVisible();
    },
  );

  it("does not reduce separate create and delete mutations to one action", () => {
    state.rows = [
      shopifyApproval(
        `${CREATE} mutation Delete { productDelete(input: {id: "test-1"}) { deletedProductId } }`,
      ),
    ];
    render(page());
    expect(preview().getByText("This request has 2 operations")).toBeVisible();
    expect(preview().getByText(/productDelete/)).toHaveTextContent(
      /productCreate/,
    );
    expect(preview().queryByText(/^Create product/)).not.toBeInTheDocument();
  });

  it("counts multiple root selections within one mutation", () => {
    state.rows = [
      shopifyApproval(
        'mutation { productCreate(product: {title: "Walk Mug"}) { product { id } } productDelete(input: {id: "test-1"}) { deletedProductId } }',
      ),
    ];
    render(page());
    expect(preview().getByText("This request has 2 operations")).toBeVisible();
  });

  it.each([
    [
      "unparseable input",
      'mutation { productCreate(product: {title: "Walk Mug"}) {',
    ],
    [
      "an alias",
      'mutation { rename: productUpdate(product: {title: "Walk Mug"}) { product { id } } }',
    ],
    [
      "a named fragment",
      'mutation { productCreate(product: {title: "Walk Mug"}) { product { ...ProductBits } } } fragment ProductBits on Product { id }',
    ],
    [
      "an inline fragment",
      'mutation { ... on Mutation { productCreate(product: {title: "Walk Mug"}) { product { id } } } }',
    ],
    [
      "an unbound variable",
      "mutation Create($title: String!) { productCreate(product: {title: $title}) { product { id } } }",
    ],
  ])("keeps labelled arguments for %s", (_, document) => {
    state.rows = [shopifyApproval(document)];
    render(page());
    expect(preview().getByText(SHOPIFY)).toBeVisible();
    expect(
      preview().getByText(/This request has \d+ operations?/),
    ).toBeVisible();
    expect(preview().queryByText(/^Create product/)).not.toBeInTheDocument();
    expect(preview().getByText(/productCreate|productUpdate/)).toBeVisible();
  });

  it("keeps labelled arguments for an oversize document", () => {
    state.rows = [shopifyApproval(`${CREATE} # ${"é".repeat(4096)}`)];
    render(page());
    expect(preview().getByText(SHOPIFY)).toBeVisible();
    expect(
      preview().getByText("This document is too large to count its operations"),
    ).toBeVisible();
    expect(preview().queryByText(/^Create product/)).not.toBeInTheDocument();
    expect(preview().getByText(/productCreate/)).toBeVisible();
  });

  it("describes a product creation with readable GraphQL and no unbound shop", () => {
    state.rows = [shopifyApproval(CREATE)];
    state.config = shopifyConfig("walk-store.myshopify.com");
    render(page());
    expect(preview().getByText("Create product 'Walk Mug'")).toBeVisible();
    expect(
      preview().queryByText(/walk-store\.myshopify\.com/),
    ).not.toBeInTheDocument();
    expect(preview().getByText(/productCreate/).textContent).toMatch(
      /mutation \{\n\s+productCreate\(product: \{title: "Walk Mug"\}\)/,
    );
    const card = screen.getByRole("article");
    fireEvent.click(
      within(card).getByText("Exact arguments", { selector: "summary" }),
    );
    expect(
      within(card).getByTestId("approval-argument-value").textContent,
    ).toBe(JSON.stringify(CREATE));
    expect(
      within(card).getByTestId("approval-argument-readable").textContent,
    ).toBe(CREATE);
  });

  it.each(["Approve", "Deny"])(
    "keeps the %s confirmation independent of changes to the configured shop",
    (action) => {
      state.rows = [shopifyApproval(CREATE)];
      // Simulate loading config after opening a confirmation on this approval.
      const { rerender } = render(page());
      fireEvent.click(screen.getByRole("button", { name: action }));
      const dialog = screen.getByRole("dialog", {
        name: `${action} tool call?`,
      });
      expect(
        preview(dialog).getByText("Create product 'Walk Mug'"),
      ).toBeVisible();
      for (const shop of [
        "walk-store.myshopify.com",
        "replacement-store.myshopify.com",
      ]) {
        state.config = shopifyConfig(shop);
        rerender(page());
        expect(
          preview(dialog).getByText("Create product 'Walk Mug'"),
        ).toBeVisible();
        expect(
          preview(dialog).queryByText(new RegExp(shop)),
        ).not.toBeInTheDocument();
      }
    },
  );

  it.each([
    ["inline", '"""Walk Mug"""', "Walk Mug"],
    ["indented", '"""\r\n    Walk \\"""Mug\\"""\r\n  """', 'Walk """Mug"""'],
  ])("uses the title from an %s GraphQL block string", (_, literal, title) => {
    state.rows = [shopifyApproval(CREATE.replace('"Walk Mug"', () => literal))];
    render(page());
    expect(preview().getByText(`Create product '${title}'`)).toBeVisible();
  });

  it("reads a bound product title but omits the shop without connection metadata", () => {
    state.rows = [
      shopifyApproval(
        "mutation Edit($input: ProductUpdateInput!) { productUpdate(product: $input) { product { id } } }",
        field("body.variables.input.title", "Walk Mug"),
      ),
    ];
    render(page());
    expect(preview().getByText("Update product 'Walk Mug'")).toBeVisible();
    expect(preview().getByText("body.variables.input.title")).toBeVisible();
  });

  it("shows the selected preview inside the approve confirmation", () => {
    state.rows = [approval(MAILJET, mailjetFields)];
    render(page());
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    const dialog = screen.getByRole("dialog", { name: "Approve tool call?" });
    expect(preview(dialog).getByText("To (2 recipients)")).toBeVisible();
    expect(
      within(dialog).getByText("Exact arguments", { selector: "summary" }),
    ).toBeVisible();
  });

  it("shows the selected preview inside the deny confirmation", () => {
    state.rows = [shopifyApproval(CREATE)];
    render(page());
    fireEvent.click(screen.getByRole("button", { name: "Deny" }));
    const dialog = screen.getByRole("dialog", { name: "Deny tool call?" });
    expect(
      preview(dialog).getByText("Create product 'Walk Mug'"),
    ).toBeVisible();
    expect(
      within(dialog).getByText("Exact arguments", { selector: "summary" }),
    ).toBeVisible();
  });

  it("keeps previews for separate cards independent", () => {
    state.rows = [
      approval(MAILJET, mailjetFields, "test-review-a"),
      approval(
        MAILJET,
        [field("body.Messages[0].Bcc[0].Email", "quiet@walk.example.test")],
        "test-review-b",
      ),
    ];
    render(page());
    const [first, second] = screen.getAllByRole("article");
    expect(preview(first).getByText("To (2 recipients)")).toBeVisible();
    expect(preview(second).getByText("Bcc (1 recipient)")).toBeVisible();
    expect(
      preview(second).queryByText("bob@walk.example.test"),
    ).not.toBeInTheDocument();
  });

  it("updates the preview on a rerender with a new approval id", () => {
    state.rows = [approval(MAILJET, mailjetFields, "test-review-before")];
    const { rerender } = render(page());
    expect(preview().getByText("To (2 recipients)")).toBeVisible();
    state.rows = [
      approval(
        MAILJET,
        [field("body.Messages[0].To[0].Email", "new@walk.example.test")],
        "test-review-new",
      ),
    ];
    rerender(page());
    expect(preview().getByText("To (1 recipient)")).toBeVisible();
    expect(preview().getByText("new@walk.example.test")).toBeVisible();
    expect(
      preview().queryByText("bob@walk.example.test"),
    ).not.toBeInTheDocument();
  });

  it.each([
    "secrets",
    "tokens",
    "credentials",
    "passwords",
    "apiKeys",
    "api_keys",
    "Authorization",
    "X-Auth-Token",
    "X-Authentication",
    "XAuthentication",
    "Proxy-Authenticate",
  ])(
    "never shows an argument named %s or allows unseen arguments to be approved",
    (name) => {
      state.rows = [
        approval(MAILJET, [
          ...mailjetFields,
          field(
            `body.headers[${JSON.stringify(name)}]`,
            "walk-hidden-test-value",
          ),
        ]),
      ];
      render(page());
      const card = screen.getByRole("article");
      expect(card).not.toHaveTextContent("walk-hidden-test-value");
      expect(
        within(card).queryByRole("button", { name: "Approve" }),
      ).not.toBeInTheDocument();
      fireEvent.click(within(card).getByRole("button", { name: "Deny" }));
      expect(screen.getByRole("dialog")).not.toHaveTextContent(
        "walk-hidden-test-value",
      );
    },
  );

  it("keeps the existing no-arguments review when the bound fields cannot be confirmed", () => {
    const row = approval(MAILJET, mailjetFields);
    row.call.approvable = false;
    state.rows = [row];
    render(page());
    expect(
      screen.queryByRole("region", { name: "Action preview" }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText(/These arguments can't be confirmed/),
    ).toBeVisible();
    expect(screen.queryByText("bob@walk.example.test")).not.toBeInTheDocument();
  });
});

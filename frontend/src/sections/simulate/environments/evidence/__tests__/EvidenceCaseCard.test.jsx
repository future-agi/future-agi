import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
import EvidenceCaseCard from "../EvidenceCaseCard";
import {
  formatRedactedPlainText,
  isRedactionToken,
  redactionChipLabel,
  splitRedactedText,
} from "../redactionTokens";

const baseItem = (overrides = {}) => ({
  id: "case-1",
  status: "pending",
  name: "Refund escalation call",
  source_available: true,
  transcript: {
    status: "present",
    turns: [
      {
        trace_id: "t-1",
        role: "user",
        text: "Reach me at <EMAIL_ADDRESS> or <PHONE_NUMBER>.",
      },
      {
        trace_id: "t-2",
        role: "assistant",
        text: "Thanks <PERSON>, we updated your ticket.",
      },
    ],
  },
  ...overrides,
});

describe("redactionTokens", () => {
  it("maps known and fallback redaction tokens to readable chip labels", () => {
    expect(redactionChipLabel("<EMAIL_ADDRESS>")).toBe("email removed");
    expect(redactionChipLabel("<PHONE_NUMBER>")).toBe("phone removed");
    expect(redactionChipLabel("<PERSON>")).toBe("name removed");
    expect(redactionChipLabel("<CREDIT_CARD>")).toBe("card removed");
    expect(redactionChipLabel("<ORDER_REF>")).toBe("order ref removed");
  });

  it("detects bare redaction tokens without matching normal text or HTML tags", () => {
    expect(isRedactionToken("<EMAIL_ADDRESS>")).toBe(true);
    expect(isRedactionToken("  <PHONE_NUMBER>  ")).toBe(true);
    expect(isRedactionToken("Refund call")).toBe(false);
    expect(isRedactionToken("<div>")).toBe(false);
  });

  it("splits text into plain and token segments while leaving lowercase tags alone", () => {
    expect(
      splitRedactedText("Contact <EMAIL_ADDRESS> about <span>order</span>"),
    ).toEqual([
      { type: "text", offset: 0, value: "Contact " },
      {
        type: "token",
        offset: 8,
        token: "<EMAIL_ADDRESS>",
        label: "email removed",
      },
      { type: "text", offset: 23, value: " about <span>order</span>" },
    ]);
    expect(formatRedactedPlainText("Hi <PERSON> (<EMAIL_ADDRESS>)")).toBe(
      "Hi name removed (email removed)",
    );
  });
});

describe("EvidenceCaseCard", () => {
  it("renders redacted placeholders as readable chips instead of raw tokens", () => {
    render(
      <MemoryRouter>
        <EvidenceCaseCard item={baseItem()} kind="session" />
      </MemoryRouter>,
    );

    expect(screen.getByText("email removed")).toBeInTheDocument();
    expect(screen.getByText("phone removed")).toBeInTheDocument();
    expect(screen.getByText("name removed")).toBeInTheDocument();
    expect(screen.queryByText(/<EMAIL_ADDRESS>/)).not.toBeInTheDocument();
    expect(screen.queryByText(/<PHONE_NUMBER>/)).not.toBeInTheDocument();
    expect(screen.queryByText(/<PERSON>/)).not.toBeInTheDocument();
  });

  it("uses the transcript's own name as the title instead of a redaction token", () => {
    render(
      <MemoryRouter>
        <EvidenceCaseCard
          item={baseItem({
            name: "Billing dispute transcript",
            transcript: {
              status: "present",
              turns: [
                { trace_id: "t-1", role: "user", text: "<EMAIL_ADDRESS>" },
              ],
            },
          })}
          kind="transcript"
        />
      </MemoryRouter>,
    );

    const heading = screen.getByRole("heading", { level: 3 });
    expect(heading).toHaveTextContent("Billing dispute transcript");
    expect(screen.getAllByText("Billing dispute transcript")).toHaveLength(1);
    expect(screen.getByText("email removed")).toBeInTheDocument();
  });

  it("falls back to formatted turn text when a transcript name is missing or a bare token", () => {
    render(
      <MemoryRouter>
        <EvidenceCaseCard
          item={baseItem({
            name: "<EMAIL_ADDRESS>",
            transcript: {
              status: "present",
              turns: [
                {
                  trace_id: "t-1",
                  role: "user",
                  text: "My email is <EMAIL_ADDRESS>",
                },
              ],
            },
          })}
          kind="transcript"
        />
      </MemoryRouter>,
    );

    const heading = screen.getByRole("heading", { level: 3 });
    expect(heading).toHaveTextContent("My email is email removed");
    expect(heading.textContent).not.toContain("<EMAIL_ADDRESS>");
  });
});

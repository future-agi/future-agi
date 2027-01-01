import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import SigningSecretDialog from "../SigningSecretDialog";

vi.mock("src/components/iconify", () => ({ default: () => null }));

describe("SigningSecretDialog", () => {
  it("shows the secret and keeps it out of session replay", () => {
    render(
      <SigningSecretDialog open secret="example-secret" onClose={vi.fn()} />,
    );
    const secret = screen.getByTestId("signing-secret-value");
    expect(secret).toHaveTextContent("example-secret");
    expect(secret).toHaveClass("ph-no-capture");
    expect(secret).toHaveAttribute("data-sentry-block");
  });

  // services/remote_eval.py call_scorer signs the raw body as `sha256=<hex>`,
  // two of them with a comma while an old secret still works, and sends no
  // time (test_remote_eval_real_runs.py checks it as a customer would).
  it("describes the signature the server really sends", () => {
    render(
      <SigningSecretDialog
        open
        secret="example-secret"
        rotatedUntil="2026-12-25T10:00:00+00:00"
        onClose={vi.fn()}
      />,
    );
    const text = document.body.textContent;
    expect(text).toContain("X-FutureAGI-Signature: sha256=<hex>");
    expect(text).toContain("an HMAC-SHA256 of the request body");
    expect(text).toContain("separated by a comma");
    expect(text).not.toMatch(/t=<unix>|v1=|5 minutes/);
  });
});

/* eslint-disable react/prop-types */
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { FormProvider, useForm } from "react-hook-form";
import { afterEach, describe, expect, it, vi } from "vitest";
import PasswordSentLogin from "../PasswordSentView.jsx/PasswordSentLogin";

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn() },
  endpoints: { auth: { passwordResetInitiate: "/reset" } },
}));
vi.mock("src/utils/logger", () => ({
  default: { error: vi.fn() },
}));
vi.mock("src/components/iconify", () => ({
  default: () => <span data-testid="icon" />,
}));

function Wrapper() {
  const methods = useForm({ defaultValues: { password: "" } });
  const client = new QueryClient();
  return (
    <QueryClientProvider client={client}>
      <FormProvider {...methods}>
        <PasswordSentLogin
          email="alice@example.com"
          setRegisterSuccess={vi.fn()}
          password={{ value: false, onToggle: vi.fn() }}
          isSubmitting={false}
        />
      </FormProvider>
    </QueryClientProvider>
  );
}

afterEach(cleanup);

describe("PasswordSentLogin responsive width", () => {
  it("uses fluid 100% width rather than fixed desktop pixel widths", () => {
    const { container } = render(<Wrapper />);
    expect(screen.getByText("alice@example.com")).toBeInTheDocument();
    const rootStack = container.firstElementChild;
    expect(rootStack).not.toBeNull();
    const styles = getComputedStyle(rootStack);
    expect(styles.width).not.toBe("640px");
    expect(styles.width).toBe("100%");
    expect(styles.maxWidth).toBe("440px");
  });
});

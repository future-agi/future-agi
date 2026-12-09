import { describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";
import ActionMenu from "../ActionMenu";
import KeyCards from "../KeyCards";
import SecretKeyRenderer from "../SecretKeyRenderer";

vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn(), delete: vi.fn() },
  endpoints: {
    keys: {
      enableKey: "/accounts/key/enable_key/",
      disablekey: "/accounts/key/disable_key/",
      deleteKey: "/accounts/key/delete_secret_key/",
    },
  },
}));

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/components/svg-color", () => ({
  default: () => <span data-testid="svg-color" />,
}));

const key = {
  id: "key-1",
  key_name: "fixture-key",
  type: "user",
  enabled: true,
};

describe("API key list narrow layout", () => {
  it("keeps hint tail visible when the cell narrows", () => {
    render(<SecretKeyRenderer value="2627**********98b6" />);

    // jsdom does not lay out the cell; check what anchors the text end.
    const hint = screen.getByText("2627**********98b6");
    expect(hint).toHaveStyle({ flexShrink: "0" });
    expect(hint.parentElement).toHaveStyle({
      display: "flex",
      justifyContent: "flex-end",
      overflow: "hidden",
      maxWidth: "100%",
    });
  });

  it("gives the phone action control a 44px target", () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <KeyCards rows={[key]} />
      </QueryClientProvider>,
    );

    expect(
      screen.getByRole("button", { name: /actions for fixture-key/i }),
    ).toHaveStyle({ minHeight: "44px" });
  });

  it("keeps the table action control compact", () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <ActionMenu data={key} />
      </QueryClientProvider>,
    );

    expect(
      screen.getByRole("button", { name: /actions for fixture-key/i }),
    ).not.toHaveStyle({ minHeight: "44px" });
  });
});

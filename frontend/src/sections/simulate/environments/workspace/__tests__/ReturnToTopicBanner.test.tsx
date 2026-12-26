import { beforeEach, describe, expect, it } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";

import ReturnToTopicBanner from "../ReturnToTopicBanner";
import {
  RETURN_TO_TOPIC_KEY,
  readReturnToTopic,
  saveReturnToTopic,
} from "../returnToTopic";

const appTheme = createTheme({
  palette: { ...palette("light"), mode: "light" },
});
const TOPIC = "/dashboard/insights/p1/topics/want/t1?period=7";

function LocationEcho() {
  const { pathname, search } = useLocation();
  return <div data-testid="loc">{`${pathname}${search}`}</div>;
}

const show = (ready: boolean, environmentId = "env-1") =>
  render(
    <ThemeProvider theme={appTheme}>
      <MemoryRouter initialEntries={["/dashboard/simulate/environments/env-1"]}>
        <ReturnToTopicBanner environmentId={environmentId} ready={ready} />
        <LocationEcho />
      </MemoryRouter>
    </ThemeProvider>,
  );
const banner = () => screen.queryByTestId("return-to-topic-banner");
const save = (waits: boolean) =>
  saveReturnToTopic({
    href: TOPIC,
    name: "Refund status",
    environmentId: "env-1",
    waits,
  });

beforeEach(() => {
  window.sessionStorage.clear();
});

describe("ReturnToTopicBanner", () => {
  it("shows only in the environment a topic led to", () => {
    show(true);
    expect(banner()).toBeNull();
    save(true);
    show(true, "env-2");
    expect(banner()).toBeNull();
  });

  it("says the topic's sessions can be added once it is built", () => {
    save(true);
    show(false);
    expect(banner()).toHaveTextContent(
      "Being built for “Refund status”. Add its sessions when it is ready.",
    );
    fireEvent.click(screen.getByRole("button", { name: "Back to topic" }));
    expect(screen.getByTestId("loc")).toHaveTextContent(TOPIC);
  });

  it("leads to the step that adds them when it is ready, once", () => {
    save(true);
    show(true);
    fireEvent.click(screen.getByRole("button", { name: "Add them" }));
    expect(screen.getByTestId("loc")).toHaveTextContent(
      `${TOPIC}&action=simulate`,
    );
    expect(readReturnToTopic()).toBeNull();
  });

  it("only leads back where the sessions are in already, and can be dismissed", () => {
    save(false);
    show(true);
    expect(banner()).toHaveTextContent("Opened from “Refund status”");
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(banner()).toBeNull();
    expect(readReturnToTopic()).toBeNull();
  });

  it.each(["https://elsewhere.example", "//elsewhere.example", "", null])(
    "never leads to another site (%s)",
    (href) => {
      window.sessionStorage.setItem(
        RETURN_TO_TOPIC_KEY,
        JSON.stringify({ href, name: "x", environmentId: "env-1" }),
      );
      show(true);
      expect(banner()).toBeNull();
    },
  );
});

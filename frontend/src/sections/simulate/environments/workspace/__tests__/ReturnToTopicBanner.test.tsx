import { beforeEach, describe, expect, it } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";

import ReturnToTopicBanner from "../ReturnToTopicBanner";
import {
  CONNECTING_AGENT,
  NEW_ENVIRONMENT,
  RETURN_TO_TOPIC_KEY,
  readReturnToTopic,
  saveReturnToTopic,
  takeReturnToTopic,
} from "../returnToTopic";

const appTheme = createTheme({
  palette: { ...palette("light"), mode: "light" },
});
const TOPIC = "/dashboard/insights/p1/topics/want/t1?period=7";

function LocationEcho() {
  const { pathname, search } = useLocation();
  return <div data-testid="loc">{`${pathname}${search}`}</div>;
}

const show = (
  buildStatus?: string,
  environmentId = "env-1",
  status?: string,
  linkedProjectId?: string | null,
) =>
  render(
    <ThemeProvider theme={appTheme}>
      <MemoryRouter initialEntries={["/dashboard/simulate/environments/env-1"]}>
        <ReturnToTopicBanner
          environmentId={environmentId}
          buildStatus={buildStatus}
          status={status}
          linkedProjectId={linkedProjectId}
        />
        <LocationEcho />
      </MemoryRouter>
    </ThemeProvider>,
  );
const banner = () => screen.queryByTestId("return-to-topic-banner");
const save = (waits: boolean, more = {}) =>
  saveReturnToTopic({
    href: TOPIC,
    name: "Refund status",
    environmentId: "env-1",
    waits,
    filtered: false,
    units: "sessions",
    ...more,
  });

beforeEach(() => {
  window.sessionStorage.clear();
});

describe("ReturnToTopicBanner", () => {
  it("shows only in the environment a topic led to", () => {
    show("ready");
    expect(banner()).toBeNull();
    save(true);
    show("ready", "env-2");
    expect(banner()).toBeNull();
  });

  it("says the topic's sessions can be added once it is built", () => {
    save(true);
    show("building");
    expect(banner()).toHaveTextContent(
      "Being built for “Refund status”. Add its sessions when it is ready.",
    );
    fireEvent.click(screen.getByRole("button", { name: "Back to topic" }));
    expect(screen.getByTestId("loc")).toHaveTextContent(TOPIC);
  });

  it.each([
    ["needs_input", undefined, "Waits for your answer. Then it is built for"],
    ["failed", undefined, "The build for “Refund status” stopped"],
    ["building", "cancelling", "The build for “Refund status” stopped"],
  ])(
    "says how the build stands as the page does (%s, %s)",
    (buildStatus, status, words) => {
      save(true);
      show(buildStatus, "env-1", status);
      expect(banner()).toHaveTextContent(words);
      expect(banner()).not.toHaveTextContent("Being built");
      expect(
        screen.getByRole("button", { name: "Back to topic" }),
      ).toBeVisible();
    },
  );

  it("leads to the step that adds them when it is ready, once", () => {
    save(true, { units: "runs" });
    show("ready");
    // In the project's own word.
    expect(banner()).toHaveTextContent("Ready for the runs of “Refund status”");
    fireEvent.click(screen.getByRole("button", { name: "Add them" }));
    expect(screen.getByTestId("loc")).toHaveTextContent(
      `${TOPIC}&action=simulate`,
    );
    expect(readReturnToTopic()).toBeNull();
  });

  it("only leads back where the sessions are in already, and can be dismissed", () => {
    save(false);
    show("ready");
    expect(banner()).toHaveTextContent("Opened from “Refund status”");
    expect(banner()).not.toHaveTextContent("filter");
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(banner()).toBeNull();
    expect(readReturnToTopic()).toBeNull();
  });

  it.each([
    [undefined, "Once your agent is connected, go back to “Refund status”"],
    [null, "Link this agent to the project of “Refund status”, then go back"],
    // Linked to another project, the topic's step doesn't know it either.
    ["p2", "Link this agent to the project of “Refund status”, then go back"],
    ["p1", "Your agent is connected. Go back to “Refund status” to build"],
  ])(
    "says how far the agent is that the topic waits for (linked to %s)",
    (project, words) => {
      save(true, { environmentId: CONNECTING_AGENT });
      show(undefined, CONNECTING_AGENT, undefined, project);
      expect(banner()).toHaveTextContent(words);
      fireEvent.click(screen.getByRole("button", { name: "Back to topic" }));
      expect(screen.getByTestId("loc")).toHaveTextContent(
        `${TOPIC}&action=simulate`,
      );
    },
  );

  it("leads back from where an environment is built first, and from the one that is", () => {
    save(true, { environmentId: NEW_ENVIRONMENT });
    const list = show(undefined, NEW_ENVIRONMENT);
    expect(banner()).toHaveTextContent(
      "Build an environment for “Refund status” here. Its page leads back to add the sessions.",
    );
    list.unmount();

    takeReturnToTopic("env-7");
    show("building", "env-7");
    expect(banner()).toHaveTextContent("Being built for “Refund status”.");
    // Another build later is not the topic's.
    takeReturnToTopic("env-8");
    expect(readReturnToTopic()?.environmentId).toBe("env-7");
  });

  it("says that a filter that was on does not come back", () => {
    save(false, { filtered: true });
    show("ready");
    expect(banner()).toHaveTextContent(
      "Its filter is not kept: you go back to the whole topic.",
    );
  });

  it("reads a way back kept by an earlier version", () => {
    window.sessionStorage.setItem(
      RETURN_TO_TOPIC_KEY,
      JSON.stringify({ href: TOPIC, name: "x", environmentId: "env-1" }),
    );
    expect(readReturnToTopic()).toMatchObject({
      filtered: false,
      units: "sessions",
      waits: false,
    });
  });

  it.each(["https://elsewhere.example", "//elsewhere.example", "", null])(
    "never leads to another site (%s)",
    (href) => {
      window.sessionStorage.setItem(
        RETURN_TO_TOPIC_KEY,
        JSON.stringify({ href, name: "x", environmentId: "env-1" }),
      );
      show("ready");
      expect(banner()).toBeNull();
    },
  );
});

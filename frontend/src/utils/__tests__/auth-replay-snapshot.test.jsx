import React from "react";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
// The recorder script posthog-js ships; it registers itself on window.
import "posthog-js/dist/posthog-recorder.js";
import AuthClassicLayout from "src/layouts/auth/classic";
import { initPostHog } from "src/utils/PostHog/posthog";

const mocks = vi.hoisted(() => ({
  posthog: { init: vi.fn(), capture: vi.fn() },
}));

vi.mock("posthog-js", () => ({ default: mocks.posthog }));
vi.mock("src/config-global", async (importOriginal) => ({
  ...(await importOriginal()),
  CURRENT_ENVIRONMENT: "test",
  POSTHOG_KEY: "phc_test",
  POSTHOG_HOST: "https://posthog.example.test",
}));

// rrweb event types and the incremental source for input values.
const FULL_SNAPSHOT = 2;
const INCREMENTAL_SNAPSHOT = 3;
const INPUT_SOURCE = 5;

const LOGIN_PATH = "/auth/jwt/login";
const ORDINARY_PATH = "/dashboard/develop";

const PAGE_TEXT = "Code sent to person@example.test";
const OUTSIDE_TEXT = "Text outside the page root";
const OUTSIDE_VALUE = "outside-value";
const FIELDS = {
  "Email address": { type: "email", value: "person@example.test" },
  "Full name": { type: "text", value: "Example Person" },
  Password: { type: "password", value: "Example123" },
};

const stars = (text) => text.replace(/\S/g, "*");
const starsPerCharacter = (text) => "*".repeat(text.length);

let sessionRecording;
let stopRecording;

beforeAll(() => {
  initPostHog();
  sessionRecording = mocks.posthog.init.mock.calls[0][1].session_recording;
});

afterEach(() => {
  stopRecording?.();
  stopRecording = undefined;
  cleanup();
  window.history.replaceState(null, "", "/");
});

function renderAuthPageAt(path) {
  window.history.replaceState(null, "", path);
  render(
    <>
      <p data-testid="outside-text">{OUTSIDE_TEXT}</p>
      <input aria-label="Outside field" defaultValue={OUTSIDE_VALUE} />
      <MemoryRouter initialEntries={[LOGIN_PATH]}>
        <AuthClassicLayout>
          <p data-testid="page-text">{PAGE_TEXT}</p>
          {Object.entries(FIELDS).map(([label, { type, value }]) => (
            <input
              key={label}
              aria-label={label}
              type={type}
              defaultValue={value}
            />
          ))}
        </AuthClassicLayout>
      </MemoryRouter>
    </>,
  );
}

// Starts the real recorder with the settings the app gives PostHog. The
// returned events already hold the full snapshot.
function startRecording() {
  const events = [];
  stopRecording = window.__PosthogExtensions__.rrweb.record({
    ...sessionRecording,
    emit: (event) => events.push(event),
  });
  expect(stopRecording).toEqual(expect.any(Function));
  return events;
}

const withDescendants = (node) => [
  node,
  ...(node.childNodes ?? []).flatMap(withDescendants),
];

function recordedNode(events, attribute, value) {
  const snapshot = events.find((event) => event.type === FULL_SNAPSHOT);
  expect(snapshot).toBeDefined();
  const node = withDescendants(snapshot.data.node).find(
    (candidate) => candidate.attributes?.[attribute] === value,
  );
  expect(node).toBeDefined();
  return node;
}

const recordedText = (events, testId) =>
  recordedNode(events, "data-testid", testId).childNodes[0].textContent;
const recordedValue = (events, label) =>
  recordedNode(events, "aria-label", label).attributes.value;

describe("auth pages in the PostHog replay recorder", () => {
  it.each([LOGIN_PATH, ORDINARY_PATH])(
    "masks text and input values inside the auth page root at %s",
    (path) => {
      renderAuthPageAt(path);
      expect(screen.getByTestId("page-text")).toHaveTextContent(PAGE_TEXT);

      const events = startRecording();

      expect(recordedText(events, "page-text")).toBe(stars(PAGE_TEXT));
      Object.entries(FIELDS).forEach(([label, { value }]) => {
        expect(screen.getByLabelText(label)).toHaveValue(value);
        expect(recordedValue(events, label)).toBe(starsPerCharacter(value));
      });
      const recorded = JSON.stringify(events);
      expect(recorded).not.toContain(PAGE_TEXT);
      Object.values(FIELDS).forEach(({ value }) => {
        expect(recorded).not.toContain(value);
      });

      // Text outside the root is recorded as it is.
      expect(recordedText(events, "outside-text")).toBe(OUTSIDE_TEXT);
    },
  );

  it("masks input values outside the root only at an auth address", () => {
    renderAuthPageAt(LOGIN_PATH);
    expect(recordedValue(startRecording(), "Outside field")).toBe(
      starsPerCharacter(OUTSIDE_VALUE),
    );
    stopRecording();

    window.history.replaceState(null, "", ORDINARY_PATH);
    expect(recordedValue(startRecording(), "Outside field")).toBe(
      OUTSIDE_VALUE,
    );
  });

  it("masks values typed into the auth page while recording", () => {
    renderAuthPageAt(ORDINARY_PATH);
    const events = startRecording();
    const typed = "typed@example.test";

    fireEvent.change(screen.getByLabelText("Email address"), {
      target: { value: typed },
    });

    const inputs = events.filter(
      (event) =>
        event.type === INCREMENTAL_SNAPSHOT &&
        event.data.source === INPUT_SOURCE,
    );
    expect(inputs.map((event) => event.data.text)).toEqual([
      starsPerCharacter(typed),
    ]);
    expect(JSON.stringify(events)).not.toContain(typed);
  });
});

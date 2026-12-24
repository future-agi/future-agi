import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { DIAGNOSIS, LOAD_AGAIN, STILL_LOADING } from "src/sections/omega/embed";

import {
  ASK_AGAIN_MS,
  CONSOLE_EMPTY_LIMIT_MS,
  CONSOLE_LOAD_LIMIT_MS,
  CONSOLE_UNSEEN_LIMIT_MS,
  consoleBuildUrl,
  explainConsoleNoHello,
} from "../console-answer";

const HERE = "https://app.example.com";
const SAME = "/omega/console/?embed=1";
const OTHER = "https://console.example.com/?embed=1";

const answering = (body, init) =>
  vi.fn(async () => new Response(body, { status: 200, ...init }));
const CONSOLE = JSON.stringify({ build: "0123456789ab" });

const holding = (html) => ({
  contentDocument: new DOMParser().parseFromString(html, "text/html"),
});
const SCRIPT = `<script src="${HERE}/omega/console/assets/console-1.js"></script>`;
const CONSOLE_PAGE = holding(`${SCRIPT}<div id="root"></div>`);
const FAILED_PAGE = holding(
  `${SCRIPT}<div id="root"><main role="alert">Console cannot load.</main></div>`,
);
const ERROR_PAGE = holding("<h1>502 Bad Gateway</h1>");
const OWN_PAGE = holding(
  `<script src="${HERE}/assets/index-1.js"></script><div id="root"></div>`,
);
// The browser's own error page, or a page it blocked. Firefox shows it for a cut
// connection without a load event.
const BLOCKED = { contentDocument: null };
// What every frame holds until its page arrives. Safari leaves it there for a
// cut connection, without a load event.
const NO_PAGE_YET = holding("");

const explain = async (wait, fetchImpl) => {
  const answer = explainConsoleNoHello(
    { src: SAME, loaded: true, waitedMs: 6000, frame: ERROR_PAGE, ...wait },
    { origin: HERE, fetchImpl },
  );
  await vi.advanceTimersByTimeAsync(ASK_AGAIN_MS);
  return answer;
};

beforeEach(() => {
  vi.useFakeTimers();
});
afterEach(() => {
  vi.useRealTimers();
});

describe("explainConsoleNoHello", () => {
  it("keeps waiting for a frame that has no page yet while a Console is served at the address, and loads it once more", async () => {
    const fetchImpl = answering(CONSOLE);
    const wait = { loaded: false, frame: NO_PAGE_YET };
    const after = (waitedMs, more) =>
      explain({ ...wait, ...more, waitedMs }, fetchImpl);
    expect(await explain(wait, fetchImpl)).toBe(STILL_LOADING);
    expect(await after(CONSOLE_EMPTY_LIMIT_MS - 1)).toBe(STILL_LOADING);
    // The Console has answered a question asked long after the page.
    expect(await after(CONSOLE_EMPTY_LIMIT_MS)).toBe(LOAD_AGAIN);
    const again = { loadedAgain: true };
    expect(await after(CONSOLE_LOAD_LIMIT_MS - 1, again)).toBe(STILL_LOADING);
    expect(await after(CONSOLE_LOAD_LIMIT_MS, again)).toBe(DIAGNOSIS.tooSlow);
    const [url, init] = fetchImpl.mock.calls[0];
    expect(url).toBe(`${HERE}/omega/console/build.json`);
    expect(init).toMatchObject({
      credentials: "same-origin",
      cache: "no-store",
    });
  });

  it.each([
    ["answers", { status: 200 }],
    ["fails", { status: 502 }],
  ])(
    "keeps a page that came while the address was asked, when it %s",
    async (_name, init) => {
      const frame = { ...NO_PAGE_YET };
      const fetchImpl = vi.fn(async () => {
        frame.contentDocument = CONSOLE_PAGE.contentDocument;
        return new Response(CONSOLE, init);
      });
      const wait = { loaded: false, frame, waitedMs: CONSOLE_EMPTY_LIMIT_MS };
      expect(await explain(wait, fetchImpl)).toBe(STILL_LOADING);
    },
  );

  it("knows the Console's own page in the frame without asking, and names the slow line in the end", async () => {
    const fetchImpl = answering("Unauthorized", { status: 401 });
    const wait = { frame: CONSOLE_PAGE };
    expect(await explain(wait, fetchImpl)).toBe(STILL_LOADING);
    // Its code can hold the frame's load event back.
    expect(await explain({ ...wait, loaded: false }, fetchImpl)).toBe(
      STILL_LOADING,
    );
    expect(
      await explain({ ...wait, waitedMs: CONSOLE_LOAD_LIMIT_MS }, fetchImpl),
    ).toBe(DIAGNOSIS.tooSlow);
    expect(fetchImpl).not.toHaveBeenCalled();
  });

  it.each([
    ["an error page", ERROR_PAGE],
    ["this site's own page", OWN_PAGE],
    ["a page the browser blocked", BLOCKED],
  ])(
    "loads the frame once more when it holds %s and the Console is there, then names the installation",
    async (_name, frame) => {
      const fetchImpl = answering(CONSOLE);
      expect(await explain({ frame }, fetchImpl)).toBe(LOAD_AGAIN);
      expect(
        await explain({ frame, loadedAgain: true }, fetchImpl),
      ).toBeUndefined();
    },
  );

  it("knows an error page that came without a load event", async () => {
    const fetchImpl = answering(CONSOLE);
    const wait = { loaded: false, frame: BLOCKED };
    expect(await explain(wait, fetchImpl)).toBe(LOAD_AGAIN);
    expect(
      await explain({ ...wait, loadedAgain: true }, fetchImpl),
    ).toBeUndefined();
  });

  it("loads the Console once more when its own page says it cannot load, then says it did not arrive", async () => {
    const fetchImpl = answering(CONSOLE);
    const wait = { frame: FAILED_PAGE };
    expect(await explain(wait, fetchImpl)).toBe(LOAD_AGAIN);
    expect(await explain({ ...wait, loadedAgain: true }, fetchImpl)).toBe(
      DIAGNOSIS.tooSlow,
    );
  });

  it("loads the Console once more when one of its own scripts got an error for an answer", async () => {
    const fetchImpl = answering(CONSOLE);
    const main = `${HERE}/omega/console/assets/console-1.js`;
    const answered = (...answers) => ({
      ...CONSOLE_PAGE,
      contentWindow: { performance: { getEntriesByType: () => answers } },
    });
    const wait = { frame: answered({ name: main, responseStatus: 502 }) };
    expect(await explain(wait, fetchImpl)).toBe(LOAD_AGAIN);
    expect(await explain({ ...wait, loadedAgain: true }, fetchImpl)).toBe(
      DIAGNOSIS.tooSlow,
    );
    // Its code arrived, the browser does not keep the status, or it is not a
    // script of the page: a wait.
    for (const frame of [
      answered({ name: main, responseStatus: 200 }),
      answered({ name: main }),
      answered({ name: `${HERE}/omega/api/x`, responseStatus: 404 }),
    ]) {
      expect(await explain({ frame }, fetchImpl)).toBe(STILL_LOADING);
    }
  });

  it("does not call the address broken for one lost question", async () => {
    const fetchImpl = answering(CONSOLE).mockRejectedValueOnce(
      new TypeError("Failed to fetch"),
    );
    expect(
      await explain({ loaded: false, frame: NO_PAGE_YET }, fetchImpl),
    ).toBe(STILL_LOADING);
    expect(fetchImpl).toHaveBeenCalledTimes(2);
  });

  it.each([
    ["a 404", answering("Not found", { status: 404 })],
    ["a 502", answering("Bad gateway", { status: 502 })],
    ["this site's own page", answering("<!doctype html><title>App</title>")],
    ["JSON that is not a Console build", answering("null")],
    [
      "a refused connection",
      vi.fn(async () => {
        throw new TypeError("Failed to fetch");
      }),
    ],
  ])("leaves %s to the installation message at once", async (_name, answer) => {
    expect(await explain({}, answer)).toBeUndefined();
    expect(await explain({ loaded: false }, answer)).toBeUndefined();
  });

  it("counts no answer in time as a slow line until the limit", async () => {
    const silent = vi.fn(
      (_url, { signal }) =>
        new Promise((_resolve, reject) => {
          signal.addEventListener("abort", () => reject(signal.reason));
        }),
    );
    const after = async (waitedMs, wait) => {
      const answer = explain({ waitedMs, ...wait }, silent);
      await vi.advanceTimersByTimeAsync(5000);
      return answer;
    };
    const noPage = { loaded: false, frame: NO_PAGE_YET };
    expect(await after(CONSOLE_LOAD_LIMIT_MS - 1, noPage)).toBe(STILL_LOADING);
    expect(await after(CONSOLE_LOAD_LIMIT_MS, noPage)).toBeUndefined();
    // The frame already holds an error page: that is no slow line.
    expect(await after(CONSOLE_UNSEEN_LIMIT_MS - 1)).toBe(STILL_LOADING);
    expect(await after(CONSOLE_UNSEEN_LIMIT_MS)).toBeUndefined();
    const unreadable = { loaded: false, frame: BLOCKED };
    expect(await after(CONSOLE_UNSEEN_LIMIT_MS, unreadable)).toBeUndefined();
  });

  it("waits less for a Console on its own origin, whose answer it cannot read", async () => {
    // What a browser gives for a no-cors request.
    const opaque = vi.fn(async () => ({
      type: "opaque",
      ok: false,
      status: 0,
    }));
    expect(await explain({ src: OTHER }, opaque)).toBe(STILL_LOADING);
    expect(opaque).toHaveBeenCalledWith(
      "https://console.example.com/build.json",
      expect.objectContaining({ mode: "no-cors", credentials: "omit" }),
    );
    expect(
      await explain({ src: OTHER, waitedMs: CONSOLE_UNSEEN_LIMIT_MS }, opaque),
    ).toBeUndefined();
    // Without a page yet it is the line that is slow.
    expect(
      await explain(
        { src: OTHER, loaded: false, waitedMs: CONSOLE_UNSEEN_LIMIT_MS },
        opaque,
      ),
    ).toBe(STILL_LOADING);
  });

  it("leaves a Console on this computer to the shared diagnosis", async () => {
    const fetchImpl = answering(CONSOLE);
    expect(
      await explain(
        { src: "http://127.0.0.1:5180/?embed=1", loaded: false },
        fetchImpl,
      ),
    ).toBeUndefined();
    expect(fetchImpl).not.toHaveBeenCalled();
  });
});

describe("consoleBuildUrl", () => {
  it.each([
    ["/omega/console/?embed=1", `${HERE}/omega/console/build.json`],
    ["/omega/console?embed=1", `${HERE}/omega/console/build.json`],
    ["/omega/console/console.html?embed=1", `${HERE}/omega/console/build.json`],
    [
      "https://console.example.com?embed=1",
      "https://console.example.com/build.json",
    ],
  ])("finds the build beside %s", (src, expected) => {
    expect(consoleBuildUrl(src, HERE)).toBe(expected);
  });
});

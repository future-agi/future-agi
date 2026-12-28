/*
  Demo mode (VITE_DEMO_MODE=true): the app runs with no backend and no
  sign-in. Every API request is answered in the browser from invented sample
  data, and live sockets stay quiet. entry.js loads this file only when the
  flag is on, so a normal build never contains it.
*/
import axios, { AxiosError } from "axios";
import appAxios from "src/utils/axios";
import { createRouter } from "./router";
import { ROUTES } from "./routes";
import empties from "./empties.json";

const HOME = "/dashboard/simulate/environments";
// Quick enough to feel local, slow enough for loading states to be seen.
const LATENCY_MS = 120;

const wait = (ms, signal) =>
  new Promise((resolve, reject) => {
    const timer = setTimeout(resolve, ms);
    signal?.addEventListener?.("abort", () => {
      clearTimeout(timer);
      reject(new DOMException("Aborted", "AbortError"));
    });
  });

/* The sample answer, else an empty one in the contract's shape. The contract
   is big, so it loads with the first request that needs it. */
const respond = async (router, ...request) => {
  const answered = router.answer(...request);
  if (!answered.missing) return answered;
  const { contractAnswer } = await import("./contractAnswers");
  const { method, path } = answered.missing;
  return {
    status: answered.status,
    data: contractAnswer(method, path) ?? answered.data,
  };
};

export const createDemoAdapter = (router, { latency = LATENCY_MS } = {}) =>
  async function demoAdapter(config) {
    try {
      await wait(latency, config.signal);
    } catch {
      throw new axios.CanceledError(undefined, config);
    }
    const base = /^https?:/.test(config.url || "") ? "" : config.baseURL || "";
    const { status, data } = await respond(
      router,
      config.method,
      `${base}${config.url || ""}`,
      config.params,
      config.data,
    );
    const response = {
      data,
      status,
      statusText: status < 400 ? "OK" : "Error",
      headers: {},
      config,
      request: {},
    };
    if (status < 400) return response;
    throw new AxiosError(
      `Request failed with status code ${status}`,
      status >= 500 ? AxiosError.ERR_BAD_RESPONSE : AxiosError.ERR_BAD_REQUEST,
      config,
      {},
      response,
    );
  };

/* A socket that never opens: screens fall back to asking again on a timer. */
class QuietSocket extends EventTarget {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSING = 2;
  static CLOSED = 3;
  constructor(url) {
    super();
    this.url = String(url);
    this.readyState = QuietSocket.CONNECTING;
    this.bufferedAmount = 0;
    this.protocol = "";
  }
  send() {}
  close() {
    this.readyState = QuietSocket.CLOSED;
  }
}

const apiBase = () =>
  window.__FUTURE_AGI_CONFIG__?.VITE_HOST_API ||
  import.meta.env.VITE_HOST_API ||
  "http://localhost:8000";

export function installDemoMode() {
  localStorage.setItem("accessToken", "demo-token");
  localStorage.setItem("rememberMe", "true");
  if (!/^\/(dashboard\/.|shared\/)/.test(window.location.pathname)) {
    window.history.replaceState(null, "", HOME);
  }

  const host = apiBase();
  const router = createRouter(ROUTES, {
    empties,
    basePath: new URL(host, window.location.href).pathname.replace(/\/+$/, ""),
  });
  // Requests with no sample answer yet, readable in the console.
  window.__demoMisses = router.misses;

  // The app's own client, and any client made from the package later.
  const adapter = createDemoAdapter(router);
  appAxios.defaults.adapter = adapter;
  axios.defaults.adapter = adapter;

  const realFetch = window.fetch.bind(window);
  window.fetch = async (input, init = {}) => {
    const url = typeof input === "string" ? input : input?.url || String(input);
    if (!url.startsWith(host)) return realFetch(input, init);
    const { status, data } = await respond(
      router,
      init.method,
      url,
      {},
      init.body,
    );
    return new Response(JSON.stringify(data ?? null), {
      status,
      headers: { "Content-Type": "application/json" },
    });
  };
  const RealSocket = window.WebSocket;
  // The dev server's own reload socket keeps working.
  window.WebSocket = new Proxy(RealSocket, {
    construct: (Target, args) =>
      String(args[1] ?? "").startsWith("vite")
        ? new Target(...args)
        : new QuietSocket(args[0]),
  });
}

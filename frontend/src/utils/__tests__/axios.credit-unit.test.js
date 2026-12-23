import { AxiosHeaders } from "axios";
import { expect, it } from "vitest";

import axiosInstance, { CREDIT_UNIT_HEADER } from "../axios";

const send = (config) =>
  axiosInstance.interceptors.request.handlers.find(
    (handler) => handler.fulfilled,
  ).fulfilled({ headers: new AxiosHeaders(), ...config });

const unitOf = async (config) =>
  AxiosHeaders.from((await send(config)).headers).get(CREDIT_UNIT_HEADER);

const POLICY = "/simulate/api/run-policy/";
const RERUN = "/simulate/test-executions/exec-1/rerun-calls/";

it("names the credit unit with every run limit it sends", async () => {
  expect(
    await unitOf({ url: POLICY, method: "put", data: { max_run_credits: 5 } }),
  ).toBe("usd_1");
  expect(
    await unitOf({
      url: RERUN,
      method: "post",
      data: {
        rerun_type: "call_and_eval",
        unfinished_only: true,
        max_credits: 5,
      },
    }),
  ).toBe("usd_1");
});

it("adds no header to a request without a limit", async () => {
  expect(
    await unitOf({
      url: POLICY,
      method: "put",
      data: { max_run_credits: null },
    }),
  ).toBeFalsy();
  expect(await unitOf({ url: POLICY, method: "get" })).toBeFalsy();
});

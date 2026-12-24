// A file that does not load says why, in the server's words. These tests go
// through the app's real axios client; only the network is a stand-in.
import { AxiosError } from "axios";
import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import axios from "src/utils/axios";

import { hubGetBlob, hubGetText } from "../api/client";
import FileViewer from "../components/FileViewer";

const URL = "/omega-hub/v1/review/submissions/1/files/shot.png";
const bytes = (text) => new TextEncoder().encode(text).buffer;
const network = axios.defaults.adapter;
let answer;

// What the browser hands axios: text for a text request, bytes for bytes.
beforeEach(() => {
  axios.defaults.adapter = async (config) => {
    const data =
      config.responseType === "text" ? answer.text : bytes(answer.text);
    const response = {
      data,
      status: answer.status,
      headers: { "content-type": answer.type },
      config,
    };
    if (answer.status < 400) return response;
    throw new AxiosError("failed", "ERR", config, {}, response);
  };
});
afterEach(() => {
  axios.defaults.adapter = network;
});

describe("a file that does not load", () => {
  const gone = JSON.stringify({
    error: {
      code: "OMEGA_HUB_GONE",
      message: "The files of this version are gone.",
      fix: "Ask for a new upload.",
    },
  });

  it.each([
    ["picture", hubGetBlob],
    ["text file", hubGetText],
  ])("a %s keeps the server's reason", async (_, get) => {
    answer = { status: 410, type: "application/json", text: gone };
    await expect(get(URL)).rejects.toMatchObject({
      status: 410,
      code: "OMEGA_HUB_GONE",
      message: "The files of this version are gone.",
      fix: "Ask for a new upload.",
    });
  });

  it.each([
    ["picture", hubGetBlob],
    ["text file", hubGetText],
  ])("a %s with an answer that is not JSON says the number", async (_, get) => {
    answer = { status: 502, type: "text/html", text: "<h1>Bad gateway</h1>" };
    await expect(get(URL)).rejects.toMatchObject({
      status: 502,
      message: "Request failed (502)",
    });
  });
});

describe("a file that loads", () => {
  it("a picture arrives as its own bytes and type", async () => {
    answer = { status: 200, type: "image/png", text: "png" };
    const picture = await hubGetBlob(URL);
    expect(picture).toBeInstanceOf(Blob);
    expect(picture.type).toBe("image/png");
    expect(picture.size).toBe(3);
  });

  it("a text file that holds JSON stays text", async () => {
    answer = { status: 200, type: "text/plain", text: '{"a": 1}' };
    expect(await hubGetText(URL)).toBe('{"a": 1}');
  });
});

describe("a picture that does not show", () => {
  it.each([
    ["blob:shot", /does not open as one/],
    ["https://example.com/shot.png", /This picture did not load\./],
  ])("from %s says only what is known", (url, words) => {
    render(<FileViewer path="shot.png" imageUrl={url} />);
    fireEvent.error(screen.getByRole("img"));
    expect(screen.getByText(words)).toBeInTheDocument();
  });
});

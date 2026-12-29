# OpenRouter / google/gemini-* shape fixtures

These files are RECORDED-SHAPE fixtures, not live captures. They are written to
match the documented shape of OpenRouter's OpenAI-compatible chat completions
for a `google/gemini-2.5-flash` call served by the upstream provider "Google":
`provider`, `usage.cost`, `usage.cost_details`, `prompt_tokens_details.cached_tokens`,
`completion_tokens_details.reasoning_tokens`, and `reasoning_details` on the
message. All ids, keys and numbers are synthetic.

- `chat_request.json`: the caller's chat request (tools, a prior tool-call turn with Gemini reasoning details).
- `chat_response.json`: a non-streaming response.
- `stream_response.sse`: a streaming response (reasoning delta, text deltas, final usage chunk, `[DONE]`).

They are replayed by `openrouter_gemini_fixture_test.go` against an
`httptest.Server`; no real network call is made. Live proofs against the real
OpenRouter account replace these once a key exists: capture there, redact, and
add the capture next to these files with a `live_` prefix.

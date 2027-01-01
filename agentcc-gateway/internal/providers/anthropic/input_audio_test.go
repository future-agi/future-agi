package anthropic

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"slices"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

const audioPart = `{"type":"input_audio","input_audio":{"data":"UklGRg==","format":"wav"}}`

// checkAudioRefusal checks that err is the refusal of an input_audio part, which names no
// provider and is marked as made before anything was sent.
func checkAudioRefusal(t *testing.T, err error) {
	t.Helper()
	var refusal *models.APIError
	if !errors.As(err, &refusal) {
		t.Fatalf("error = %v, want a refusal", err)
	}
	if refusal.Status != http.StatusBadRequest || refusal.Code != "unsupported_content" || refusal.Type != models.ErrTypeInvalidRequest {
		t.Errorf("refusal = %d %q %q, want 400 unsupported_content", refusal.Status, refusal.Type, refusal.Code)
	}
	const want = "input_audio content parts are not supported by this provider"
	if refusal.Message != want {
		t.Errorf("message = %q, want %q", refusal.Message, want)
	}
	if !models.NotSent(err) {
		t.Error("the refusal is not marked as not sent, so it would count against the provider's health")
	}
}

// checkAudioIsRefused sends messages in each form that an attempt has, streamed and not.
func checkAudioIsRefused(t *testing.T, p *Provider, model, messages string) {
	t.Helper()
	for _, asBefore := range []bool{false, true} {
		req := fileIDRequest(t, model, messages)
		req.AsBefore = asBefore
		_, err := p.ChatCompletion(context.Background(), req)
		checkAudioRefusal(t, err)

		req = fileIDRequest(t, model, messages)
		req.AsBefore = asBefore
		req.Stream = true
		chunks, errs := p.StreamChatCompletion(context.Background(), req)
		for range chunks {
			t.Error("the stream has a chunk")
		}
		checkAudioRefusal(t, <-errs)
	}
}

// Anthropic takes no audio. The request is refused before anything is sent, wherever the
// part stands in it and whatever the part holds.
func TestInputAudioIsRefused(t *testing.T) {
	var sent atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		sent.Add(1)
		w.WriteHeader(http.StatusTeapot)
	}))
	defer upstream.Close()
	p := newTestProvider(t, upstream.URL)
	defer p.Close()

	const ask = `{"role":"user","content":"listen"}`
	const calls = `"tool_calls":[{"id":"call_1","type":"function","function":{"name":"record","arguments":"{}"}}]`
	for _, place := range []struct{ name, before, after string }{
		{"a user message", `{"role":"user","content":`, `}`},
		{"the leading system message", `{"role":"system","content":`, `},` + ask},
		{"the leading developer message", `{"role":"developer","content":`, `},` + ask},
		{"a later system message", ask + `,{"role":"system","content":`, `}`},
		{"a later developer message", ask + `,{"role":"developer","content":`, `}`},
		{"an assistant message", ask + `,{"role":"assistant","content":`, `},` + ask},
		{"an assistant message with a call", ask + `,{"role":"assistant",` + calls + `,"content":`, `},{"role":"tool","tool_call_id":"call_1","content":"done"}`},
	} {
		for _, content := range []struct{ name, parts string }{
			{"alone", audioPart},
			{"after a text", `{"type":"text","text":"here"},` + audioPart},
			{"before a text", audioPart + `,{"type":"text","text":"here"}`},
			{"beside a picture", `{"type":"image_url","image_url":{"url":"https://example.com/a.png"}},` + audioPart},
			{"beside a part that cannot be read", `{"type":"image_url","image_url":"https://example.com/a.png"},` + audioPart},
			{"without data", `{"type":"input_audio","input_audio":{"data":"","format":"wav"}}`},
			{"null", `{"type":"input_audio","input_audio":null}`},
			{"null, beside a text", `{"type":"text","text":"here"},{"type":"input_audio","input_audio":null}`},
			{"missing", `{"type":"input_audio"}`},
			{"a string", `{"type":"input_audio","input_audio":"UklGRg=="}`},
		} {
			t.Run(place.name+", "+content.name, func(t *testing.T) {
				checkAudioIsRefused(t, p, "claude-sonnet-4-5", place.before+`[`+content.parts+`]`+place.after)
			})
		}
	}
	if n := sent.Load(); n != 0 {
		t.Errorf("%d requests were sent, want none", n)
	}
}

// MiniMax gets the same form as Anthropic: the refusal does not name another provider.
func TestInputAudioToMiniMaxIsRefused(t *testing.T) {
	var sent atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		sent.Add(1)
		w.WriteHeader(http.StatusTeapot)
	}))
	defer upstream.Close()
	p, err := New("minimax", config.ProviderConfig{Type: "minimax", BaseURL: upstream.URL, APIKey: "test-api-key", MaxConcurrent: 10, ConnPoolSize: 5})
	if err != nil {
		t.Fatal(err)
	}
	defer p.Close()

	checkAudioIsRefused(t, p, "MiniMax-M2", `{"role":"user","content":[`+audioPart+`]}`)
	checkAudioIsRefused(t, p, "MiniMax-M2", `{"role":"user","content":[{"type":"text","text":"here"},`+audioPart+`]}`)
	if n := sent.Load(); n != 0 {
		t.Errorf("%d requests were sent, want none", n)
	}
}

// Only a part of a content array is refused. A text that quotes such a part is a text.
// Content that is one bare object has no parts, and goes out as it came, as before.
func TestInputAudioOutsideAContentArrayIsNotRefused(t *testing.T) {
	const quoted = `"{\"type\":\"input_audio\",\"input_audio\":null}"`
	const asText = `[{"type":"text","text":` + quoted + `}]`
	for _, tc := range []struct{ name, content, want string }{
		{"quoted in a string", quoted, asText},
		{"quoted in a text part", asText, asText},
		{"a bare object", audioPart, audioPart},
	} {
		t.Run(tc.name, func(t *testing.T) {
			for _, asBefore := range []bool{false, true} {
				req := fileIDRequest(t, "claude-sonnet-4-5", `{"role":"user","content":`+tc.content+`}`)
				req.AsBefore = asBefore
				ar, err := translateRequest(req)
				if err != nil {
					t.Fatalf("as before = %t: %v", asBefore, err)
				}
				if len(ar.Messages) != 1 || string(ar.Messages[0].Content) != tc.want {
					t.Errorf("as before = %t: messages = %+v, want one with %s", asBefore, ar.Messages, tc.want)
				}
			}
		})
	}
}

// Audio in the result of a tool is no reason to refuse the request, in either form of an
// attempt: it stays behind, as before, and the answer names it.
func TestInputAudioInAToolResultIsLeftOut(t *testing.T) {
	p := newTestProvider(t, "http://127.0.0.1")
	defer p.Close()

	const ask = `{"role":"user","content":"listen"},`
	const call = ask + `{"role":"assistant","tool_calls":[{"id":"call_1","type":"function","function":{"name":"record","arguments":"{}"}}]},`
	const legacyCall = ask + `{"role":"assistant","function_call":{"name":"record","arguments":"{}"}},`
	for _, tc := range []struct{ name, messages, want string }{
		{"beside a text", call + `{"role":"tool","tool_call_id":"call_1","content":[{"type":"text","text":"done"},` + audioPart + `]}`, `[{"type":"tool_result","tool_use_id":"call_1","content":[{"type":"text","text":"done"}]}]`},
		{"alone", call + `{"role":"tool","tool_call_id":"call_1","content":[` + audioPart + `]}`, `[{"type":"tool_result","tool_use_id":"call_1"}]`},
		{"null", call + `{"role":"tool","tool_call_id":"call_1","content":[{"type":"text","text":"done"},{"type":"input_audio","input_audio":null}]}`, `[{"type":"tool_result","tool_use_id":"call_1","content":[{"type":"text","text":"done"}]}]`},
		{"in a function message", legacyCall + `{"role":"function","name":"record","content":[{"type":"text","text":"done"},` + audioPart + `]}`, `[{"type":"tool_result","tool_use_id":"call_legacy_1","content":[{"type":"text","text":"done"}]}]`},
	} {
		for _, asBefore := range []bool{false, true} {
			name := tc.name
			if asBefore {
				name += ", as before"
			}
			t.Run(name, func(t *testing.T) {
				req := fileIDRequest(t, "claude-sonnet-4-5", tc.messages)
				req.AsBefore = asBefore
				ar, err := p.translateRequest(req)
				if err != nil {
					t.Fatal(err)
				}
				if len(ar.Messages) != 3 || string(ar.Messages[2].Content) != tc.want {
					t.Errorf("messages = %+v, want the last one with %s", ar.Messages, tc.want)
				}
				if _, drops := p.ChatRouteDrops(req); !slices.Equal(drops, []string{"input_audio"}) {
					t.Errorf("named %q, want input_audio", drops)
				}
			})
		}
	}
}

// An OpenAI file id beside audio in a tool result is still refused.
func TestOpaqueFileIDBesideAudioInAToolResultIsRefused(t *testing.T) {
	const messages = `{"role":"user","content":"listen"},{"role":"assistant","tool_calls":[{"id":"call_1","type":"function","function":{"name":"record","arguments":"{}"}}]},{"role":"tool","tool_call_id":"call_1","content":[` + audioPart + `,{"type":"file","file":{"file_id":"file-abc"}}]}`
	for _, asBefore := range []bool{false, true} {
		req := fileIDRequest(t, "claude-sonnet-4-5", messages)
		req.AsBefore = asBefore
		_, err := translateRequest(req)
		checkFileIDRefusal(t, "file-abc", err)
	}
}

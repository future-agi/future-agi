package anthropic

import (
	"context"
	"crypto/tls"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestMiniMaxTranslateRequest_PlainTextAndEmptyAssistantThinking(t *testing.T) {
	p := &Provider{minimax: true}

	t.Run("plain text assistant turn with thinking_blocks and no tool_calls", func(t *testing.T) {
		var req models.ChatCompletionRequest
		raw := `{
			"model": "MiniMax-M3.1-Flash",
			"messages": [
				{"role": "user", "content": "Solve 2+2"},
				{
					"role": "assistant",
					"content": "The answer is 4.",
					"thinking_blocks": [{"type": "thinking", "thinking": "Add 2 and 2", "signature": "sig-1"}]
				},
				{"role": "user", "content": "And 3+3?"}
			]
		}`
		if err := json.Unmarshal([]byte(raw), &req); err != nil {
			t.Fatal(err)
		}
		ar, err := p.translateRequest(&req)
		if err != nil {
			t.Fatalf("translateRequest failed: %v", err)
		}
		if len(ar.Messages) != 3 {
			t.Fatalf("len(ar.Messages) = %d, want 3", len(ar.Messages))
		}
		var blocks []map[string]any
		if err := json.Unmarshal(ar.Messages[1].Content, &blocks); err != nil {
			t.Fatalf("assistant content is not JSON array: %v (%s)", err, string(ar.Messages[1].Content))
		}
		if len(blocks) != 2 {
			t.Fatalf("len(blocks) = %d, want 2: %v", len(blocks), blocks)
		}
		if blocks[0]["type"] != "thinking" || blocks[0]["thinking"] != "Add 2 and 2" || blocks[0]["signature"] != "sig-1" {
			t.Errorf("unexpected thinking block: %v", blocks[0])
		}
		if blocks[1]["type"] != "text" || blocks[1]["text"] != "The answer is 4." {
			t.Errorf("unexpected text block: %v", blocks[1])
		}
	})

	t.Run("plain text assistant turn with reasoning_content and no tool_calls", func(t *testing.T) {
		var req models.ChatCompletionRequest
		raw := `{
			"model": "MiniMax-M3.1-Flash",
			"messages": [
				{"role": "user", "content": "Hello"},
				{"role": "assistant", "content": "Hi there!", "reasoning_content": "Greet the user"},
				{"role": "user", "content": "Next"}
			]
		}`
		if err := json.Unmarshal([]byte(raw), &req); err != nil {
			t.Fatal(err)
		}
		ar, err := p.translateRequest(&req)
		if err != nil {
			t.Fatalf("translateRequest failed: %v", err)
		}
		var blocks []map[string]any
		if err := json.Unmarshal(ar.Messages[1].Content, &blocks); err != nil {
			t.Fatalf("assistant content is not JSON array: %v (%s)", err, string(ar.Messages[1].Content))
		}
		if len(blocks) != 2 {
			t.Fatalf("len(blocks) = %d, want 2: %v", len(blocks), blocks)
		}
		if blocks[0]["type"] != "thinking" || blocks[0]["thinking"] != "Greet the user" {
			t.Errorf("unexpected thinking block: %v", blocks[0])
		}
		if blocks[1]["type"] != "text" || blocks[1]["text"] != "Hi there!" {
			t.Errorf("unexpected text block: %v", blocks[1])
		}
	})

	t.Run("null or empty assistant content with reasoning_content", func(t *testing.T) {
		for _, contentLiteral := range []string{`null`, `""`} {
			var req models.ChatCompletionRequest
			raw := `{
				"model": "MiniMax-M3.1-Flash",
				"messages": [
					{"role": "user", "content": "Check"},
					{"role": "assistant", "content": ` + contentLiteral + `, "reasoning_content": "Silent step"},
					{"role": "user", "content": "Continue"}
				]
			}`
			if err := json.Unmarshal([]byte(raw), &req); err != nil {
				t.Fatal(err)
			}
			ar, err := p.translateRequest(&req)
			if err != nil {
				t.Fatalf("content=%s: translateRequest failed: %v", contentLiteral, err)
			}
			var blocks []map[string]any
			if err := json.Unmarshal(ar.Messages[1].Content, &blocks); err != nil {
				t.Fatalf("content=%s: assistant content is not JSON array: %v (%s)", contentLiteral, err, string(ar.Messages[1].Content))
			}
			if len(blocks) != 1 || blocks[0]["type"] != "thinking" || blocks[0]["thinking"] != "Silent step" {
				t.Errorf("content=%s: unexpected blocks: %v", contentLiteral, blocks)
			}
		}
	})
}

// The thinking of an assistant message stands at its start, also when messages before it
// were joined or went to the system text.
func TestMiniMaxThinkingStaysWithItsMessage(t *testing.T) {
	const (
		ask    = `{"role":"user","content":"ask"}`
		calls  = `"tool_calls":[{"id":"a","type":"function","function":{"name":"f","arguments":"{}"}},{"id":"b","type":"function","function":{"name":"f","arguments":"{}"}}]`
		first  = `{"role":"assistant","reasoning_content":"one",` + calls + `}`
		second = `{"role":"assistant","thinking_blocks":[{"type":"thinking","thinking":"two","signature":"s"}],` + calls + `}`
		third  = `{"role":"assistant","reasoning_content":"three","content":"done"}`
		tools  = `{"role":"tool","tool_call_id":"a","content":"1"},{"role":"tool","tool_call_id":"b","content":"2"}`
	)
	for name, c := range map[string]struct{ messages, want string }{
		"one result":                {ask + `,` + first + `,{"role":"tool","tool_call_id":"a","content":"1"},` + third + `,` + ask, "user, assistant one, user, assistant three, user"},
		"several results":           {ask + `,` + first + `,` + tools + `,` + third + `,` + ask, "user, assistant one, user, assistant three, user"},
		"nothing after the answer":  {ask + `,` + first + `,` + tools + `,` + third, "user, assistant one, user, assistant three"},
		"several tool turns":        {ask + `,` + first + `,` + tools + `,` + second + `,` + tools + `,` + third + `,` + ask, "user, assistant one, user, assistant two, user, assistant three, user"},
		"users in a row":            {ask + `,` + ask + `,` + ask + `,` + third + `,` + ask, "user, assistant three, user"},
		"developer at the start":    {`{"role":"developer","content":"be brief"},` + ask + `,` + third + `,` + ask, "user, assistant three, user"},
		"developer in the middle":   {ask + `,` + first + `,` + tools + `,{"role":"developer","content":"be brief"},` + third + `,` + ask, "user, assistant one, user, assistant three, user"},
		"content that is no list":   {ask + `,{"role":"user","content":{"a":1}},` + ask + `,` + ask + `,` + third + `,` + ask, "user, user, user, assistant three, user"},
		"legacy function messages":  {ask + `,{"role":"assistant","reasoning_content":"one","function_call":{"name":"f","arguments":"{}"}},{"role":"function","name":"f","content":"1"},` + ask + `,` + third + `,` + ask, "user, assistant one, user, assistant three, user"},
		"an answer without content": {ask + `,` + ask + `,{"role":"assistant","content":null},{"role":"assistant","reasoning_content":"one","content":""},` + ask, "user, assistant, assistant one, user"},
		"no thinking blocks":        {ask + `,{"role":"assistant","thinking_blocks":null,"reasoning_content":"one","content":"x"},{"role":"assistant","thinking_blocks":[],"reasoning_content":"two","content":"x"}`, "user, assistant one, assistant two"},
	} {
		t.Run(name, func(t *testing.T) {
			var req models.ChatCompletionRequest
			if err := json.Unmarshal([]byte(`{"model":"MiniMax-M3","messages":[`+c.messages+`]}`), &req); err != nil {
				t.Fatal(err)
			}
			ar, err := (&Provider{minimax: true}).translateRequest(&req)
			if err != nil {
				t.Fatal(err)
			}
			var got []string
			for _, m := range ar.Messages {
				var blocks []anthropicContentBlock
				_ = json.Unmarshal(m.Content, &blocks)
				for i, block := range blocks {
					if block.Type != "thinking" {
						continue
					}
					if i > 0 {
						t.Errorf("thinking %q is not at the start of its message", block.Thinking)
					}
					m.Role += " " + block.Thinking
				}
				got = append(got, m.Role)
			}
			if got := strings.Join(got, ", "); got != c.want {
				t.Errorf("got  %s\nwant %s", got, c.want)
			}
		})
	}
}

// MiniMax shares Anthropic's API and not its refusals: it gets the tool as it was sent, also
// through an organization's own entry, which says what it is by its address only. Another
// entry's refusal has the entry's name.
func TestMiniMaxGetsACustomTool(t *testing.T) {
	const tool = `{"type":"custom","custom":{"name":"run_code"}}`
	for name, tc := range map[string]struct {
		cfg     config.ProviderConfig
		refused bool
	}{
		"an entry of type minimax":  {config.ProviderConfig{Type: "minimax", BaseURL: "https://proxy.example.com"}, false},
		"its address":               {config.ProviderConfig{BaseURL: "https://api.minimax.io/anthropic"}, false},
		"its address in China":      {config.ProviderConfig{BaseURL: "https://api.minimaxi.com/anthropic"}, false},
		"a name that looks like it": {config.ProviderConfig{BaseURL: "https://api.minimax.io.example.com"}, true},
		"Anthropic":                 {config.ProviderConfig{BaseURL: "https://api.anthropic.com"}, true},
	} {
		t.Run(name, func(t *testing.T) {
			var sent string
			upstream := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				body, _ := io.ReadAll(r.Body)
				sent = string(body)
				_, _ = io.WriteString(w, `{"id":"m","type":"message","role":"assistant","model":"m","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":1,"output_tokens":1}}`)
			}))
			defer upstream.Close()
			cfg := tc.cfg
			cfg.APIKey = "synthetic-key"
			cfg.DialContext = func(ctx context.Context, network, _ string) (net.Conn, error) {
				return new(net.Dialer).DialContext(ctx, network, upstream.Listener.Addr().String())
			}
			provider, err := New("my-entry_org_7", cfg) // an organization's own instance
			if err != nil {
				t.Fatal(err)
			}
			defer func() { _ = provider.Close() }()
			provider.httpClient.Transport.(interface{ Unwrap() http.RoundTripper }).Unwrap().(*http.Transport).TLSClientConfig = &tls.Config{InsecureSkipVerify: true} //nolint:gosec // the stand-in's own certificate
			req := &models.ChatCompletionRequest{}
			if err := json.Unmarshal([]byte(`{"model":"MiniMax-M2","messages":[{"role":"user","content":"go"}],"tools":[`+tool+`]}`), req); err != nil {
				t.Fatal(err)
			}
			_, err = provider.ChatCompletion(context.Background(), req)
			if tc.refused {
				if err == nil || sent != "" || !strings.Contains(err.Error(), "my-entry has no custom tools") {
					t.Errorf("%v, sent %s; want the refusal of my-entry", err, sent)
				}
			} else if err != nil || !strings.Contains(sent, tool) {
				t.Errorf("%v, sent %s; want the tool as it was written", err, sent)
			}
		})
	}
}

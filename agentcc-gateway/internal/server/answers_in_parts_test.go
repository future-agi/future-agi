package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	openaiprov "github.com/futureagi/agentcc-gateway/internal/providers/openai"
)

// An answer with reasoning from Mistral, whose content is a list of parts, reaches each
// kind of client whole, streamed or not, and its reasoning goes back in Mistral's form.
func TestAnAnswerInPartsReachesEveryClient(t *testing.T) {
	const (
		whole = `{"id":"c","object":"chat.completion","model":"m","choices":[{"index":0,"message":{"role":"assistant","content":[{"type":"thinking","thinking":[{"type":"text","text":"Let me think."}]},{"type":"text","text":"It is 391."}]},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`
		piece = `data: {"id":"c","object":"chat.completion.chunk","model":"m","choices":[{"index":0,"delta":{"role":"assistant","content":CONTENT},"finish_reason":END}]}` + "\n\n"
	)
	stream := ""
	for _, p := range [][2]string{{`[{"type":"thinking","thinking":[{"type":"text","text":"Let me "}]}]`, "null"}, {`[{"type":"thinking","thinking":[{"type":"text","text":"think."}],"closed":true},{"type":"text","text":"It is"}]`, "null"}, {`" 391."`, `"stop"`}} {
		stream += strings.NewReplacer("CONTENT", p[0], "END", p[1]).Replace(piece)
	}
	stream += "data: [DONE]\n\n"
	var sent string
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		if sent = string(raw); strings.Contains(sent, `"stream":true`) {
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = io.WriteString(w, stream)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, whole)
	}))
	t.Cleanup(upstream.Close)
	p, err := openaiprov.New("mistral", config.ProviderConfig{BaseURL: upstream.URL, APIKey: "test-key", Type: "mistral"})
	if err != nil {
		t.Fatal(err)
	}
	srv, _ := newCachedResponsesBridgeServer(t)
	srv.registry.RegisterProvider(p.ID(), p, []string{"thinker"})
	ask := func(path, body string) string {
		req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("anthropic-version", "2023-06-01")
		req.Header.Set("Authorization", "Bearer "+cachedBridgeKey)
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		if w.Code != http.StatusOK {
			t.Fatalf("%s: status %d: %s", path, w.Code, w.Body)
		}
		return w.Body.String()
	}
	const chat, messages, contents = `{"model":"thinker","reasoning_effort":"high","messages":[{"role":"user","content":"17 * 23?"}]`, `{"model":"thinker","max_tokens":99,"messages":[{"role":"user","content":"17 * 23?"}]`, `{"contents":[{"role":"user","parts":[{"text":"17 * 23?"}]}]}`
	for _, tc := range []struct {
		name, path, body string
		want             []string
	}{
		{"chat, as it came", "/v1/chat/completions", chat + `}`, []string{`"content":[{"type":"thinking"`, `{"type":"text","text":"It is 391."}`}},
		{"chat stream", "/v1/chat/completions", chat + `,"stream":true}`, []string{`"reasoning_content":"Let me "`, `"reasoning_content":"think."`, `"content":"It is"`, `"content":" 391."`}},
		{"Messages", "/v1/messages", messages + `}`, []string{`"text":"It is 391."`}},
		{"Messages stream", "/v1/messages", messages + `,"stream":true}`, []string{`"text":"It is"`, `"text":" 391."`}},
		{"Gemini", "/v1beta/models/thinker:generateContent", contents, []string{`"text":"It is 391."`}},
		{"Gemini stream", "/v1beta/models/thinker:streamGenerateContent?alt=sse", contents, []string{`"text":"It is"`, `"text":" 391."`}},
	} {
		got := ask(tc.path, tc.body)
		for _, want := range tc.want {
			if !strings.Contains(got, want) {
				t.Errorf("%s: no %s in %s", tc.name, want, got)
			}
		}
	}

	// The cache is shared: a chat client's answer, in Mistral's form, can go to the others.
	for _, tc := range [][3]string{
		{"/v1/messages", `{"model":"thinker","max_tokens":7,"messages":[{"role":"user","content":"cached?"}]}`, `"max_tokens":7`},
		{"/v1beta/models/thinker:generateContent", `{"contents":[{"role":"user","parts":[{"text":"cached?"}]}],"generationConfig":{"maxOutputTokens":8}}`, `"max_tokens":8`},
	} {
		ask("/v1/chat/completions", `{"model":"thinker",`+tc[2]+`,"messages":[{"role":"user","content":"cached?"}]}`)
		sent = ""
		if got := ask(tc[0], tc[1]); sent != "" || !strings.Contains(got, `"text":"It is 391."`) {
			t.Errorf("%s: from the cache (sent %q): %s", tc[0], sent, got)
		}
	}

	const history = `"messages":[{"role":"user","content":"17 * 23?"},{"role":"assistant","content":"It is 391.","reasoning_content":"Let me think."},{"role":"user","content":"And times 3?"}]`
	ask("/v1/chat/completions", `{"model":"thinker","reasoning_effort":"high",`+history+`}`)
	if want := `{"role":"assistant","content":[{"thinking":[{"text":"Let me think.","type":"text"}],"type":"thinking"},{"text":"It is 391.","type":"text"}]}`; !strings.Contains(sent, want) {
		t.Errorf("sent %s\nwant %s", sent, want)
	}
	ask("/v1/chat/completions", `{"model":"thinker",`+history+`}`)
	if !strings.Contains(sent, `"type":"thinking"`) { // some models always reason
		t.Errorf("nothing said about reasoning: sent %s", sent)
	}
	ask("/v1/chat/completions", `{"model":"thinker","reasoning_effort":"none",`+history+`}`)
	if want := `{"role":"assistant","content":"It is 391."}`; !strings.Contains(sent, want) {
		t.Errorf("without reasoning: sent %s\nwant %s", sent, want)
	}
}

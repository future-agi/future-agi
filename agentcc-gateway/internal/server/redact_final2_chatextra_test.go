package server

// A chat completion relays the upstream's top-level fields the gateway's
// struct does not name (Extra passthrough), in the non-stream body and in
// every stream chunk. An upstream that answers 200 can still carry an error
// object or error text there, and that text can echo the URL it was called
// with, credential and all. The credential must not reach the client; every
// other byte (status, ids, choices, the model's own content, the provider's
// other extra fields such as citations) stays exactly as it was.

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// cxSecrets are the synthetic credentials the upstream echoes.
var cxSecrets = []string{
	"SYNTHCXKEY1", "SYNTHCXSIG2", "SYNTHCXAPI3", "SYNTHCXTOK4",
	"SYNTHCXPW5", "SYNTHCXUSR6", "SYNTHCXBAD7", "SYNTHCXESC8",
	"SYNTHCXLAST9", "SYNTHCXDET10", "SYNTHCXMSG11",
}

// cxErrorObject is an upstream error object carrying every credential form.
const cxErrorObject = `{"message":"upstream failed calling https://provider.invalid/x?key=SYNTHCXKEY1&sig=SYNTHCXSIG2",` +
	`"type":"upstream_error","code":502,` +
	`"metadata":{"raw":"https://u:SYNTHCXPW5@provider.invalid/","other":"https://SYNTHCXUSR6@provider.invalid/v1",` +
	`"list":["https://provider.invalid/a?api_key=SYNTHCXAPI3","https://provider.invalid/b?access_token=SYNTHCXTOK4"],` +
	`"bad":"https://provider.invalid/c?key=SYNTHCXBAD7%zz","esc":"https:\/\/provider.invalid\/d?key=SYNTHCXESC8"}}`

// cxCitations is a provider's own extra field; it is relayed byte for byte.
const cxCitations = `["https://provider.invalid/doc?page=2","https://provider.invalid/ref#x"]`

func cxGateway(t *testing.T, handler http.HandlerFunc) *Server {
	t.Helper()
	up := httptest.NewServer(handler)
	t.Cleanup(up.Close)
	return r7RotServer(t, up.URL, 0, nil)
}

func cxAssertNoSecret(t *testing.T, body string) {
	t.Helper()
	for _, s := range cxSecrets {
		if strings.Contains(body, s) {
			t.Errorf("credential %s reached the client: %s", s, body)
		}
	}
}

// cxRedactedJSON is v with each JSON string redacted by the shared rule.
func cxRedactedJSON(t *testing.T, raw string) any {
	t.Helper()
	var v any
	if err := json.Unmarshal([]byte(raw), &v); err != nil {
		t.Fatal(err)
	}
	var walk func(any) any
	walk = func(v any) any {
		switch x := v.(type) {
		case string:
			return models.RedactCredentials(x)
		case []any:
			for i := range x {
				x[i] = walk(x[i])
			}
		case map[string]any:
			for k := range x {
				x[k] = walk(x[k])
			}
		}
		return v
	}
	return walk(v)
}

func cxSameJSON(t *testing.T, what string, got json.RawMessage, want any) {
	t.Helper()
	var g any
	if err := json.Unmarshal(got, &g); err != nil {
		t.Fatalf("%s: %v", what, err)
	}
	gb, _ := json.Marshal(g)
	wb, _ := json.Marshal(want)
	if string(gb) != string(wb) {
		t.Errorf("%s:\n got %s\nwant %s", what, gb, wb)
	}
}

func TestRedactFinal2ChatExtraNonStream(t *testing.T) {
	upstreamBody := `{"id":"chatcmpl-cx1","object":"chat.completion","created":1700000000,"model":"gpt-4o",` +
		`"choices":[{"index":0,"message":{"role":"assistant","content":"see https://provider.invalid/doc?page=2"},"finish_reason":"stop"}],` +
		`"citations":` + cxCitations + `,` +
		`"error":` + cxErrorObject + `,` +
		`"last_error":"retry of https://provider.invalid/r?key=SYNTHCXLAST9 failed",` +
		`"detail":{"note":"https://u:SYNTHCXDET10@provider.invalid/"},` +
		`"message":"see https://provider.invalid/m?sig=SYNTHCXMSG11",` +
		`"error_count":3}`
	srv := cxGateway(t, func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "application/json")
		io.WriteString(w, upstreamBody)
	})
	w := r7RotDo(srv, http.MethodPost, "/v1/chat/completions",
		`{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}`, r7RotInternal)
	if w.Code != http.StatusOK {
		t.Fatalf("status %d: %s", w.Code, w.Body.String())
	}
	body := w.Body.String()
	cxAssertNoSecret(t, body)

	var got map[string]json.RawMessage
	if err := json.Unmarshal(w.Body.Bytes(), &got); err != nil {
		t.Fatalf("body is not JSON: %v: %s", err, body)
	}
	// Controls: ids, choices, content and non-error extras are untouched.
	if string(got["id"]) != `"chatcmpl-cx1"` || string(got["object"]) != `"chat.completion"` {
		t.Errorf("id/object changed: %s %s", got["id"], got["object"])
	}
	if string(got["citations"]) != cxCitations {
		t.Errorf("citations changed: %s", got["citations"])
	}
	if string(got["error_count"]) != `3` {
		t.Errorf("error_count changed: %s", got["error_count"])
	}
	var choices []struct {
		Message struct {
			Content string `json:"content"`
		} `json:"message"`
		FinishReason string `json:"finish_reason"`
	}
	if err := json.Unmarshal(got["choices"], &choices); err != nil || len(choices) != 1 ||
		choices[0].Message.Content != "see https://provider.invalid/doc?page=2" || choices[0].FinishReason != "stop" {
		t.Errorf("choices changed: %s", got["choices"])
	}
	// The error-like extras are the upstream's, with only credentials gone.
	cxSameJSON(t, "error", got["error"], cxRedactedJSON(t, cxErrorObject))
	cxSameJSON(t, "last_error", got["last_error"], "retry of "+models.RedactCredentials("https://provider.invalid/r?key=SYNTHCXLAST9")+" failed")
	cxSameJSON(t, "detail", got["detail"], cxRedactedJSON(t, `{"note":"https://u:SYNTHCXDET10@provider.invalid/"}`))
	cxSameJSON(t, "message", got["message"], models.RedactCredentials("see https://provider.invalid/m?sig=SYNTHCXMSG11"))
	var errObj map[string]any
	_ = json.Unmarshal(got["error"], &errObj)
	if errObj["type"] != "upstream_error" || errObj["code"] != float64(502) {
		t.Errorf("error type/code changed: %s", got["error"])
	}
}

// A clean non-stream answer with extras is relayed exactly as before.
func TestRedactFinal2ChatExtraNonStreamControl(t *testing.T) {
	upstreamBody := `{"id":"chatcmpl-cx2","object":"chat.completion","created":1700000000,"model":"gpt-4o",` +
		`"choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],` +
		`"citations":` + cxCitations + `,"error":{"message":"see https://provider.invalid/status","code":"x"}}`
	srv := cxGateway(t, func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "application/json")
		io.WriteString(w, upstreamBody)
	})
	w := r7RotDo(srv, http.MethodPost, "/v1/chat/completions",
		`{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}`, r7RotInternal)
	if w.Code != http.StatusOK {
		t.Fatalf("status %d: %s", w.Code, w.Body.String())
	}
	var got map[string]json.RawMessage
	if err := json.Unmarshal(w.Body.Bytes(), &got); err != nil {
		t.Fatal(err)
	}
	if string(got["citations"]) != cxCitations {
		t.Errorf("citations changed: %s", got["citations"])
	}
	if string(got["error"]) != `{"message":"see https://provider.invalid/status","code":"x"}` {
		t.Errorf("credential-free error changed: %s", got["error"])
	}
}

func TestRedactFinal2ChatExtraStream(t *testing.T) {
	chunks := []string{
		`{"id":"chatcmpl-cx3","object":"chat.completion.chunk","created":1700000000,"model":"gpt-4o","choices":[{"index":0,"delta":{"role":"assistant","content":"hel"}}],"citations":` + cxCitations + `}`,
		`{"id":"chatcmpl-cx3","object":"chat.completion.chunk","created":1700000000,"model":"gpt-4o","choices":[{"index":0,"delta":{"content":"lo"}}],"error":"backend https://u:SYNTHCXPW5@provider.invalid/v1?key=SYNTHCXKEY1 failed"}`,
		`{"id":"chatcmpl-cx3","object":"chat.completion.chunk","created":1700000000,"model":"gpt-4o","choices":[{"index":0,"delta":{"content":"!"}}],"error":{"message":["https://provider.invalid/v1?api_key=SYNTHCXAPI3","https://SYNTHCXUSR6@provider.invalid/"]},"last_error":"https://provider.invalid/z?access_token=SYNTHCXTOK4"}`,
		`{"id":"chatcmpl-cx3","object":"chat.completion.chunk","created":1700000000,"model":"gpt-4o","choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"detail":"https://provider.invalid/q?sig=SYNTHCXSIG2%zz"}`,
	}
	srv := cxGateway(t, func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "text/event-stream")
		for _, c := range chunks {
			io.WriteString(w, "data: "+c+"\n\n")
		}
		io.WriteString(w, "data: [DONE]\n\n")
	})
	w := r7RotDo(srv, http.MethodPost, "/v1/chat/completions",
		`{"model":"gpt-4o","stream":true,"messages":[{"role":"user","content":"hi"}]}`, r7RotInternal)
	if w.Code != http.StatusOK {
		t.Fatalf("status %d: %s", w.Code, w.Body.String())
	}
	body := w.Body.String()
	cxAssertNoSecret(t, body)

	var content strings.Builder
	sawCitations, sawErr, sawObj, sawDetail := false, false, false, false
	for _, line := range strings.Split(body, "\n") {
		data, ok := strings.CutPrefix(line, "data: ")
		if !ok || data == "[DONE]" {
			continue
		}
		var m map[string]json.RawMessage
		if err := json.Unmarshal([]byte(data), &m); err != nil {
			t.Fatalf("chunk is not JSON: %v: %s", err, data)
		}
		var cs []struct {
			Delta struct {
				Content string `json:"content"`
			} `json:"delta"`
		}
		_ = json.Unmarshal(m["choices"], &cs)
		for _, c := range cs {
			content.WriteString(c.Delta.Content)
		}
		if c, ok := m["citations"]; ok {
			sawCitations = true
			if string(c) != cxCitations {
				t.Errorf("citations changed: %s", c)
			}
		}
		if e, ok := m["error"]; ok {
			if strings.HasPrefix(string(e), `"`) {
				sawErr = true
				cxSameJSON(t, "error string", e, models.RedactCredentials("backend https://u:SYNTHCXPW5@provider.invalid/v1?key=SYNTHCXKEY1 failed"))
			} else {
				sawObj = true
				cxSameJSON(t, "error object", e, cxRedactedJSON(t, `{"message":["https://provider.invalid/v1?api_key=SYNTHCXAPI3","https://SYNTHCXUSR6@provider.invalid/"]}`))
				cxSameJSON(t, "last_error", m["last_error"], models.RedactCredentials("https://provider.invalid/z?access_token=SYNTHCXTOK4"))
			}
		}
		if d, ok := m["detail"]; ok {
			sawDetail = true
			cxSameJSON(t, "detail", d, models.RedactCredentials("https://provider.invalid/q?sig=SYNTHCXSIG2%zz"))
		}
	}
	if content.String() != "hello!" {
		t.Errorf("streamed content changed: %q", content.String())
	}
	if !sawCitations || !sawErr || !sawObj || !sawDetail {
		t.Errorf("extras missing (citations=%v error=%v object=%v detail=%v): %s", sawCitations, sawErr, sawObj, sawDetail, body)
	}
	if !strings.Contains(body, "data: [DONE]") {
		t.Errorf("stream not terminated: %s", body)
	}
}

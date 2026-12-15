package server

// The chat Extra passthrough relays every top-level field the gateway's
// struct does not name. An upstream that answers 200 can carry its failure
// text under any key and in any case ("Error", "errors", "error_message",
// "details", "metadata", "msg", "reason", "info", ...), and that text can echo
// the URL it was called with, credential and all. No captured key may carry
// the credential to the client, in the non-stream body or in a stream chunk;
// every other byte (ids, choices, the model's content, credential-free
// extras) stays exactly as it was.

import (
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

var f4xSecrets = []string{
	"SYNTHF4XA", "SYNTHF4XB", "SYNTHF4XC", "SYNTHF4XD", "SYNTHF4XE", "SYNTHF4XF",
	"SYNTHF4XG", "SYNTHF4XH", "SYNTHF4XI", "SYNTHF4XJ",
}

// f4xExtras are upstream extras under keys other than the four exact ones.
var f4xExtras = []struct{ key, value string }{
	{"Error", `{"message":"upstream failed https://provider.invalid/x?key=SYNTHF4XA","code":502}`},
	{"ERROR", `"https://u:SYNTHF4XB@provider.invalid/"`},
	{"errors", `[{"message":"https://provider.invalid/x?key=SYNTHF4XC","type":"e"}]`},
	{"error_message", `"https://u:SYNTHF4XD@provider.invalid/"`},
	{"details", `"https://provider.invalid/x?api_key=SYNTHF4XE"`},
	{"metadata", `{"raw":"https://u:SYNTHF4XF@provider.invalid/","n":7}`},
	{"msg", `"see https://provider.invalid/m?sig=SYNTHF4XG"`},
	{"reason", `"https:\/\/provider.invalid\/r?access_token=SYNTHF4XH"`},
	{"info", `{"list":["https://SYNTHF4XI@provider.invalid/v1",true,null]}`},
	{"Message", `"https://provider.invalid/q?token=SYNTHF4XJ"`},
}

func f4xAssertNoSecret(t *testing.T, body string) {
	t.Helper()
	for _, s := range f4xSecrets {
		if strings.Contains(body, s) {
			t.Errorf("credential %s reached the client: %s", s, body)
		}
	}
}

func f4xExtraJSON() string {
	var b strings.Builder
	for _, e := range f4xExtras {
		b.WriteString(`,"` + e.key + `":` + e.value)
	}
	return b.String()
}

func TestRedactFinal4ExtraAnyKeyNonStream(t *testing.T) {
	const content = "see https://provider.invalid/doc?page=2"
	upstreamBody := `{"id":"chatcmpl-f4x1","object":"chat.completion","created":1700000000,"model":"gpt-4o",` +
		`"choices":[{"index":0,"message":{"role":"assistant","content":"` + content + `"},"finish_reason":"stop"}],` +
		`"citations":` + cxCitations + `,"error_count":3,"note":{"a":"plain https://provider.invalid/status","b":[1,2]}` +
		f4xExtraJSON() + `}`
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
	f4xAssertNoSecret(t, body)

	var got map[string]json.RawMessage
	if err := json.Unmarshal(w.Body.Bytes(), &got); err != nil {
		t.Fatalf("body is not JSON: %v: %s", err, body)
	}
	if string(got["id"]) != `"chatcmpl-f4x1"` || string(got["object"]) != `"chat.completion"` {
		t.Errorf("id/object changed: %s %s", got["id"], got["object"])
	}
	if string(got["citations"]) != cxCitations {
		t.Errorf("citations changed: %s", got["citations"])
	}
	if string(got["error_count"]) != `3` {
		t.Errorf("error_count changed: %s", got["error_count"])
	}
	if string(got["note"]) != `{"a":"plain https://provider.invalid/status","b":[1,2]}` {
		t.Errorf("credential-free extra changed: %s", got["note"])
	}
	var choices []struct {
		Message struct {
			Content string `json:"content"`
		} `json:"message"`
		FinishReason string `json:"finish_reason"`
	}
	if err := json.Unmarshal(got["choices"], &choices); err != nil || len(choices) != 1 ||
		choices[0].Message.Content != content || choices[0].FinishReason != "stop" {
		t.Errorf("choices changed: %s", got["choices"])
	}
	for _, e := range f4xExtras {
		v, ok := got[e.key]
		if !ok {
			t.Errorf("extra %q dropped", e.key)
			continue
		}
		cxSameJSON(t, e.key, v, cxRedactedJSON(t, e.value))
	}
}

func TestRedactFinal4ExtraAnyKeyStream(t *testing.T) {
	head := `{"id":"chatcmpl-f4x2","object":"chat.completion.chunk","created":1700000000,"model":"gpt-4o",`
	chunks := []string{
		head + `"choices":[{"index":0,"delta":{"role":"assistant","content":"hel"}}],"citations":` + cxCitations + `}`,
		head + `"choices":[{"index":0,"delta":{"content":"lo"}}],"Error":"backend https://u:SYNTHF4XB@provider.invalid/v1?key=SYNTHF4XA failed"}`,
		head + `"choices":[{"index":0,"delta":{"content":"!"}}],"errors":[{"message":"https://provider.invalid/v1?api_key=SYNTHF4XC"}],"ERROR":"https://u:SYNTHF4XD@provider.invalid/"}`,
		head + `"choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"error_message":"https://provider.invalid/q?sig=SYNTHF4XE","note":"plain https://provider.invalid/status"}`,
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
	f4xAssertNoSecret(t, body)

	var content strings.Builder
	seen := map[string]bool{}
	for _, line := range strings.Split(body, "\n") {
		data, ok := strings.CutPrefix(line, "data: ")
		if !ok || data == "[DONE]" {
			continue
		}
		var m map[string]json.RawMessage
		if err := json.Unmarshal([]byte(data), &m); err != nil {
			t.Fatalf("chunk is not JSON: %v: %s", err, data)
		}
		if string(m["id"]) != `"chatcmpl-f4x2"` {
			t.Errorf("chunk id changed: %s", m["id"])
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
		for k, v := range m {
			switch k {
			case "citations":
				if string(v) != cxCitations {
					t.Errorf("citations changed: %s", v)
				}
			case "note":
				if string(v) != `"plain https://provider.invalid/status"` {
					t.Errorf("credential-free extra changed: %s", v)
				}
			case "Error":
				cxSameJSON(t, k, v, models.RedactCredentials("backend https://u:SYNTHF4XB@provider.invalid/v1?key=SYNTHF4XA failed"))
			case "errors":
				cxSameJSON(t, k, v, cxRedactedJSON(t, `[{"message":"https://provider.invalid/v1?api_key=SYNTHF4XC"}]`))
			case "ERROR":
				cxSameJSON(t, k, v, models.RedactCredentials("https://u:SYNTHF4XD@provider.invalid/"))
			case "error_message":
				cxSameJSON(t, k, v, models.RedactCredentials("https://provider.invalid/q?sig=SYNTHF4XE"))
			default:
				continue
			}
			seen[k] = true
		}
	}
	if content.String() != "hello!" {
		t.Errorf("streamed content changed: %q", content.String())
	}
	for _, k := range []string{"citations", "note", "Error", "errors", "ERROR", "error_message"} {
		if !seen[k] {
			t.Errorf("extra %q missing from the stream: %s", k, body)
		}
	}
	if !strings.Contains(body, "data: [DONE]") {
		t.Errorf("stream not terminated: %s", body)
	}
}

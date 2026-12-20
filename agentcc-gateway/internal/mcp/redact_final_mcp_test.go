package mcp

import (
	"encoding/json"
	"regexp"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/privacy"
)

// toolResultRedactCase is one upstream tools/call result: text is the text of
// its credential-bearing content block, secret the synthetic credential that
// must not reach the client ("" for a control).
type toolResultRedactCase struct {
	name, text, secret string
}

func toolResultRedactCases() []toolResultRedactCase {
	failed := func(u string) string {
		return "tool failed: GET " + u + " returned 403 Forbidden"
	}
	return []toolResultRedactCase{
		{"query_key", failed("https://provider.invalid/v1/search?alt=json&key=SYNTHQK0001"), "SYNTHQK0001"},
		{"query_sig", failed("https://provider.invalid/v1/blob?sv=2024&sig=SYNTHSG0002"), "SYNTHSG0002"},
		{"query_api_key", failed("https://provider.invalid/v1/search?api_key=SYNTHAK0003&q=x"), "SYNTHAK0003"},
		{"query_access_token", failed("https://provider.invalid/v1/me?access_token=SYNTHAT0004"), "SYNTHAT0004"},
		{"userinfo_user_pass", failed("https://svc-acct:SYNTHPW0005@provider.invalid/v1/search"), "SYNTHPW0005"},
		{"userinfo_user_only", failed("https://SYNTHUT0006@provider.invalid/v1/search"), "SYNTHUT0006"},
		{"bad_escape_query", failed("https://provider.invalid/v1/search?key=SYNTHBK0007%zz"), "SYNTHBK0007"},
		{"control_plain_text", "tool failed: the search index is rebuilding, retry in 30s", ""},
		{"control_plain_url", failed("https://provider.invalid/v1/search?q=weather&page=2"), ""},
	}
}

// toolResultBody builds an upstream tools/call result around text: an image
// block, the text block (annotations and its own _meta kept), a second text
// block, structuredContent and the result's own _meta.
func toolResultBody(text string, isError bool) json.RawMessage {
	enc, _ := json.Marshal(text)
	return json.RawMessage(`{"content":[` +
		`{"type":"image","data":"iVBORw0KGgo=","mimeType":"image/png"},` +
		`{"type":"text","text":` + string(enc) + `,"annotations":{"audience":["user"],"priority":0.5},"_meta":{"upstream/req":"r-17"}},` +
		`{"type":"text","text":"see the provider status page"}` +
		`],"structuredContent":{"status":"failed","retryable":false},"isError":` + boolJSON(isError) + `,"_meta":{"upstream/trace":"t-9"}}`)
}

func boolJSON(b bool) string {
	if b {
		return "true"
	}
	return "false"
}

// gatewayCallIDs are the per-call values of the gateway's own tool_call
// record, which differ between two calls.
var gatewayCallIDs = regexp.MustCompile(`"tool_call_id":"[^"]*"|"latency_ms":[0-9]+`)

// toolResultThroughGateway answers one tools/call with upstream and returns
// the client-visible body, per-call ids normalised, and the result's content.
func toolResultThroughGateway(t *testing.T, upstream json.RawMessage) (string, json.RawMessage) {
	t.Helper()
	f := newFakeUpstream(t, "/mcp", func(f *fakeUpstream) {
		f.onCall = func(fakeRequest, func(any)) (any, *RPCError) { return upstream, nil }
	})
	s, session := gatewayWith(t, "up", f, ClientConfig{}, 5*time.Second)
	w := postMCP(t, s, &Message{JSONRPC: "2.0", ID: json.RawMessage(`1`), Method: MethodToolsCall,
		Params: json.RawMessage(`{"name":"up_echo"}`)}, map[string]string{"MCP-Session-Id": session})
	if w.Code != 200 {
		t.Fatalf("status %d, body %s", w.Code, w.Body.String())
	}
	resp := decodeResponse(t, w)
	var res struct {
		Content json.RawMessage `json:"content"`
	}
	if resp.Error != nil || json.Unmarshal(resp.Result, &res) != nil {
		t.Fatalf("want a result, got %s", w.Body.String())
	}
	body := gatewayCallIDs.ReplaceAllStringFunc(w.Body.String(), func(m string) string {
		if strings.HasPrefix(m, `"latency_ms"`) {
			return `"latency_ms":0`
		}
		return `"tool_call_id":"tc_"`
	})
	return body, res.Content
}

// contentOf is the content array of an upstream result, as sent.
func contentOf(t *testing.T, result json.RawMessage) json.RawMessage {
	t.Helper()
	var res struct {
		Content json.RawMessage `json:"content"`
	}
	if err := json.Unmarshal(result, &res); err != nil {
		t.Fatal(err)
	}
	return res.Content
}

// TestMCPToolErrorResultRedacted: an upstream tools/call result with
// isError true whose text content echoes a provider URL reaches the client
// with that text passed through privacy.RedactCredentials (the scrubber the
// gateway already applies to an upstream JSON-RPC error's message), every
// other byte as the gateway answers today: the body is exactly the one the
// gateway answers for the upstream bytes with only that text replaced, and
// the content array is the upstream's own bytes with only that text replaced.
// Controls (plain text, a URL with no credential) are unchanged.
func TestMCPToolErrorResultRedacted(t *testing.T) {
	for _, c := range toolResultRedactCases() {
		t.Run(c.name, func(t *testing.T) {
			redacted := privacy.RedactCredentials(c.text, scrubMarker)
			if c.secret == "" && redacted != c.text {
				t.Fatalf("control text is not credential-free: %q -> %q", c.text, redacted)
			}
			if c.secret != "" && (strings.Contains(redacted, c.secret) || !strings.Contains(redacted, "provider.invalid")) {
				t.Fatalf("redactor output %q keeps %s or loses the host", redacted, c.secret)
			}
			if privacy.RedactCredentials(redacted, scrubMarker) != redacted {
				t.Fatalf("redactor output %q is not stable", redacted)
			}

			upstream := toolResultBody(c.text, true)
			wantUpstream := toolResultBody(redacted, true)
			body, content := toolResultThroughGateway(t, upstream)
			wantBody, _ := toolResultThroughGateway(t, wantUpstream)

			if c.secret != "" && strings.Contains(body, c.secret) {
				t.Errorf("client-visible body carries %s: %s", c.secret, body)
			}
			if body != wantBody {
				t.Errorf("body\n got %s\nwant %s", body, wantBody)
			}
			if want := contentOf(t, wantUpstream); string(content) != string(want) {
				t.Errorf("content\n got %s\nwant %s", content, want)
			}
		})
	}
}

// TestMCPToolSuccessResultUnchanged: a successful tools/call result is the
// tool's own output and is not rewritten, a URL credential in it included:
// its content reaches the client as the upstream's bytes.
func TestMCPToolSuccessResultUnchanged(t *testing.T) {
	for _, c := range toolResultRedactCases() {
		t.Run(c.name, func(t *testing.T) {
			upstream := toolResultBody(c.text, false)
			body, content := toolResultThroughGateway(t, upstream)
			if want := contentOf(t, upstream); string(content) != string(want) {
				t.Errorf("content\n got %s\nwant %s", content, want)
			}
			if !strings.Contains(body, `"isError":false`) {
				t.Errorf("body lost isError false: %s", body)
			}
		})
	}
}

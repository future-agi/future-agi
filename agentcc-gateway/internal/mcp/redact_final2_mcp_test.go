package mcp

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/privacy"
)

// richResultLocations are the non-text places of a tools/call result an
// upstream can report its failure in. Each builds the location's part of the
// result around s (the credential-bearing string).
var richResultLocations = []struct {
	name string
	part func(s string) string
}{
	{"structured_content_value", func(s string) string {
		return `"structuredContent":{"error":` + rich2Str(s) + `,"code":401}`
	}},
	{"structured_content_nested", func(s string) string {
		return `"structuredContent":{"attempts":[{"url":` + rich2Str(s) + `,"code":401}]}`
	}},
	{"structured_content_key", func(s string) string {
		return `"structuredContent":{"byEndpoint":{` + rich2Str(s) + `:401}}`
	}},
	{"resource_link_uri", func(s string) string {
		return `"content":[{"type":"text","text":"tool failed"},{"type":"resource_link","name":"req","uri":` + rich2Str(s) + `}]`
	}},
	{"embedded_resource_uri", func(s string) string {
		return `"content":[{"type":"resource","resource":{"uri":` + rich2Str(s) + `,"mimeType":"text/plain","text":"failed"}}]`
	}},
	{"embedded_resource_text", func(s string) string {
		return `"content":[{"type":"resource","resource":{"uri":"file:///log.txt","mimeType":"text/plain","text":` + rich2Str(s) + `}}]`
	}},
	{"content_block_meta", func(s string) string {
		return `"content":[{"type":"text","text":"tool failed","_meta":{"upstream/endpoint":` + rich2Str(s) + `}}]`
	}},
	{"upstream_result_meta", func(s string) string {
		return `"_meta":{"upstream/endpoint":` + rich2Str(s) + `,"upstream/trace":"t-9"}`
	}},
	{"case_variant_content_key", func(s string) string {
		return `"Content":[{"type":"text","text":` + rich2Str(s) + `}]`
	}},
}

func rich2Str(s string) string {
	b, _ := json.Marshal(s)
	return string(b)
}

// richResultBody is an upstream tools/call result with s at one location,
// next to a plain text block (when the location is not content itself).
func richResultBody(part string, isError bool) json.RawMessage {
	body := `{` + part
	if !strings.HasPrefix(part, `"content"`) {
		body += `,"content":[{"type":"text","text":"tool failed"}]`
	}
	return json.RawMessage(body + `,"isError":` + boolJSON(isError) + `}`)
}

// resultMember is the raw value of member name of the client-visible result.
func resultMember(t *testing.T, body, name string) string {
	t.Helper()
	var resp struct {
		Result map[string]json.RawMessage `json:"result"`
	}
	if err := json.Unmarshal([]byte(body), &resp); err != nil {
		t.Fatalf("decode body: %v: %s", err, body)
	}
	return string(resp.Result[name])
}

// TestMCPToolErrorRichPartsRedacted: an isError tools/call result that carries
// a credential URL outside a content block's text (structuredContent, a
// resource link's uri, an embedded resource's uri or text, upstream _meta, a
// case-variant "Content" key) reaches the client with that string passed
// through privacy.RedactCredentials, and every other byte as the gateway
// answers for the upstream bytes with only that string replaced.
func TestMCPToolErrorRichPartsRedacted(t *testing.T) {
	for _, loc := range richResultLocations {
		for _, c := range toolResultRedactCases() {
			t.Run(loc.name+"/"+c.name, func(t *testing.T) {
				redacted := privacy.RedactCredentials(c.text, scrubMarker)
				if c.secret == "" && redacted != c.text {
					t.Fatalf("control text is not credential-free: %q -> %q", c.text, redacted)
				}
				body, _ := toolResultThroughGateway(t, richResultBody(loc.part(c.text), true))
				wantBody, _ := toolResultThroughGateway(t, richResultBody(loc.part(redacted), true))
				if c.secret != "" && strings.Contains(body, c.secret) {
					t.Errorf("client-visible body carries %s: %s", c.secret, body)
				}
				if body != wantBody {
					t.Errorf("body\n got %s\nwant %s", body, wantBody)
				}
				if !strings.Contains(body, `"isError":true`) {
					t.Errorf("body lost isError true: %s", body)
				}
			})
		}
	}
}

// TestMCPToolErrorRichPartsGatewayMetaKept: on an isError result the gateway's
// own io.futureagi/* _meta reaches the client as the gateway wrote it, next to
// an upstream _meta key whose credential is redacted.
func TestMCPToolErrorRichPartsGatewayMetaKept(t *testing.T) {
	const leak = "https://provider.invalid/v1/x?api_key=SYNTHGM0001"
	body, _ := toolResultThroughGateway(t, richResultBody(`"_meta":{"upstream/endpoint":`+rich2Str(leak)+`}`, true))
	if strings.Contains(body, "SYNTHGM0001") {
		t.Errorf("client-visible body carries the credential: %s", body)
	}
	var meta map[string]json.RawMessage
	if err := json.Unmarshal([]byte(resultMember(t, body, "_meta")), &meta); err != nil {
		t.Fatalf("result _meta: %v: %s", err, body)
	}
	plain, _ := toolResultThroughGateway(t, richResultBody(`"_meta":{"upstream/endpoint":"https://provider.invalid/v1/x"}`, true))
	var plainMeta map[string]json.RawMessage
	if err := json.Unmarshal([]byte(resultMember(t, plain, "_meta")), &plainMeta); err != nil {
		t.Fatalf("control _meta: %v: %s", err, plain)
	}
	gateway := 0
	for k, v := range plainMeta {
		if !strings.HasPrefix(k, "io.futureagi/") {
			continue
		}
		gateway++
		if string(meta[k]) != string(v) {
			t.Errorf("gateway _meta %s\n got %s\nwant %s", k, meta[k], v)
		}
	}
	if gateway == 0 {
		t.Fatalf("no gateway io.futureagi/* _meta in %s", plain)
	}
}

// TestMCPToolSuccessRichPartsUnchanged: a successful result is the tool's own
// output: every location reaches the client as the upstream's bytes, a
// credential URL in it included.
func TestMCPToolSuccessRichPartsUnchanged(t *testing.T) {
	for _, loc := range richResultLocations {
		for _, c := range toolResultRedactCases() {
			t.Run(loc.name+"/"+c.name, func(t *testing.T) {
				upstream := richResultBody(loc.part(c.text), false)
				body, _ := toolResultThroughGateway(t, upstream)
				if loc.name == "case_variant_content_key" {
					if !strings.Contains(body, "content_bounds_shape") {
						t.Errorf("case-variant content key bypassed contentbounds: %s", body)
					}
					return
				}
				var up map[string]json.RawMessage
				if err := json.Unmarshal(upstream, &up); err != nil {
					t.Fatal(err)
				}
				for name, want := range up {
					if name == "_meta" {
						continue
					}
					if got := resultMember(t, body, name); got != string(want) {
						t.Errorf("%s\n got %s\nwant %s", name, got, want)
					}
				}
				if loc.name == "upstream_result_meta" && !strings.Contains(body, rich2Str(c.text)) {
					t.Errorf("upstream _meta value changed on success: %s", body)
				}
			})
		}
	}
}

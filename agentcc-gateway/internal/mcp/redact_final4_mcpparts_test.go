package mcp

import (
	"encoding/json"
	"strings"
	"testing"
)

// mcpPartsLeakCases are upstream failure strings whose credential the shared
// redactor does not read as a URL credential: a %-encoded URL (once and
// twice), a scheme-relative URL (plain and JSON-escaped in a JSON-in-string),
// a ";" matrix parameter, an unlisted credential parameter name (also after a
// listed one and on a parsable URL), each with the string the client must
// see instead: only the credential replaced.
func mcpPartsLeakCases() []struct{ name, text, want, secret string } {
	return []struct{ name, text, want, secret string }{
		{"percent_encoded_userinfo",
			"redirect to https%3A%2F%2Fu%3ASYNTHPE0001%40provider.invalid%2Fv1 failed",
			"redirect to https%3A%2F%2Fu%3AREDACTED%40provider.invalid%2Fv1 failed", "SYNTHPE0001"},
		{"percent_encoded_twice_userinfo",
			"next=https%253A%252F%252Fu%253ASYNTHPE0002%2540provider.invalid%252F",
			"next=https%253A%252F%252Fu%253AREDACTED%2540provider.invalid%252F", "SYNTHPE0002"},
		{"scheme_relative_userinfo",
			"fetch //u:SYNTHSR0003@provider.invalid/v1 failed",
			"fetch //u:REDACTED@provider.invalid/v1 failed", "SYNTHSR0003"},
		{"scheme_relative_json_in_string",
			`{"error":{"url":"\/\/u:SYNTHSR0004@provider.invalid\/v1"}}`,
			`{"error":{"url":"\/\/u:REDACTED@provider.invalid\/v1"}}`, "SYNTHSR0004"},
		{"matrix_session_id",
			"GET https://provider.invalid/v1;jsessionid=SYNTHJS0005 401",
			"GET https://provider.invalid/v1;jsessionid=REDACTED 401", "SYNTHJS0005"},
		{"amz_credential_after_signature",
			"GET https://provider.invalid/v1?X-Amz-Signature=SYNTHAS0006&X-Amz-Credential=SYNTHAC0007 403",
			"GET https://provider.invalid/v1?X-Amz-Signature=REDACTED&X-Amz-Credential=REDACTED 403", "SYNTHAC0007"},
		{"unlisted_session_param",
			"GET https://provider.invalid/v1?alt=sse&session=SYNTHSS0008 401",
			"GET https://provider.invalid/v1?alt=sse&session=REDACTED 401", "SYNTHSS0008"},
		{"session_param_json_in_string",
			`{"error":"GET https:\/\/provider.invalid\/v1?alt=sse&session=SYNTHSS0009 401"}`,
			`{"error":"GET https:\/\/provider.invalid\/v1?alt=sse&session=REDACTED 401"}`, "SYNTHSS0009"},
	}
}

// mcpPartsControls are credential-free failure strings with the same
// shapes (a "//", a "%", a ";" parameter, an unlisted plain name), which
// reach the client byte for byte.
var mcpPartsControls = []string{
	"see //docs section; 100% of 50%25 retries failed",
	"GET https://provider.invalid/a//b;v=2?alt=sse&page=3 503",
	`{"error":"https%3A%2F%2Fprovider.invalid%2Fv1%3Fq%3D1"}`,
	"file:///var/log/tool.log",
}

// TestMCPToolErrorPartsEncodedAndRelativeRedacted: in an isError tools/call
// result, at every location (content text, structuredContent value and member
// name, resource uri and text, _meta, a case-variant "Content"), a credential
// the shared rule misses (%-encoded, scheme-relative, matrix or unlisted
// parameter) reaches the client replaced, and every other byte is the
// gateway's answer with only that credential replaced.
func TestMCPToolErrorPartsEncodedAndRelativeRedacted(t *testing.T) {
	for _, loc := range richResultLocations {
		for _, c := range mcpPartsLeakCases() {
			t.Run(loc.name+"/"+c.name, func(t *testing.T) {
				body, _ := toolResultThroughGateway(t, richResultBody(loc.part(c.text), true))
				wantBody, _ := toolResultThroughGateway(t, richResultBody(loc.part(c.want), true))
				if strings.Contains(body, c.secret) {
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

// TestMCPToolErrorPartsControlsUnchanged: credential-free strings of the same
// shapes in an isError result reach the client as the upstream wrote them.
func TestMCPToolErrorPartsControlsUnchanged(t *testing.T) {
	for _, loc := range richResultLocations {
		for i, text := range mcpPartsControls {
			t.Run(loc.name+"/"+string(rune('a'+i)), func(t *testing.T) {
				body, _ := toolResultThroughGateway(t, richResultBody(loc.part(text), true))
				if loc.name == "case_variant_content_key" {
					if !strings.Contains(body, "content_bounds_shape") {
						t.Errorf("case-variant content key bypassed contentbounds: %s", body)
					}
					return
				}
				if !strings.Contains(body, rich2Str(text)) {
					t.Errorf("control %q changed: %s", text, body)
				}
			})
		}
	}
}

// TestMCPToolSuccessPartsUnchanged: a successful result is the tool's own
// output; the same strings reach the client unchanged at every location.
func TestMCPToolSuccessPartsUnchanged(t *testing.T) {
	for _, loc := range richResultLocations {
		for _, c := range mcpPartsLeakCases() {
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
				if !strings.Contains(body, rich2Str(c.text)) {
					t.Errorf("success text changed: %s", body)
				}
			})
		}
	}
}

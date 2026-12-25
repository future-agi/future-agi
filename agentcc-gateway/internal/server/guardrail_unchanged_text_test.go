package server

import (
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/blocklist"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pii"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/secrets"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A check that rewrites requests and finds nothing leaves the request as it
// was. The copy it reads writes <, >, &, U+2028 and U+2029 as escapes, which is
// no rewrite: the provider gets the bytes it gets without a check, and a
// message with only an image, which has no place for a text, is sent.
func TestRequestCheck_TextThatOnlyLooksRewrittenIsSentAsItWas(t *testing.T) {
	const link = "https://images.example.invalid/a.png?x=<1>&y=2\u2028\u2029"
	const text = `a < b && c > d \u00e9 ` + "\u2028\u2029"
	routes := []struct{ name, path, body string }{
		{"responses, only an image", "/v1/responses", `{"model":"gpt-4o","input":[{"role":"user","content":[{"type":"input_image","image_url":"` + link + `"}]}]}`},
		{"responses", "/v1/responses", `{"model":"gpt-4o","input":"` + text + `"}`},
		{"messages, only an image", "/v1/messages", `{"model":"` + postBlockClaude + `","max_tokens":9,"messages":[{"role":"user","content":[{"type":"image","source":{"type":"url","url":"` + link + `"}}]}]}`},
		{"messages", "/v1/messages", `{"model":"` + postBlockClaude + `","max_tokens":9,"messages":[{"role":"user","content":"` + text + `"}]}`},
		{"generateContent, only an image", "/v1beta/models/" + postBlockGemini + ":generateContent", `{"contents":[{"role":"user","parts":[{"fileData":{"mimeType":"image/png","fileUri":"` + link + `"}}]}]}`},
		{"generateContent", "/v1beta/models/" + postBlockGemini + ":generateContent", `{"contents":[{"role":"user","parts":[{"text":"` + text + `"}]}]}`},
		{"thread message, only an image", "/v1/threads/thread_1/messages", `{"role":"user","content":[{"type":"image_url","image_url":{"url":"` + link + `"}}]}`},
		{"embeddings", "/v1/embeddings", `{"model":"` + rf17Embedding + `","input":"` + text + `"}`},
		{"embeddings, a list", "/v1/embeddings", `{"model":"` + rf17Embedding + `","input":["` + text + `","b"]}`},
		{"completions", "/v1/completions", `{"model":"gpt-4o","prompt":"` + text + `","suffix":"` + text + `"}`},
		{"completions, a list", "/v1/completions", `{"model":"gpt-4o","prompt":["` + text + `"]}`},
		{"images", "/v1/images/generations", `{"model":"` + rf17Image + `","prompt":"` + text + `"}`},
	}
	send := func(t *testing.T, g *rf17Gateway, path, body string) string {
		t.Helper()
		before := g.calls.count()
		code, resp := g.send(t, postBlockKey, otherAPISurface{path: path, body: func(string) string { return body }}, "", nil)
		if code != http.StatusOK || g.calls.count() != before+1 {
			t.Fatalf("status %d, provider calls %d, want 200 and one call: %s", code, g.calls.count()-before, resp)
		}
		return g.calls.bodies[before]
	}
	plain := newRF17Gateway(t, postBlockSetup{})
	want := map[string]string{}
	for _, r := range routes {
		want[r.name] = send(t, plain, r.path, r.body)
	}
	redact := map[string]any{"remediation": "redact"}
	words := map[string]any{"remediation": "redact", "words": []any{"falcon"}}
	for _, check := range []struct {
		name   string
		config map[string]any
		g      guardrails.Guardrail
	}{
		{requestCheck, redact, pii.New(redact)},
		{"secret-detection", redact, secrets.New(redact)},
		{"keyword-blocklist", words, blocklist.New(words)},
	} {
		checks := map[string]*tenant.GuardrailCheck{check.name: {Enabled: true, Action: "log", ConfidenceThreshold: 0.5, Config: check.config}}
		for by, setup := range map[string]postBlockSetup{
			"organization": {orgChecks: checks},
			"key policy":   {keyPolicies: []*tenant.KeyGuardrailPolicy{{ID: "p", Name: "P", Mode: "enforce", KeyIDs: []string{"cfg_1"}, Checks: checks}}},
		} {
			setup.checks = map[string]guardrails.Guardrail{check.name: check.g}
			g := newRF17Gateway(t, setup)
			for _, r := range routes {
				t.Run(check.name+" / "+by+" / "+r.name, func(t *testing.T) {
					if got := send(t, g, r.path, r.body); got != want[r.name] {
						t.Errorf("sent\n%s\nwant\n%s", got, want[r.name])
					}
				})
			}
		}
	}
}

// A rewrite of one message leaves the others as they were, an image with an &
// in its link included.
func TestRequestCheck_RewriteBesideAnImageIsSent(t *testing.T) {
	const image = `{"role":"user","content":[{"type":"image","source":{"type":"url","url":"https://images.example.invalid/a.png?x=1&y=2"}}]}`
	words := map[string]any{"remediation": "mask", "words": []any{"falcon"}}
	g := newRF17Gateway(t, postBlockSetup{checks: map[string]guardrails.Guardrail{"keyword-blocklist": blocklist.New(words)},
		orgChecks: map[string]*tenant.GuardrailCheck{"keyword-blocklist": {Enabled: true, Action: "log", ConfidenceThreshold: 0.5, Config: words}}})
	body := `{"model":"` + postBlockClaude + `","max_tokens":9,"messages":[` + image + `,{"role":"user","content":"my falcon please"}]}`
	code, resp := g.send(t, postBlockKey, otherAPISurface{path: "/v1/messages", body: func(string) string { return body }}, "", nil)
	if code != http.StatusOK || g.calls.count() != 1 {
		t.Fatalf("status %d, provider calls %d, want 200 and one call: %s", code, g.calls.count(), resp)
	}
	if sent := g.calls.bodies[0]; !strings.Contains(sent, image) || !strings.Contains(sent, "my *** please") {
		t.Errorf("sent %s, want the image as it was and the text masked", sent)
	}
}

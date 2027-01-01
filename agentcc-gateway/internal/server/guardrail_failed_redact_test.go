package server

import (
	"context"
	"errors"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
)

const failingRedactCheck = "failing-redact"

// failingRedact is a check that can redact a request, and always fails.
type failingRedact struct{}

func (failingRedact) Name() string            { return failingRedactCheck }
func (failingRedact) Stage() guardrails.Stage { return guardrails.StagePre }
func (failingRedact) MutatesInput() bool      { return false }
func (failingRedact) Check(context.Context, *guardrails.CheckInput) *guardrails.CheckResult {
	return &guardrails.CheckResult{Err: errors.New("synthetic")}
}

// On every route a failed check with the action redact returns 503
// guardrail_unavailable before a provider gets it, whatever fail_open says. A
// request with a part no check can read is refused (403 request_unavailable)
// either way.
func TestRequestCheck_FailedRedactFailsClosedOnEveryRoute(t *testing.T) {
	surfaces := append([]otherAPISurface{
		{name: "chat", path: "/v1/chat/completions", body: jsonBody(`{"model":"gpt-4o","messages":[{"role":"user","content":%s}]}`), ok: 200},
		{name: "responses", path: "/v1/responses", body: jsonBody(`{"model":"gpt-4o","input":%s}`), ok: 200},
		{name: "messages", path: "/v1/messages", body: jsonBody(`{"model":"` + postBlockClaude + `","max_tokens":9,"messages":[{"role":"user","content":%s}]}`), ok: 200},
	}, otherAPISurfaces...)
	for _, shape := range redactActionShapes(failingRedactCheck) {
		for _, failOpen := range []bool{false, true} {
			for _, sf := range surfaces {
				name := sf.name + " / " + shape.name + " / fail_open off"
				if failOpen {
					name = sf.name + " / " + shape.name + " / fail_open on"
				}
				t.Run(name, func(t *testing.T) {
					setup := shape.setup
					setup.failOpen = failOpen
					setup.checks = map[string]guardrails.Guardrail{failingRedactCheck: failingRedact{}}
					g := newRF17Gateway(t, setup)
					code, body := g.send(t, postBlockKey, sf, requestCheckPrompt, nil)
					want, errCode := http.StatusServiceUnavailable, "guardrail_unavailable"
					if sf.unread {
						want, errCode = http.StatusForbidden, "request_unavailable"
					}
					if code != want || sf.format != genaiWire && !strings.Contains(body, errCode) {
						t.Fatalf("status %d, want %d %s; body %s", code, want, errCode, body)
					}
					if n := g.providerCalls(); n != 0 {
						t.Errorf("a provider got the request %d times, want 0", n)
					}
				})
			}
		}
	}
}

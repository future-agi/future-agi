package server

import (
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The organization's provider lists match a locked provider as they match a
// routed one: case-insensitively, with "*" for any run of characters. A lock
// they allow is served by the provider it names. One they refuse gets the lock
// check's own 403, and nothing is called.
func TestOrgProviderListPatternsApplyToTheLockHeader(t *testing.T) {
	const (
		openaiCall = "/v1/chat/completions Bearer org-a-openai-key"
		denied     = " is in the deny list and cannot be locked to"
		notAllowed = " is not in the allowed providers list"
	)
	for _, tc := range []struct {
		name, lock     string
		allowed, deny  []string
		refusal, calls string // the refusal's text after the provider, or the one upstream call
	}{
		{"allow_wildcard", "openai", []string{"open*"}, nil, "", openaiCall},
		{"allow_other_case", "openai", []string{"OpenAI"}, nil, "", openaiCall},
		{"allow_wildcard_leaves_out_another", "acme-llm", []string{"open*"}, nil, notAllowed, ""},
		{"deny_wildcard", "anthropic", nil, []string{"anth*"}, denied, ""},
		{"deny_wildcard_other_case", "acme-llm", nil, []string{"ACME-*"}, denied, ""},
		{"deny_wildcard_leaves_another", "openai", nil, []string{"anth*"}, "", openaiCall},
		{"deny_wins_over_allow", "openai", []string{"open*"}, []string{"OPEN*"}, denied, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			up := newPLUpstream(t)
			srv := plGateway(t, up)
			org := *srv.handlers.tenantStore.Get(plOrgA)
			org.Routing = &tenant.RoutingConfig{ProviderLock: &tenant.ProviderLockConfig{
				Enabled: true, AllowedProviders: tc.allowed, DenyProviders: tc.deny,
			}}
			srv.handlers.tenantStore.Set(plOrgA, &org)

			w := plDo(srv, "/v1/chat/completions", plKeyA, tc.lock, plChatBody)
			calls := up.snapshot()
			if tc.refusal != "" {
				want := `provider "` + tc.lock + `"` + tc.refusal
				if w.Code != http.StatusForbidden || r7Code(w) != "permission_denied" || plMessage(w) != want {
					t.Errorf("lock %q -> %d %s, want 403 permission_denied %q", tc.lock, w.Code, w.Body.String(), want)
				}
				if len(calls) != 0 {
					t.Errorf("upstream calls = %q, want none", calls)
				}
				return
			}
			if w.Code != http.StatusOK {
				t.Fatalf("lock %q -> %d %s, want 200", tc.lock, w.Code, w.Body.String())
			}
			if got := w.Header().Get("x-agentcc-provider-locked"); got != tc.lock {
				t.Errorf("x-agentcc-provider-locked = %q, want %q", got, tc.lock)
			}
			if len(calls) != 1 || calls[0] != tc.calls {
				t.Errorf("upstream calls = %q, want exactly [%q]", calls, tc.calls)
			}
		})
	}
}

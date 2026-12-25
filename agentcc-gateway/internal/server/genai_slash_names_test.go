package server

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A key gets the same answer for a model name with slashes from a Gemini client
// as from chat: with access groups, the provider has to list the model behind
// its own name.
func TestGenAISlashNameIsHeldToChatsRules(t *testing.T) {
	for _, tc := range []struct {
		name   string
		groups []string // what the key's access group allows; nil for a key without groups
		model  string
		want   int
	}{
		{"listed, in the groups", []string{"router/anthropic/*"}, "router/anthropic/claude-literal", http.StatusOK},
		{"listed, outside the groups", []string{"router/vendor/*"}, "router/anthropic/claude-literal", http.StatusForbidden},
		{"in the catalogue only, in the groups", []string{"router/vendor/*"}, "router/vendor/known", http.StatusForbidden},
		{"unknown, in the groups", []string{"router/vendor/*"}, "router/vendor/not-known", http.StatusNotFound},
		{"listed, no groups", nil, "router/anthropic/claude-literal", http.StatusOK},
		{"in the catalogue only, no groups", nil, "router/vendor/known", http.StatusOK},
		{"unknown, no groups", nil, "router/vendor/not-known", http.StatusNotFound},
	} {
		for _, route := range []struct{ name, path, body string }{
			{"chat", "/v1/chat/completions", ikmChat(tc.model, "")},
			{"gemini", "/v1beta/models/" + tc.model + ":generateContent", okGenAI},
		} {
			t.Run(tc.name+"/"+route.name, func(t *testing.T) {
				up := newIKMUpstream(t)
				w := ikmPost(ikmGateway(t, up, false, tc.groups...), route.path, route.body)
				if w.Code != tc.want {
					t.Fatalf("status = %d, want %d: %s", w.Code, tc.want, w.Body)
				}
				if sent := up.count() == 1; sent != (tc.want == http.StatusOK) {
					t.Errorf("provider calls = %d with status %d", up.count(), w.Code)
				}
			})
		}
	}
}

// The same for a provider of an organization's own: its list of models counts.
func TestGenAISlashNameOfAnOrganizationsOwnProvider(t *testing.T) {
	const model = "groq/openai/gpt-oss-120b"
	for _, route := range []struct{ name, path, body string }{
		{"chat", "/v1/chat/completions", ikmChat(model, "")},
		{"gemini", "/v1beta/models/" + model + ":generateContent", okGenAI},
	} {
		t.Run(route.name, func(t *testing.T) {
			g := newOKGateway(t, func(cfg *config.Config, _ *tenant.OrgConfig) {
				cfg.Auth.Keys[0].Metadata["access_groups"] = "g1"
				cfg.Routing.AccessGroups = config.AccessGroupsConfig{"g1": {Models: []string{"groq/openai/*"}}}
			})
			w := g.send(t, route.path, "application/json", []byte(route.body))
			if seen, _ := g.hosts["groq"].calls(); w.Code != http.StatusOK || len(seen) != 1 {
				t.Fatalf("status = %d, groq was called %q: %s", w.Code, seen, w.Body)
			}
		})
	}
}

// The action of a Gemini call is what stands behind the last colon, for the
// metadata a key has to send and for what the checks can read, whatever colons
// and slashes the model's own name holds.
func TestGenAIActionStandsBehindTheLastColon(t *testing.T) {
	registration := RouteInspection{Discriminator: "genai-action", Variants: []models.InspectionContract{textInspection("generateContent"), {Operation: "countTokens"}}}
	for _, model := range []string{"gemini-3.8-flash", "openai/gpt-oss-20b:free", "us.anthropic.claude-haiku-4-5-20251001-v1:0"} {
		for action, inference := range map[string]bool{"generateContent": true, "countTokens": false} {
			r := httptest.NewRequest(http.MethodPost, "/", nil)
			setPathParams(r, map[string]string{"model_action": model + ":" + action})
			if got := metadataInferenceRequest(r, registration); got != inference {
				t.Errorf("%s:%s asks for metadata: %v, want %v", model, action, got, inference)
			}
			contract := registration.contractFor(r)
			if !strings.HasSuffix(contract.Operation, "#"+action) || (contract.Input == models.InspectionSupported) != inference {
				t.Errorf("%s:%s has the contract %+v", model, action, contract)
			}
		}
	}
}

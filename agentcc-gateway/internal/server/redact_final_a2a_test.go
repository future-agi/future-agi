package server

// GET /v1/agents lists the external A2A agents the gateway is configured
// with. An agent URL can carry a credential (a query key, a SAS signature, an
// access token, userinfo); it must be listed with the credential redacted and
// every other field and byte as it was. An agent URL with no credential is
// listed byte for byte.
//
// The card each agent serves of itself is listed with its URL redacted the
// same way; that is pinned in internal/a2a (redact_final_a2a_test.go).

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	agentcca2a "github.com/futureagi/agentcc-gateway/internal/a2a"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// raCleanURL is a credential-free agent URL on the same host, the control.
const raCleanURL = "https://provider.invalid/a2a/helper"

// raCases are the agent URL forms that carry a synthetic credential, with the
// credential value each must not leak.
var raCases = []struct {
	name   string
	url    string
	secret string
}{
	{"key", "https://provider.invalid/a2a/helper?alt=json&key=SYNTHKEYvalue0001", "SYNTHKEYvalue0001"},
	{"sig", "https://provider.invalid/a2a/helper?sv=2024-11-04&sig=SYNTHSIGvalue0002", "SYNTHSIGvalue0002"},
	{"api_key", "https://provider.invalid/a2a/helper?api_key=SYNTHAPIKEYvalue0003", "SYNTHAPIKEYvalue0003"},
	{"access_token", "https://provider.invalid/a2a/helper?access_token=SYNTHACCESSvalue0004", "SYNTHACCESSvalue0004"},
	{"user_pass", "https://svc-account:SYNTHPASSvalue0005@provider.invalid/a2a/helper", "SYNTHPASSvalue0005"},
	{"user_only", "https://SYNTHUSERTOKENvalue0006@provider.invalid/a2a/helper", "SYNTHUSERTOKENvalue0006"},
	{"bad_percent_escape", "https://provider.invalid/a2a/helper?key=SYNTHBADESCvalue0007&q=%zz", "SYNTHBADESCvalue0007"},
}

// raAgentsGateway is a gateway with A2A on and one external agent, "helper",
// at agentURL.
func raAgentsGateway(t *testing.T, agentURL string) *Server {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.A2A.Enabled = true
	cfg.A2A.Card = config.A2ACardConfig{Name: "gw", Description: "d", Version: "1.0.0"}
	cfg.A2A.Agents = map[string]config.A2AAgentConfig{"helper": {
		URL:         agentURL,
		Description: "Answers questions",
		Skills:      []config.A2ASkillConfig{{ID: "qa", Name: "Q&A", Description: "Answers <questions>"}},
	}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)
	return srv
}

// raListAgents is GET /v1/agents through the router.
func raListAgents(t *testing.T, srv *Server) *httptest.ResponseRecorder {
	t.Helper()
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, httptest.NewRequest(http.MethodGet, "/v1/agents", nil))
	return w
}

// raAgentsBody is the exact body GET /v1/agents writes for the one agent with
// url as its URL and the given health: the fields in the order and encoding
// the handler writes them (no card: the card fetch cannot reach the agent).
func raAgentsBody(t *testing.T, url string, healthy bool) string {
	t.Helper()
	type agentInfo struct {
		Name        string             `json:"name"`
		URL         string             `json:"url"`
		Description string             `json:"description,omitempty"`
		Skills      []agentcca2a.Skill `json:"skills,omitempty"`
		Healthy     bool               `json:"healthy"`
	}
	var buf bytes.Buffer
	if err := json.NewEncoder(&buf).Encode([]agentInfo{{
		Name:        "helper",
		URL:         url,
		Description: "Answers questions",
		Skills:      []agentcca2a.Skill{{ID: "qa", Name: "Q&A", Description: "Answers <questions>"}},
		Healthy:     healthy,
	}}); err != nil {
		t.Fatal(err)
	}
	return buf.String()
}

// raListed is the URL and health of the one agent in a GET /v1/agents body.
func raListed(t *testing.T, body string) (string, bool) {
	t.Helper()
	var agents []struct {
		URL     string `json:"url"`
		Healthy bool   `json:"healthy"`
	}
	if err := json.Unmarshal([]byte(body), &agents); err != nil || len(agents) != 1 {
		t.Fatalf("GET /v1/agents body is not one agent (%v):\n%s", err, body)
	}
	return agents[0].URL, agents[0].Healthy
}

func TestA2AListAgentsRedactsURLCredentials(t *testing.T) {
	t.Run("control_no_credential", func(t *testing.T) {
		w := raListAgents(t, raAgentsGateway(t, raCleanURL))
		if w.Code != http.StatusOK {
			t.Fatalf("status %d, want 200: %s", w.Code, w.Body.String())
		}
		if ct := w.Header().Get("Content-Type"); ct != "application/json" {
			t.Errorf("Content-Type %q, want application/json", ct)
		}
		listed, healthy := raListed(t, w.Body.String())
		if listed != raCleanURL {
			t.Errorf("agent URL listed as %q, want %q unchanged", listed, raCleanURL)
		}
		if want := raAgentsBody(t, raCleanURL, healthy); w.Body.String() != want {
			t.Errorf("body changed for an agent URL with no credential:\n got %q\nwant %q", w.Body.String(), want)
		}
	})
	for _, tc := range raCases {
		t.Run(tc.name, func(t *testing.T) {
			redacted := models.RedactCredentials(tc.url)
			if strings.Contains(redacted, tc.secret) {
				t.Fatalf("the shared redactor keeps %s in %q", tc.secret, redacted)
			}
			w := raListAgents(t, raAgentsGateway(t, tc.url))
			if w.Code != http.StatusOK {
				t.Fatalf("status %d, want 200: %s", w.Code, w.Body.String())
			}
			if ct := w.Header().Get("Content-Type"); ct != "application/json" {
				t.Errorf("Content-Type %q, want application/json", ct)
			}
			body := w.Body.String()
			if strings.Contains(body, tc.secret) {
				t.Errorf("GET /v1/agents leaks the agent URL credential %s:\n%s", tc.secret, body)
			}
			listed, healthy := raListed(t, body)
			if listed != redacted {
				t.Errorf("agent URL listed as %q, want %q", listed, redacted)
			}
			if want := raAgentsBody(t, redacted, healthy); body != want {
				t.Errorf("body differs from the upstream listing with only the URL redacted:\n got %q\nwant %q", body, want)
			}
		})
	}
}

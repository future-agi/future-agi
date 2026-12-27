package server

import (
	"fmt"
	"io"
	"net/http"
	"slices"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

func postCompletionProbe(t *testing.T, gatewayURL, model, key string) (int, string) {
	t.Helper()
	body := fmt.Sprintf(`{"model":%q,"prompt":"hi","stream":false}`, model)
	req, err := http.NewRequest(http.MethodPost, gatewayURL+"/v1/completions", strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+key)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(resp.Body)
	return resp.StatusCode, string(raw)
}

func TestCompletionsResolvedFallbackRefusedByTeamTriesLaterFallback(t *testing.T) {
	for _, orgChains := range []bool{false, true} {
		name := "global-chains"
		if orgChains {
			name = "org-chains"
		}
		t.Run(name, func(t *testing.T) {
			chains := map[string][]string{"missing": {"fallback", "allowed-fallback"}}
			srv, gateway, up := newFallbackAdmissionServerWith(t, false, orgChains, chains, nil, func(cfg *config.Config) {
				cfg.Auth.Keys[0].Metadata["team"] = "alpha"
			})
			withTeamModelCheck(srv, "alpha", []string{"missing", "allowed-fallback"}, "models:*")

			status, body := postCompletionProbe(t, gateway.URL, "missing", fallbackAdmissionKey)
			if status != http.StatusOK || !strings.Contains(body, "fallback-served") {
				t.Fatalf("status=%d body=%s, want later team-allowed fallback", status, body)
			}
			if got := up.served(); !slices.Equal(got, []string{"allowed-fallback"}) {
				t.Fatalf("fallback provider served %v, want only allowed-fallback", got)
			}
		})
	}
}

func TestCompletionsResolvedFallbackRefusedByKeyModelsTriesLaterFallback(t *testing.T) {
	chains := map[string][]string{"missing": {"fallback", "allowed-fallback"}}
	_, gateway, up := newFallbackAdmissionServerWith(t, false, false, chains, []string{"missing", "allowed-fallback"}, nil)

	status, body := postCompletionProbe(t, gateway.URL, "missing", fallbackAdmissionKey)
	if status != http.StatusOK || !strings.Contains(body, "fallback-served") {
		t.Fatalf("status=%d body=%s, want later key-allowed fallback", status, body)
	}
	if got := up.served(); !slices.Equal(got, []string{"allowed-fallback"}) {
		t.Fatalf("fallback provider served %v, want only allowed-fallback", got)
	}
}

func TestFallbackCandidatesUsesProvisionalRouteBeforeFix(t *testing.T) {
	h := &Handlers{
		accessGroupChecker: routing.NewAccessGroupChecker(config.AccessGroupsConfig{
			"tier-basic": {Models: []string{"missing", "third-fb"}},
		}),
	}
	h.modelFallbacks.Store(routing.NewModelFallbacks(map[string][]string{
		"missing": {"first-fb", "second-fb", "third-fb"},
	}))
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.RequestID = "req-1"
	rc.Model = "missing"
	rc.FallbackModel = "first-fb"
	rc.Metadata["key_access_groups"] = "tier-basic"

	got := h.fallbackCandidates(rc)
	if !slices.Equal(got, []string{"third-fb"}) {
		t.Fatalf("fallbackCandidates = %v, want [third-fb]", got)
	}
}

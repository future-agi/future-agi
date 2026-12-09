package server

import (
	"context"
	"encoding/json"
	"io/fs"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"

	budgettracker "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Only the durable video settlement tells the budget plugin that a request's
// spend is already recorded. A caller that sends the same marker, through
// either metadata channel, has its request's spend recorded as usual.
func TestCallerVideoSettlementMarkerDoesNotSkipBudgetSpend(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()

	for _, tc := range []struct {
		name, header, bodyMetadata string
	}{
		{name: "no caller metadata"},
		{name: "header", header: `{"video_settlement":"direct","video_cost_usd":"0"}`},
		{name: "body metadata field", bodyMetadata: `{"video_settlement":"direct","video_cost_usd":"0"}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv := createTestServer(t, mock.URL)
			tracker := budgettracker.NewTracker(config.BudgetsConfig{
				Enabled:       true,
				DefaultPeriod: "monthly",
				Org:           &config.BudgetLevelConfig{Limit: 1000},
			})
			// One dollar per prompt token; the mock upstream reports ten.
			pricing := budgetplugin.NewPricingLookup(map[string]config.CustomPricing{
				"gpt-4o": {InputPerMTok: 1_000_000},
			})
			srv.handlers.engine = pipeline.NewEngine(budgetplugin.New(tracker, pricing, true, nil))

			body := `{"model":"gpt-4o","messages":[{"role":"user","content":"Hello"}]`
			if tc.bodyMetadata != "" {
				body += `,"metadata":` + tc.bodyMetadata
			}
			body += `}`
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body))
			if tc.header != "" {
				req.Header.Set("x-agentcc-metadata", tc.header)
			}
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)

			if w.Code != http.StatusOK {
				t.Fatalf("status = %d, want 200. Body: %s", w.Code, w.Body.String())
			}
			if spent, _ := tracker.GetSpend("org", ""); spent <= 0 {
				t.Errorf("org spend = %v after a priced request, want the request's spend recorded", spent)
			}
		})
	}
}

// The same holds for an org's own budget: the spend is recorded, so the org's
// hard limit refuses the next request.
func TestCallerVideoSettlementMarkerDoesNotSkipOrgBudgetSpend(t *testing.T) {
	for _, tc := range []struct {
		name, header, body string
	}{
		{name: "header", header: `{"video_settlement":"direct","video_title":"launch"}`},
		{name: "body metadata field", body: `{"video_settlement":"direct","video_title":"launch"}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			tenants := tenant.NewStore()
			tenants.Set("org-a", &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, OrgLimit: 1, HardLimit: true, DefaultPeriod: "monthly"}})
			p := budgetplugin.New(nil, nil, false, tenants)

			r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
			if tc.header != "" {
				r.Header.Set("x-agentcc-metadata", tc.header)
			}
			var body json.RawMessage
			if tc.body != "" {
				body = json.RawMessage(tc.body)
			}
			rc := models.AcquireRequestContext()
			defer rc.Release()
			applyCallerMetadata(rc, r, body)
			if rc.Metadata["video_title"] != "launch" {
				t.Fatalf("Metadata = %v, want the caller's video_title kept", rc.Metadata)
			}
			if _, ok := rc.Metadata["video_settlement"]; ok {
				t.Fatalf("Metadata = %v, want video_settlement refused", rc.Metadata)
			}

			// What the auth and cost plugins set for a priced request.
			rc.Model = "gpt-4o"
			rc.Metadata[tenant.MetadataKeyOrgID] = "org-a"
			rc.Metadata["cost"] = "1.5"

			if result := p.ProcessRequest(context.Background(), rc); result.Error != nil {
				t.Fatalf("first request refused: %+v", result.Error)
			}
			p.ProcessResponse(context.Background(), rc)
			if got := rc.Metadata["org_budget_remaining"]; got != "0.00" {
				t.Errorf("org_budget_remaining = %q, want 0.00 once the spend is recorded", got)
			}
			if result := p.ProcessRequest(context.Background(), rc); result.Error == nil || result.Error.Code != "org_budget_exceeded" {
				t.Errorf("next request = %+v, want it refused by the org's hard limit", result.Error)
			}
		})
	}
}

// Every video_* key the server reads or writes on a request's metadata is
// server-owned, and a caller's keys land in the same map, so each one must be
// refused in caller metadata. Asserted against the source, like
// TestDialectHandlersCaptureCallerExtrasBeforeThePipeline: the failure mode is
// a new key nobody added to isBlockedMetadataKey.
func TestServerOwnedVideoMetadataKeysAreReserved(t *testing.T) {
	src, err := os.ReadFile(filepath.Join("..", "models", "video.go"))
	if err != nil {
		t.Fatalf("read models/video.go: %v", err)
	}
	constants := map[string]string{}
	for _, m := range regexp.MustCompile(`(?m)^\s*(MetadataVideo\w*)\s*=\s*"([^"]*)"`).FindAllStringSubmatch(string(src), -1) {
		constants[m[1]] = m[2]
	}
	if len(constants) == 0 {
		t.Fatal("found no MetadataVideo* constants in models/video.go")
	}
	for name, key := range constants {
		if !isBlockedMetadataKey(key) {
			t.Errorf("models.%s = %q is writable by callers: add it to isBlockedMetadataKey", name, key)
		}
	}

	// A request metadata key written as a "video_..." literal, or as one of
	// the models.MetadataVideo* constants.
	literal := regexp.MustCompile(`\bMetadata\[\s*"(video_\w*)"\s*\]|SetMetadata\(\s*"(video_\w*)"`)
	named := regexp.MustCompile(`\bMetadata\[\s*(?:models\.)?(MetadataVideo\w*)\s*\]|SetMetadata\(\s*(?:models\.)?(MetadataVideo\w*)`)
	seen := map[string]bool{}
	err = filepath.WalkDir("..", func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if d.IsDir() {
			if d.Name() == "testdata" {
				return filepath.SkipDir
			}
			return nil
		}
		if !strings.HasSuffix(path, ".go") || strings.HasSuffix(path, "_test.go") {
			return nil
		}
		code, err := os.ReadFile(path)
		if err != nil {
			return err
		}
		for _, m := range literal.FindAllStringSubmatch(string(code), -1) {
			key := m[1] + m[2]
			seen[key] = true
			if !isBlockedMetadataKey(key) {
				t.Errorf("%s uses request metadata key %q, which callers can set: add it to isBlockedMetadataKey", path, key)
			}
		}
		for _, m := range named.FindAllStringSubmatch(string(code), -1) {
			name := m[1] + m[2]
			key, ok := constants[name]
			if !ok {
				t.Errorf("%s uses %s as a request metadata key, but models/video.go has no such string constant", path, name)
				continue
			}
			seen[key] = true
		}
		return nil
	})
	if err != nil {
		t.Fatalf("walk internal/: %v", err)
	}

	// The scan still finds the keys it exists to guard.
	for _, key := range []string{"video_id", "video_settlement", "video_cost_usd", "video_global_scopes", "video_wire"} {
		if !seen[key] {
			t.Errorf("no non-test source under internal/ uses request metadata key %q; the scan no longer finds its writers and readers", key)
		}
	}
}

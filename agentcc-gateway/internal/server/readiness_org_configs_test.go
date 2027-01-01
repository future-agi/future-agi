package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// loadOrgConfigs applies one control-plane load of org configs, the bulk
// endpoint's answer being body, to store.
func loadOrgConfigs(t *testing.T, store *tenant.Store, body string) error {
	t.Helper()
	app := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { fmt.Fprint(w, body) }))
	defer app.Close()
	return tenant.SyncFromControlPlane(context.Background(), app.URL, "", store)
}

const noOrgConfigs = `{"status":true,"result":{}}`

// orgReadinessServer is a started server with an empty tenant store, and its
// /readyz: the status and the reason.
func orgReadinessServer(t *testing.T, cp config.ControlPlaneConfig) (*auth.KeyStore, *tenant.Store, func() (int, string)) {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.ControlPlane = cp
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	ks, store := auth.NewKeyStore(cfg.Auth), tenant.NewStore()
	srv := New(cfg, "", registry, pipeline.NewEngine(), ks, nil, nil, nil, testModelDBPtr(), store, nil)
	releaseTestServer(t, srv)
	readyEpoch733(srv)
	srv.ready.Store(true)
	return ks, store, func() (int, string) {
		t.Helper()
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, httptest.NewRequest(http.MethodGet, "/readyz", nil))
		var body struct {
			Reason string `json:"reason"`
		}
		if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
			t.Fatalf("/readyz body %q: %v", w.Body.String(), err)
		}
		return w.Code, body.Reason
	}
}

// Before its first load of the org configs a gateway refuses the key of every
// org, so /readyz answers 503 until that load was applied, also when the key
// list is there. An org that could not be built does not hold it back, and a
// later failure does not take it out of service.
func TestReadyz_WaitsForTheFirstOrgConfigLoad(t *testing.T) {
	const waiting = "waiting for the first org config load from the control plane"
	for name, body := range map[string]string{
		"every org built":     `{"status":true,"result":{"org-a":{}},"unbuilt_org_ids":[]}`,
		"one org not built":   `{"status":true,"result":{"org-a":{}},"unbuilt_org_ids":["org-b"]}`,
		"one org not parsed":  `{"status":true,"result":{"org-a":{},"org-b":false}}`,
		"no org has a config": noOrgConfigs,
	} {
		t.Run(name, func(t *testing.T) {
			ks, store, readyz := orgReadinessServer(t, config.ControlPlaneConfig{URL: "http://app.invalid", SyncOnStartup: true})
			ks.SyncFromHashes(nil)
			if code, reason := readyz(); code != http.StatusServiceUnavailable || reason != waiting {
				t.Fatalf("/readyz with a key list and no org configs = %d %q, want 503 %q", code, reason, waiting)
			}
			// One org's push is not the control plane's orgs.
			if err := store.Set("org-a", &tenant.OrgConfig{}); err != nil {
				t.Fatal(err)
			}
			if err := loadOrgConfigs(t, store, `{"status":false}`); err == nil {
				t.Fatal("a failed load reported no error")
			}
			if code, reason := readyz(); code != http.StatusServiceUnavailable || reason != waiting {
				t.Fatalf("/readyz after a push and a failed load = %d %q, want 503 %q", code, reason, waiting)
			}
			if err := loadOrgConfigs(t, store, body); err != nil {
				t.Fatal(err)
			}
			if code, reason := readyz(); code != http.StatusOK {
				t.Fatalf("/readyz once the org configs loaded = %d %q, want 200", code, reason)
			}
			if err := loadOrgConfigs(t, store, `{"status":false}`); err == nil {
				t.Fatal("a failed load reported no error")
			}
			if code, reason := readyz(); code != http.StatusOK {
				t.Fatalf("/readyz after a later load failed = %d %q, want 200", code, reason)
			}
		})
	}
}

// The org config wait has the exceptions of the key list wait: a gateway with
// no control plane has nothing to load, and while the app's database has no
// tables yet the gateway is ready, so that `helm install --wait` gets to the
// job that creates them.
func TestReadyz_DoesNotWaitForOrgConfigsThatCannotCome(t *testing.T) {
	t.Run("no control plane", func(t *testing.T) {
		_, store, readyz := orgReadinessServer(t, config.ControlPlaneConfig{})
		if code, reason := readyz(); code != http.StatusOK || store.OrgConfigsLoaded() {
			t.Fatalf("/readyz = %d %q (org configs loaded: %v), want 200 with none loaded", code, reason, store.OrgConfigsLoaded())
		}
	})
	t.Run("no tables yet", func(t *testing.T) {
		app := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(http.StatusServiceUnavailable)
			fmt.Fprint(w, `{"status":false,"code":"migrations_pending"}`)
		}))
		defer app.Close()
		ks, store, readyz := orgReadinessServer(t, config.ControlPlaneConfig{URL: app.URL, SyncOnStartup: true})
		_ = tenant.SyncFromControlPlane(context.Background(), app.URL, "", store)
		_ = auth.SyncKeysFromControlPlane(context.Background(), app.URL, "", ks)
		if code, reason := readyz(); code != http.StatusOK || store.OrgConfigsLoaded() {
			t.Fatalf("/readyz = %d %q (org configs loaded: %v), want 200 with none loaded", code, reason, store.OrgConfigsLoaded())
		}
	})
}

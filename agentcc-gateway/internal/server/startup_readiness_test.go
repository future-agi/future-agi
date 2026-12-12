package server

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"testing/synctest"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

func startupProbeServer(url string, budgets, startupSync bool) *Server {
	cfg := &config.Config{}
	cfg.ControlPlane.URL = url
	cfg.ControlPlane.SyncOnStartup = startupSync
	cfg.Budgets.Enabled = budgets
	return &Server{startup: newStartupReadiness(cfg)}
}

func startProbeListeners(srv *Server, started time.Time) {
	srv.lifecycle.Lock()
	defer srv.lifecycle.Unlock()
	srv.startReadinessLocked(started)
}

func checkStartupProbe(t *testing.T, srv *Server, want int) {
	t.Helper()
	w := httptest.NewRecorder()
	srv.readyHandler(w, httptest.NewRequest(http.MethodGet, "/readyz", nil))
	if w.Code != want {
		t.Fatalf("/readyz = %d, want %d", w.Code, want)
	}
}

func TestManagedListenerReadyAfterStartupSyncs(t *testing.T) {
	g := startTLSGateway(t, "", func(cfg *config.Config) {
		cfg.ControlPlane.URL = "http://127.0.0.1"
		cfg.ControlPlane.SyncOnStartup = true
		cfg.Budgets.Enabled = true
	})
	client := g.client(false)
	defer client.CloseIdleConnections()
	probe := func(want int) {
		t.Helper()
		resp, err := client.Get(g.httpsURL + "/readyz")
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		if resp.StatusCode != want {
			t.Fatalf("GET /readyz = %d, want %d", resp.StatusCode, want)
		}
	}
	probe(http.StatusServiceUnavailable)
	g.srv.StartupSyncComplete()
	probe(http.StatusServiceUnavailable)
	g.srv.SpendSeedComplete()
	probe(http.StatusOK)
}

func TestReadyWaitsForBothStartupSyncs(t *testing.T) {
	for _, first := range []string{"configs", "spend"} {
		t.Run(first+" first", func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				logs := captureLogs(t)
				srv := startupProbeServer("http://control-plane", true, true)
				checkStartupProbe(t, srv, http.StatusServiceUnavailable)
				startProbeListeners(srv, time.Now())
				checkStartupProbe(t, srv, http.StatusServiceUnavailable)
				one, two := srv.StartupSyncComplete, srv.SpendSeedComplete
				if first == "spend" {
					one, two = two, one
				}
				one()
				checkStartupProbe(t, srv, http.StatusServiceUnavailable)
				two()
				checkStartupProbe(t, srv, http.StatusOK)
				time.Sleep(5 * time.Minute)
				synctest.Wait()
				if strings.Contains(logs.String(), "ready without startup syncs") {
					t.Error("completed startup logged a readiness warning")
				}
			})
		})
	}
}

func TestReadyAtListenerStart(t *testing.T) {
	for _, tc := range []struct {
		name, url       string
		budgets, syncOn bool
	}{
		{"no control plane", "", true, true},
		{"global budgets off", "http://control-plane", false, true},
		{"startup sync off", "http://control-plane", true, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv := startupProbeServer(tc.url, tc.budgets, tc.syncOn)
			checkStartupProbe(t, srv, http.StatusServiceUnavailable)
			startProbeListeners(srv, time.Now())
			checkStartupProbe(t, srv, http.StatusOK)
		})
	}
}

func TestReadyAtFiveMinutesWarnsOnce(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		logs := captureLogs(t)
		srv := startupProbeServer("http://control-plane", true, true)
		started := time.Now()
		srv.StartupSyncComplete()
		time.Sleep(time.Minute)
		startProbeListeners(srv, started)
		time.Sleep(4*time.Minute - time.Nanosecond)
		checkStartupProbe(t, srv, http.StatusServiceUnavailable)
		const warning = `level=WARN msg="ready without startup syncs"`
		if strings.Contains(logs.String(), warning) {
			t.Fatal("readiness warning before the deadline")
		}
		time.Sleep(time.Nanosecond)
		synctest.Wait()
		if !strings.Contains(logs.String(), warning) {
			t.Fatal("expected a warning at the deadline without a probe")
		}
		checkStartupProbe(t, srv, http.StatusOK)
		checkStartupProbe(t, srv, http.StatusOK)
		srv.SpendSeedComplete()
		checkStartupProbe(t, srv, http.StatusOK)
		srv.ready.Store(false)
		checkStartupProbe(t, srv, http.StatusServiceUnavailable)
		if n := strings.Count(logs.String(), warning); n != 1 {
			t.Errorf("readiness warnings = %d, want 1", n)
		}
	})
}

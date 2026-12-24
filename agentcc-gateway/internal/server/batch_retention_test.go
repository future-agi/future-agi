package server

import (
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// A caller reads on the batch and in the listing until when the results are
// there: an hour later in memory, or what the operator set, in the file or in
// the environment.
func TestCallerReadsUntilWhenABatchIsKept(t *testing.T) {
	t.Run("no setting", func(t *testing.T) {
		callerReadsBatchKeptFor(t, config.DefaultConfig(), time.Hour)
	})
	t.Run("a setting", func(t *testing.T) {
		cfg := config.DefaultConfig()
		cfg.Batches.ResultRetention = 2 * time.Hour
		callerReadsBatchKeptFor(t, cfg, 2*time.Hour)
	})
	t.Run("the environment", func(t *testing.T) {
		t.Setenv(config.EnvBatchResultRetention, "3h")
		cfg, err := config.Load("")
		if err != nil {
			t.Fatal(err)
		}
		callerReadsBatchKeptFor(t, cfg, 3*time.Hour)
	})
}

func callerReadsBatchKeptFor(t *testing.T, cfg *config.Config, want time.Duration) {
	t.Helper()
	up := startHookUpstream(t, 0)
	srv, ks, _ := newCallerAPITestServerWith(t, up.URL, cfg)
	key, raw := ks.Create("orgA-retention", "alice", nil, nil, map[string]string{"org_id": "org-a"})
	key.KeyType = "internal"
	code, id := callerIdemSubmit(t, srv, raw, callerIdemBody, "")
	if code != http.StatusAccepted {
		t.Fatalf("submit = %d", code)
	}
	callerIdemAwait(t, srv, raw, id, func(s string) bool { return s == "completed" })

	type batchTimes struct {
		CompletedAt time.Time `json:"completed_at"`
		ExpiresAt   time.Time `json:"expires_at"`
	}
	read := func(method, path string, into any) {
		t.Helper()
		w := callerAPIReq(t, srv, method, path, raw, nil)
		if err := json.Unmarshal(w.Body.Bytes(), into); w.Code != http.StatusOK || err != nil {
			t.Fatalf("%s %s = %d, %v: %s", method, path, w.Code, err, w.Body)
		}
	}
	var one batchTimes
	var list struct {
		Data []batchTimes `json:"data"`
	}
	read(http.MethodGet, "/v1/batches/"+id, &one)
	read(http.MethodGet, "/v1/batches", &list)
	if one.ExpiresAt.Sub(one.CompletedAt) != want {
		t.Fatalf("completed %s, expires %s; want %s later", one.CompletedAt, one.ExpiresAt, want)
	}
	if len(list.Data) != 1 || !list.Data[0].ExpiresAt.Equal(one.ExpiresAt) {
		t.Fatalf("the listing says %+v, want %s", list.Data, one.ExpiresAt)
	}
}

// Batches take the time at the start, so a reload does not change it, and
// GET /-/config says what is in use.
func TestConfigShowsTheRetentionInUseAfterAReload(t *testing.T) {
	srv := r7ConfigServer(t, func(cfg *config.Config) { cfg.Batches.ResultRetention = 2 * time.Hour })
	srv.configPath = filepath.Join(t.TempDir(), "config.yaml")
	text := "admin:\n  token: " + r7ConfigAdmin + "\nbatches:\n  result_retention: 48h\n"
	if err := os.WriteFile(srv.configPath, []byte(text), 0o600); err != nil {
		t.Fatal(err)
	}
	if w := serve(srv, "POST", "/-/reload", "", "Bearer "+r7ConfigAdmin); w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"reloaded"`) {
		t.Fatalf("reload = %d %s", w.Code, w.Body)
	}
	if out, _ := r7GetConfig(t, srv); !strings.Contains(string(out["batch"]), `"result_retention_s":7200`) {
		t.Fatalf("after the reload: %s, want the 2 hours in use", out["batch"])
	}
}

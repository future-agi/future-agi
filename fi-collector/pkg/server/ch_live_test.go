package server

import (
	"fmt"
	"net/url"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/chwriter"
)

// liveClickHouseEnv holds the validated loopback ClickHouse endpoint for live
// server integration tests. Without FI_LIVE_STAGE they skip; with it, a missing
// or invalid prerequisite fails the test instead of skipping.
type liveClickHouseEnv struct {
	origin string
	suffix string
}

func requireLiveClickHouseEnv(t *testing.T) *liveClickHouseEnv {
	t.Helper()
	if os.Getenv("FI_LIVE_STAGE") == "" {
		t.Skip("set FI_LIVE_STAGE=ci with FI_LIVE_CH_URL for the real ClickHouse tests")
	}
	origin := os.Getenv("FI_LIVE_CH_URL")
	if origin == "" {
		t.Fatal("FI_LIVE_STAGE is set: FI_LIVE_CH_URL is required (not skipping)")
	}
	u, err := url.Parse(origin)
	if err != nil || u.Scheme != "http" || u.Hostname() != "127.0.0.1" || u.Port() == "" || u.User != nil || u.RawQuery != "" {
		t.Fatal("ClickHouse integration requires an explicit loopback ClickHouse HTTP origin")
	}
	return &liveClickHouseEnv{origin: origin, suffix: fmt.Sprint(time.Now().UnixNano())}
}

func (e *liveClickHouseEnv) writer(t *testing.T, db, user, password string) *chwriter.Writer {
	t.Helper()
	if user == "" {
		user, password = observedTestCredentials()
	}
	w, err := chwriter.New(chwriter.Config{URL: e.origin, Database: db, Table: "spans", Username: user, Password: password,
		MaxRetries: 1, InitialBackoff: 10 * time.Millisecond, RequestTimeout: 10 * time.Second,
		DeadLetterFile: filepath.Join(t.TempDir(), db+"-dlq.jsonl")})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { w.Close() })
	return w
}

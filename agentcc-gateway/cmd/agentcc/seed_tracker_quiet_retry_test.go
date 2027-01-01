package main

// OME-1159 (gwdurable4): (a) the node's own budgets (the node tracker) are
// seeded by the same start-up spend seed as the org budgets, so until it
// succeeds a blocking node level fails closed (503 budget_state_unavailable)
// instead of counting from zero; (b) the seed's retries warn once, then log
// quietly, each line naming the next retry, and never the control plane's
// response body.

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/logspool"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The node's $5 monthly org budget, already over by the $6 the control plane
// recorded for one org; the calling org sets no budget of its own, so only
// the node tracker can refuse.
func TestOME1159NodeTrackerBudgetFailsClosedUntilTheSeedSucceeds(t *testing.T) {
	url, asked, served := refusingControlPlane(t, 2)
	// Before the control plane closes (cleanups run last first), let the seed
	// read the summary and return, so a failed run leaves no seed retrying
	// in the background (and logging) into later tests.
	t.Cleanup(func() {
		for deadline := time.Now().Add(30 * time.Second); served.Load() == 0 && time.Now().Before(deadline); {
			time.Sleep(50 * time.Millisecond)
		}
	})
	cfg := config.DefaultConfig()
	cfg.ControlPlane.URL = url
	cfg.Budgets = config.BudgetsConfig{Enabled: true, DefaultPeriod: "monthly", Org: &config.BudgetLevelConfig{Limit: 5}}
	tenants := tenant.NewStore()
	tenants.Set(failClosedFreeOrg, &tenant.OrgConfig{})
	plugin, tracker := buildBudgetPlugin(cfg, tenants, nil)
	if plugin == nil || tracker == nil {
		t.Fatal("no budget plugin or node tracker with the node's budgets on")
	}
	// As main does: the hold is set before the first request can arrive.
	plugin.RequireSpendSeed()
	go seedBudgetSpend(cfg, tenants, plugin, tracker, nil, nil, nil)
	check := func() (int, string) {
		if err := plugin.ProcessRequest(context.Background(), failClosedRequest(failClosedFreeOrg)).Error; err != nil {
			return err.Status, err.Code
		}
		return http.StatusOK, ""
	}

	waitFor(t, "the seed's first attempt", 5*time.Second, func() bool { return asked.Load() >= 1 })
	if served.Load() != 0 {
		t.Fatal("the control plane answered before it was meant to")
	}
	if status, code := check(); status != http.StatusServiceUnavailable || code != "budget_state_unavailable" {
		t.Fatalf("node budget before the seed: %d %s, want 503 budget_state_unavailable (an exhausted node budget counts from zero and admits again)", status, code)
	}
	waitFor(t, "the seeded node budget refusing 429 budget_exceeded", 20*time.Second, func() bool {
		status, code := check()
		return status == http.StatusTooManyRequests && code == "budget_exceeded"
	})
	if served.Load() == 0 {
		t.Fatal("refused as over budget before the control plane answered")
	}
}

// seedLogCapture records every log line whose message starts "spend seed"
// while it is the default logger.
type seedLogCapture struct {
	mu    sync.Mutex
	lines []map[string]any
	// changed is closed when a line is captured (await waits on it).
	changed chan struct{}
}

func (c *seedLogCapture) Write(b []byte) (int, error) {
	for _, raw := range bytes.Split(bytes.TrimSpace(b), []byte("\n")) {
		var line map[string]any
		if json.Unmarshal(raw, &line) != nil {
			continue
		}
		if msg, _ := line["msg"].(string); strings.HasPrefix(msg, "spend seed") {
			c.mu.Lock()
			c.lines = append(c.lines, line)
			if c.changed != nil {
				close(c.changed)
				c.changed = nil
			}
			c.mu.Unlock()
		}
	}
	return len(b), nil
}

func (c *seedLogCapture) snapshot() []map[string]any {
	c.mu.Lock()
	defer c.mu.Unlock()
	return append([]map[string]any(nil), c.lines...)
}

// await returns the first captured line that match accepts, waiting for each
// new line rather than polling on a schedule. backstop only ends a seed that
// never logs it: set it well above any expected wait, so a loaded machine is
// not a failure.
func (c *seedLogCapture) await(t *testing.T, what string, backstop time.Duration, match func(map[string]any) bool) map[string]any {
	t.Helper()
	timer := time.NewTimer(backstop)
	defer timer.Stop()
	for seen := 0; ; {
		c.mu.Lock()
		for ; seen < len(c.lines); seen++ {
			if match(c.lines[seen]) {
				line := c.lines[seen]
				c.mu.Unlock()
				return line
			}
		}
		if c.changed == nil {
			c.changed = make(chan struct{})
		}
		changed := c.changed
		c.mu.Unlock()
		select {
		case <-changed:
		case <-timer.C:
			t.Fatalf("%s: not logged within the %s backstop", what, backstop)
		}
	}
}

// A control plane down for six attempts: the first failure warns, the next
// five log at INFO, every failure line names the attempt and the next retry
// and none carries the response body; the success says after how many.
func TestOME1159SeedRetryWarnsOnceThenQuietly(t *testing.T) {
	if testing.Short() {
		t.Skip("waits out six seed attempts")
	}
	const bodyMarker = "ome1159-synthetic-response-body"
	// Only this test's seed sends the token. Another client, such as a seed left
	// over from a test that had the same port, gets a 404 and is not counted.
	token := fmt.Sprintf("%s-%d", t.Name(), time.Now().UnixNano())
	var asked, served atomic.Int64
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+token {
			http.NotFound(w, r)
			return
		}
		if asked.Add(1) <= 6 {
			w.WriteHeader(http.StatusServiceUnavailable)
			fmt.Fprint(w, bodyMarker)
			return
		}
		fmt.Fprintf(w, `{"status":true,"result":{"period":"monthly","period_start":%q,"orgs":{}}}`,
			logspool.PeriodStart("monthly", time.Now()).Format(time.RFC3339))
		served.Add(1)
	}))
	t.Cleanup(srv.Close)

	capture := &seedLogCapture{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(capture, &slog.HandlerOptions{Level: slog.LevelDebug})))
	t.Cleanup(func() { slog.SetDefault(prev) })

	cfg := config.DefaultConfig()
	cfg.ControlPlane.URL = srv.URL
	cfg.ControlPlane.AdminToken = token
	cfg.Budgets = config.BudgetsConfig{Enabled: true, DefaultPeriod: "monthly", Org: &config.BudgetLevelConfig{Limit: 5}}
	tenants := tenant.NewStore()
	plugin, tracker := buildBudgetPlugin(cfg, tenants, nil)
	go seedBudgetSpend(cfg, tenants, plugin, tracker, nil, nil, nil)
	waitFor(t, "the seed reading the summary after six failures", 90*time.Second, func() bool { return served.Load() >= 1 })
	waitFor(t, "the seed's success line", 5*time.Second, func() bool {
		for _, l := range capture.snapshot() {
			if msg, _ := l["msg"].(string); strings.HasPrefix(msg, "spend seed succeeded") {
				return true
			}
		}
		return false
	})

	lines := capture.snapshot()
	var failures, warns int
	var succeeded string
	for _, l := range lines {
		msg, _ := l["msg"].(string)
		level, _ := l["level"].(string)
		raw, _ := json.Marshal(l)
		if strings.Contains(string(raw), bodyMarker) {
			t.Errorf("a seed log line carries the control plane's response body: %s", raw)
		}
		// This test's control plane always answers. A seed whose control
		// plane is gone (another test's, still retrying in the background
		// after it ended) logs "unreachable" lines into the shared default
		// logger: they are not this seed's. Nor is a 404, which only a client
		// without this test's token gets.
		if l["error_class"] == "unreachable" || l["status"] == float64(http.StatusNotFound) {
			continue
		}
		if level == "WARN" || level == "ERROR" {
			warns++
		}
		if strings.HasPrefix(msg, "spend seed succeeded") {
			if succeeded == "" || msg == "spend seed succeeded after 7 attempts" {
				succeeded = msg
			}
			continue
		}
		if !strings.HasPrefix(msg, "spend seed failed") {
			continue
		}
		failures++
		if !strings.Contains(msg, "next retry in ") || l["next_retry"] == nil || l["attempt"] == nil {
			t.Errorf("a seed failure line does not name the attempt and the next retry: %s", raw)
		}
		if failures == 1 && (level != "ERROR" || !strings.HasPrefix(msg, "spend seed failed: control plane unreachable; ") || !strings.Contains(msg, "org budgets fail closed until it succeeds (attempt 1, next retry in ")) {
			t.Errorf("the first seed failure: %s, want an ERROR \"spend seed failed: control plane unreachable\" naming attempt 1 and the next retry", raw)
		}
	}
	if failures != 6 {
		t.Errorf("%d seed failure lines for six failed attempts, want 6: %v", failures, lines)
	}
	if warns != 1 {
		t.Errorf("%d WARN/ERROR seed lines over six failures within a minute, want exactly 1 (the first): %v", warns, lines)
	}
	if succeeded != "spend seed succeeded after 7 attempts" {
		t.Errorf("success line %q, want \"spend seed succeeded after 7 attempts\"", succeeded)
	}
}

// Over an hour of failures 30 s apart: an ERROR for the first, then at most
// one every five minutes; every line names the next retry and the HTTP status
// but never the response body.
func TestOME1159SeedRetryWarnsAtMostOncePerFiveMinutes(t *testing.T) {
	capture := &seedLogCapture{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(capture, &slog.HandlerOptions{Level: slog.LevelDebug})))
	t.Cleanup(func() { slog.SetDefault(prev) })

	clock := time.Date(2026, 11, 29, 12, 0, 0, 0, time.UTC)
	l := &seedRetryLog{now: func() time.Time { return clock }}
	err := &tenant.SpendSyncStatusError{StatusCode: http.StatusBadGateway, Body: "ome1159-synthetic-response-body"}
	for attempt := 1; attempt <= 120; attempt++ {
		l.failed(attempt, seedMaxBackoff, err)
		clock = clock.Add(seedMaxBackoff)
	}
	var warns []float64
	lines := capture.snapshot()
	if len(lines) != 120 {
		t.Fatalf("%d lines for 120 failures", len(lines))
	}
	for _, line := range lines {
		raw, _ := json.Marshal(line)
		if strings.Contains(string(raw), "ome1159-synthetic") || line["status"] != float64(http.StatusBadGateway) || line["error_class"] != "status" {
			t.Fatalf("seed failure line %s: want status 502 and error_class status, no body", raw)
		}
		if !strings.Contains(line["msg"].(string), "next retry in 30s") {
			t.Fatalf("seed failure line %s does not name the next retry", raw)
		}
		if line["level"] == "ERROR" {
			if !strings.HasPrefix(line["msg"].(string), "spend seed failed: control plane unreachable; ") || line["reason"] != "control_plane_unreachable" {
				t.Fatalf("seed ERROR line %s: want \"spend seed failed: control plane unreachable\" and reason control_plane_unreachable", raw)
			}
			warns = append(warns, line["attempt"].(float64))
		} else if line["level"] != "INFO" {
			t.Fatalf("seed failure line %s: want ERROR or INFO", raw)
		}
	}
	// 30 s apart: attempts 1, 11, 21, ... log ERROR (every five minutes).
	want := []float64{1, 11, 21, 31, 41, 51, 61, 71, 81, 91, 101, 111}
	if fmt.Sprint(warns) != fmt.Sprint(want) {
		t.Fatalf("ERROR on attempts %v, want %v (the first, then once per five minutes)", warns, want)
	}
}

func TestOME1159SeedErrorClassIsValueFree(t *testing.T) {
	for _, tc := range []struct {
		err    error
		class  string
		status int
	}{
		{&tenant.SpendSyncStatusError{StatusCode: 503, Body: "x"}, "status", 503},
		{fmt.Errorf("spend sync: control plane unreachable: %w", &url.Error{Op: "Get", URL: "http://cp.invalid", Err: errors.New("refused")}), "unreachable", 0},
		{fmt.Errorf("spend sync: control plane unreachable: %w", &url.Error{Op: "Get", URL: "http://cp.invalid", Err: context.DeadlineExceeded}), "timeout", 0},
		{errors.New("spend sync: parsing response: unexpected EOF"), "bad_response", 0},
		{errors.New("spend sync: response status=false"), "bad_response", 0},
		{errors.New("building spend sync request: bad"), "other", 0},
	} {
		if class, status := seedErrorClass(tc.err); class != tc.class || status != tc.status {
			t.Errorf("seedErrorClass(%v) = %s %d, want %s %d", tc.err, class, status, tc.class, tc.status)
		}
	}
}

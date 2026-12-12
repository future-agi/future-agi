package main

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
)

// Historical spend alone exhausts this budget. The small chat requests while
// the background seed finishes cannot spend the limit within the timeout.
func TestOrgBudgetCountsStartupSpendWithoutGlobalBudgets(t *testing.T) {
	const orgs = `{"org-local":{"budgets":{"enabled":true,"org_limit":100,"hard_limit":true}}}`
	const spend = `{"org-local":{"total_spend":100}}`
	g := startOrgIPACLGateway(t, "", orgs, spend, false)

	for deadline := time.Now().Add(5 * time.Second); ; time.Sleep(50 * time.Millisecond) {
		code, body := orgChat(g.url, "sk-org-local-0001")
		if code == http.StatusTooManyRequests && strings.Contains(body, "org_budget_exceeded") {
			return
		}
		if code != http.StatusOK || time.Now().After(deadline) {
			t.Fatalf("with $100 in historical spend: got %d %s, want 429 org_budget_exceeded", code, body)
		}
	}
}

// An org's own budgets apply whether or not the global budgets are enabled.
// The gateway runs as built (its main, in a child process) with budgets left
// out of its config file, so the global levels are off, and loads org-local's
// settings from a fake control plane: a hard org limit of one micro-dollar.
// A request is admitted and its spend counted, after which the org's requests
// are refused.
func TestOrgBudgetAppliesWithGlobalBudgetsDisabled(t *testing.T) {
	const orgs = `{"org-local":{"budgets":` +
		`{"enabled":true,"org_limit":0.000001,"hard_limit":true}}}`
	g := startOrgIPACLGateway(t, "", orgs, "{}", false)

	// The org settings land in the store just after they are served, and the
	// first admitted request has to be counted before the limit is reached.
	admitted := false
	code, body := 0, ""
	for deadline := time.Now().Add(5 * time.Second); time.Now().Before(deadline); time.Sleep(50 * time.Millisecond) {
		code, body = orgChat(g.url, "sk-org-local-0001")
		if code == http.StatusOK {
			admitted = true
			continue
		}
		break
	}
	if !admitted {
		t.Fatalf("no request was admitted before the limit: got %d %s", code, body)
	}
	if code != http.StatusTooManyRequests || !strings.Contains(body, "org_budget_exceeded") {
		t.Errorf("after spending past the org limit: got %d %s, want 429 org_budget_exceeded", code, body)
	}
}

// Each org's shorter-period counter is seeded at startup from spend in its own
// period (not skipped to zero and not over-seeded from month-to-date spend).
func TestOrgBudgetStartupSeedsShorterPeriodFromOwnSpend(t *testing.T) {
	provider := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, `{"id":"x","object":"chat.completion","created":1,"model":"gpt-4o",`+
			`"choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],`+
			`"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`)
	}))
	t.Cleanup(provider.Close)

	var (
		orgsServed    atomic.Bool
		monthlyServed atomic.Bool
		dailyServed   atomic.Bool
		mu            sync.Mutex
	)
	periodCounts := make(map[string]int)
	backend := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/agentcc/org-configs/bulk/":
			fmt.Fprint(w, `{"status":true,"result":{`+
				`"org-exhausted":{"budgets":{"enabled":true,"default_period":"monthly","org_limit":10,"org_period":"daily","hard_limit":true}},`+
				`"org-under":{"budgets":{"enabled":true,"default_period":"monthly","org_limit":10,"org_period":"daily","hard_limit":true}}}}`)
			orgsServed.Store(true)
		case "/agentcc/api-keys/bulk/":
			fmt.Fprint(w, `{"status":true,"result":[]}`)
		case "/agentcc/spend-summary/":
			period := r.URL.Query().Get("period")
			mu.Lock()
			periodCounts[period]++
			mu.Unlock()
			start := budgetpkg.PeriodStart(period, time.Now().UTC()).Format(time.RFC3339)
			switch period {
			case "monthly":
				monthlyServed.Store(true)
				fmt.Fprint(w, `{"status":true,"result":{"period":"monthly","period_start":"`+start+`","orgs":{"org-exhausted":{"total_spend":200},"org-under":{"total_spend":200}}}}`)
			case "daily":
				dailyServed.Store(true)
				fmt.Fprint(w, `{"status":true,"result":{"period":"daily","period_start":"`+start+`","orgs":{"org-exhausted":{"total_spend":10},"org-under":{"total_spend":4}}}}`)
			default:
				fmt.Fprint(w, `{"status":true,"result":{"period":"`+period+`","period_start":"`+start+`","orgs":{}}}`)
			}
		default:
			fmt.Fprint(w, `{}`)
		}
	}))
	t.Cleanup(backend.Close)

	port := freePort(t)
	cfgPath := filepath.Join(t.TempDir(), "gateway.yaml")
	cfg := fmt.Sprintf(`server:
  host: 127.0.0.1
  port: %d
providers:
  openai:
    base_url: %s
    api_key: fake
    api_format: openai
    models: [gpt-4o]
ip_acl:
  enabled: false
auth:
  enabled: true
  keys:
    - name: exhausted
      key: sk-org-exhausted-0001
      owner: test
      key_type: internal
      metadata:
        org_id: org-exhausted
    - name: under
      key: sk-org-under-0001
      owner: test
      key_type: internal
      metadata:
        org_id: org-under
control_plane:
  url: %s
  sync_on_startup: true
`, port, provider.URL, backend.URL)
	if err := os.WriteFile(cfgPath, []byte(cfg), 0o600); err != nil {
		t.Fatal(err)
	}

	cmd := exec.Command(os.Args[0], "-config", cfgPath)
	for _, kv := range os.Environ() {
		if !strings.HasPrefix(kv, "AGENTCC_") {
			cmd.Env = append(cmd.Env, kv)
		}
	}
	cmd.Env = append(cmd.Env, runGatewayEnv+"=1", "GORACE="+os.Getenv("GORACE")+" atexit_sleep_ms=0")
	out := &strings.Builder{}
	cmd.Stdout, cmd.Stderr = out, out
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	exited := make(chan struct{})
	go func() {
		_ = cmd.Wait()
		close(exited)
	}()
	t.Cleanup(func() {
		_ = cmd.Process.Kill()
		<-exited
		if t.Failed() {
			t.Logf("gateway output:\n%s", out.String())
		}
	})

	url := fmt.Sprintf("http://127.0.0.1:%d", port)
	deadline := time.Now().Add(15 * time.Second)
	for {
		if resp, err := http.Get(url + "/healthz"); err == nil {
			resp.Body.Close()
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("gateway did not start")
		}
		time.Sleep(20 * time.Millisecond)
	}
	for !orgsServed.Load() || !monthlyServed.Load() || !dailyServed.Load() {
		if time.Now().After(deadline) {
			t.Fatalf("startup sync incomplete: orgs=%v monthly=%v daily=%v", orgsServed.Load(), monthlyServed.Load(), dailyServed.Load())
		}
		time.Sleep(20 * time.Millisecond)
	}

	// org-exhausted has $10 daily spend against a $10 daily hard limit.
	for poll := time.Now().Add(5 * time.Second); ; time.Sleep(50 * time.Millisecond) {
		code, body := orgChat(url, "sk-org-exhausted-0001")
		if code == http.StatusTooManyRequests && strings.Contains(body, "org_budget_exceeded") {
			break
		}
		if code != http.StatusOK || time.Now().After(poll) {
			t.Fatalf("org-exhausted with $10 daily spend: got %d %s, want 429 org_budget_exceeded", code, body)
		}
	}

	// org-under has $200 monthly spend but only $4 daily spend against its $10 daily limit.
	if code, body := orgChat(url, "sk-org-under-0001"); code != http.StatusOK {
		t.Fatalf("org-under with $4 daily spend ($200 monthly): got %d %s, want 200", code, body)
	}

	mu.Lock()
	defer mu.Unlock()
	if periodCounts["monthly"] != 1 || periodCounts["daily"] != 1 || len(periodCounts) != 2 {
		t.Errorf("requested spend-summary periods = %v, want monthly=1 and daily=1 only", periodCounts)
	}
}

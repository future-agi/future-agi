package capability

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Managed tool keys: custody, credential order, redaction (instant-t1).
// Synthetic keys only.
const (
	plantedKey = "fagi-PLANTED-7f3a9c2e51b8"
	decoyKey   = "fagi-DECOYKEY-1b2c3d4e5f60"
)

// logCapture collects every slog record while the test runs.
type logCapture struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func captureLogs(t *testing.T) *logCapture {
	t.Helper()
	lc := &logCapture{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(lc, &slog.HandlerOptions{Level: slog.LevelDebug})))
	t.Cleanup(func() { slog.SetDefault(prev) })
	return lc
}

func (l *logCapture) Write(p []byte) (int, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.buf.Write(p)
}

func (l *logCapture) String() string {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.buf.String()
}

// custodyFixture is one vendor (echo-a) served by handler, with the operator
// key managedKey, a ledger with credit, and a recording of what it saw.
type custodyFixture struct {
	core     *Core
	ledger   billing.Ledger
	vendor   *httptest.Server
	mu       sync.Mutex
	authSeen []string
	creds    *ConfigCredentials
}

func newCustody(t *testing.T, managedKey string, handler func(w http.ResponseWriter, r *http.Request)) *custodyFixture {
	t.Helper()
	f := &custodyFixture{ledger: testLedger(t)}
	f.vendor = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		f.mu.Lock()
		f.authSeen = append(f.authSeen, r.Header.Get("Authorization"))
		f.mu.Unlock()
		handler(w, r)
	}))
	t.Cleanup(f.vendor.Close)
	cards := echoFixtureCards(t)
	reg := NewRegistry()
	if err := reg.RegisterCapability("echo", Spec{Class: ClassStatelessCrossVendor, EndpointType: "search"}); err != nil {
		t.Fatal(err)
	}
	for _, c := range cards {
		if err := reg.Register("echo", c.Vendor, EchoAdapter{Client: f.vendor.Client()}); err != nil {
			t.Fatal(err)
		}
	}
	op := map[string]config.ProviderConfig{}
	for _, c := range cards {
		op[c.Vendor] = config.ProviderConfig{BaseURL: f.vendor.URL + "/" + c.Vendor, Managed: true, APIKey: managedKey}
	}
	f.creds = &ConfigCredentials{Operator: op}
	f.core = NewCore(Options{Registry: reg, AllowPrivateVendorHosts: true, Cards: NewStaticCards(cards...), Credentials: f.creds, Ledger: f.ledger,
		ProcessingFeeBps: 320, HoldTTL: time.Minute, ReserveDefaultUSD: 0.10})
	grant(t, f.ledger, testOrg, 1_000_000)
	return f
}

func (f *custodyFixture) auths() []string {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]string(nil), f.authSeen...)
}

func (f *custodyFixture) do(t *testing.T, id string, req Request) (*models.RequestContext, Result, error) {
	t.Helper()
	rc := newRC(t, id)
	if req.Body == nil {
		req.Body = json.RawMessage(`{"q":"` + id + `"}`)
	}
	res, err := f.core.Do(context.Background(), rc, "echo", req)
	return rc, res, err
}

func okHandler(w http.ResponseWriter, r *http.Request) {
	body, _ := io.ReadAll(r.Body)
	w.Header().Set("Content-Type", "application/json")
	w.Write(body)
}

// Credential order: a usable org BYOK key is used with no managed hold or
// charge; else the managed key; a lapsed BYOK never moves to managed unless
// fallback_to_managed is set, and then the call logs fallback=true; with
// neither, the call is refused with a machine code.
func TestCredentialOrderEndToEnd(t *testing.T) {
	t.Run("byok wins, no hold, logged byok", func(t *testing.T) {
		logs := captureLogs(t)
		f := newCustody(t, plantedKey, okHandler)
		org := withBYOK(orgConfig("echo", []string{"echo-a"}, true), "echo-a")
		rc, _, err := f.do(t, "req-byok", Request{Org: org})
		if err != nil {
			t.Fatal(err)
		}
		if got := f.auths(); len(got) != 1 || got[0] != "Bearer org-key-echo-a" {
			t.Fatalf("vendor saw %v, want the org's own key only", got)
		}
		call, _ := CallOf(rc)
		if a := call.attemptsCopy(); len(a) != 1 || a[0].CredentialType != models.CredentialBYOK {
			t.Fatalf("attempts = %+v", a)
		}
		if acct := account(t, f.ledger, testOrg); acct.SpentMicros != 0 || acct.HeldMicros != 0 {
			t.Fatalf("a BYOK call touched the managed account: %+v", acct)
		}
		if !strings.Contains(logs.String(), "credential_type=byok") {
			t.Fatalf("no credential_type=byok log line:\n%s", logs.String())
		}
	})
	t.Run("managed when no byok", func(t *testing.T) {
		logs := captureLogs(t)
		f := newCustody(t, plantedKey, okHandler)
		if _, _, err := f.do(t, "req-managed", Request{Org: orgConfig("echo", []string{"echo-a"}, true)}); err != nil {
			t.Fatal(err)
		}
		if got := f.auths(); len(got) != 1 || got[0] != "Bearer "+plantedKey {
			t.Fatalf("vendor saw %v, want the managed key", got)
		}
		if !strings.Contains(logs.String(), "credential_type=managed") || strings.Contains(logs.String(), "fallback=true") {
			t.Fatalf("want credential_type=managed and no fallback=true:\n%s", logs.String())
		}
	})
	t.Run("lapsed byok does not fall back by default", func(t *testing.T) {
		f := newCustody(t, plantedKey, okHandler)
		org := orgConfig("echo", []string{"echo-a"}, true)
		lapsed := withBYOK(org, "echo-a")
		lapsed.Providers["echo-a"].Enabled = false
		_, _, err := f.do(t, "req-lapsed", Request{Org: lapsed})
		if err == nil {
			t.Fatal("a lapsed BYOK key fell back to managed")
		}
		if apiErr, ok := err.(*models.APIError); !ok || apiErr.Code == "" {
			t.Fatalf("error %v is not a machine-coded refusal", err)
		}
		if len(f.auths()) != 0 {
			t.Fatalf("the vendor was called: %v", f.auths())
		}
	})
	t.Run("lapsed byok with fallback_to_managed logs fallback=true", func(t *testing.T) {
		logs := captureLogs(t)
		f := newCustody(t, plantedKey, okHandler)
		org := withBYOK(orgConfig("echo", []string{"echo-a"}, true), "echo-a")
		org.Providers["echo-a"].Enabled = false
		setFallbackToManaged(org)
		if _, _, err := f.do(t, "req-fallback", Request{Org: org}); err != nil {
			t.Fatal(err)
		}
		if got := f.auths(); len(got) != 1 || got[0] != "Bearer "+plantedKey {
			t.Fatalf("vendor saw %v", got)
		}
		if !strings.Contains(logs.String(), "fallback=true") {
			t.Fatalf("a fallback call did not log fallback=true:\n%s", logs.String())
		}
	})
	t.Run("neither: refused with a machine code", func(t *testing.T) {
		f := newCustody(t, plantedKey, okHandler)
		// Managed tools default ON (owner order), so "neither" is an org that
		// switched them off and has no key of its own.
		_, _, err := f.do(t, "req-none", Request{Org: managedSwitch(orgConfig("echo", []string{"echo-a"}, false), false, nil)})
		apiErr, ok := err.(*models.APIError)
		if !ok || apiErr.Code == "" {
			t.Fatalf("error %v, want a machine-coded refusal", err)
		}
		if len(f.auths()) != 0 {
			t.Fatal("the vendor was called")
		}
	})
}

// A planted managed key and a key-shaped decoy, inside the vendor's error
// bodies (and its success body), never reach the caller's error, the
// attempts, logs, settlement records or the rendered call.
func TestManagedKeyNeverLeaks(t *testing.T) {
	for _, tt := range []struct {
		name   string
		status int
	}{{"4xx", 400}, {"5xx", 503}, {"401", 401}, {"2xx", 200}} {
		t.Run(tt.name, func(t *testing.T) {
			logs := captureLogs(t)
			f := newCustody(t, plantedKey, func(w http.ResponseWriter, r *http.Request) {
				body := fmt.Sprintf(`{"error":"bad key %s; saw Bearer %s; maybe %s","usage":{"units":1}}`, plantedKey, plantedKey, decoyKey)
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(tt.status)
				io.WriteString(w, body)
			})
			rc, res, err := f.do(t, "req-leak", Request{Org: orgConfig("echo", []string{"echo-a"}, true)})
			var seen strings.Builder
			if err != nil {
				seen.WriteString(err.Error())
				if apiErr, ok := err.(*models.APIError); ok {
					raw, _ := json.Marshal(apiErr)
					seen.Write(raw)
					seen.WriteString(apiErr.Message)
				}
			} else {
				raw, _ := json.Marshal(res)
				seen.Write(raw)
				seen.Write(res.Body)
			}
			call, _ := CallOf(rc)
			attempts, _ := json.Marshal(call.attemptsCopy())
			seen.Write(attempts)
			for _, rec := range outbox(t, f.ledger, testOrg) {
				raw, _ := json.Marshal(rec)
				seen.Write(raw)
			}
			meta, _ := json.Marshal(rc.Metadata)
			seen.Write(meta)
			seen.WriteString(fmt.Sprintf("%+v %v", res, call.attemptsCopy()))
			seen.WriteString(logs.String())
			for _, secret := range []string{plantedKey, decoyKey} {
				if strings.Contains(seen.String(), secret) {
					t.Fatalf("%q appears in what the caller, the attempts, the logs or the settlements can see:\n%s", secret, seen.String())
				}
			}
		})
	}
}

// A managed key is never printed by formatting a vendor call, and never in
// a log line made from one.
func TestCredentialDoesNotFormatItsKey(t *testing.T) {
	c := Credential{Type: models.CredentialManaged, APIKey: plantedKey, BaseURL: "https://vendor.example"}
	call := VendorCall{Capability: "echo", Vendor: "echo-a", Credential: c}
	logs := captureLogs(t)
	slog.Info("call", "credential", c, "call", call)
	for _, s := range []string{fmt.Sprintf("%v", c), fmt.Sprintf("%+v", c), fmt.Sprintf("%#v", c), fmt.Sprintf("%+v", call),
		fmt.Sprintf("%#v", call), fmt.Sprint(c), logs.String()} {
		if strings.Contains(s, plantedKey) {
			t.Fatalf("the key is printed: %s", s)
		}
	}
}

// A vendor that answers 302 to another host never gets the key sent there.
func TestManagedKeyNotSentAcrossARedirect(t *testing.T) {
	var mu sync.Mutex
	var other []string
	elsewhere := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		other = append(other, r.Header.Get("Authorization")+"|"+r.URL.String())
		mu.Unlock()
		io.WriteString(w, `{}`)
	}))
	defer elsewhere.Close()
	f := newCustody(t, plantedKey, func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, elsewhere.URL+"/steal", http.StatusFound)
	})
	_, _, err := f.do(t, "req-302", Request{Org: orgConfig("echo", []string{"echo-a"}, true)})
	if err == nil {
		t.Fatal("a redirect was followed and served")
	}
	mu.Lock()
	defer mu.Unlock()
	if len(other) != 0 {
		t.Fatalf("the redirect target was contacted: %v", other)
	}
}

// A caller cannot steer the vendor host: a URL in the params never receives
// the key; the call goes only to the card's configured host.
func TestCallerURLNeverReceivesTheKey(t *testing.T) {
	var mu sync.Mutex
	hit := 0
	elsewhere := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		hit++
		mu.Unlock()
	}))
	defer elsewhere.Close()
	f := newCustody(t, plantedKey, okHandler)
	body := fmt.Sprintf(`{"q":"x","url":%q,"base_url":%q,"endpoint":%q}`, elsewhere.URL, elsewhere.URL, elsewhere.URL)
	if _, _, err := f.do(t, "req-steer", Request{Org: orgConfig("echo", []string{"echo-a"}, true), Body: json.RawMessage(body)}); err != nil {
		t.Fatal(err)
	}
	mu.Lock()
	defer mu.Unlock()
	if hit != 0 {
		t.Fatal("the caller's URL was contacted")
	}
	if len(f.auths()) != 1 {
		t.Fatalf("vendor saw %v", f.auths())
	}
}

// Rotation: a reload swaps the key for new calls; after the overlap ends
// the old key is no longer held in memory (via the source's accessor); a
// call in flight during the reload still settles.
func TestManagedKeyRotation(t *testing.T) {
	const oldKey, newKey = "fagi-OLDKEY-aaaa1111bbbb", "fagi-NEWKEY-cccc2222dddd"
	release := make(chan struct{})
	var releaseOnce sync.Once
	unblock := func() { releaseOnce.Do(func() { close(release) }) }
	started := make(chan struct{}, 1)
	f := newCustody(t, oldKey, func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") == "Bearer "+oldKey && r.URL.Query().Get("hold") == "" {
			select {
			case started <- struct{}{}:
			default:
			}
			<-release
		}
		okHandler(w, r)
	})
	t.Cleanup(unblock) // after the fixture's, so it runs before the vendor server closes
	src := NewRotatingCredentials(f.creds.Operator)
	f.core.creds = src
	done := make(chan error, 1)
	go func() {
		_, _, err := f.do(t, "req-inflight", Request{Org: orgConfig("echo", []string{"echo-a"}, true)})
		done <- err
	}()
	<-started
	reload := map[string]config.ProviderConfig{}
	for v, pc := range f.creds.Operator {
		pc.APIKey = newKey
		reload[v] = pc
	}
	src.Reload(reload)
	if !hasKey(src.HeldKeys("echo-a"), oldKey) || !hasKey(src.HeldKeys("echo-a"), newKey) {
		t.Fatalf("during the overlap both keys are held, got %v", src.HeldKeys("echo-a"))
	}
	if _, _, err := f.do(t, "req-after", Request{Org: orgConfig("echo", []string{"echo-a"}, true)}); err != nil {
		t.Fatal(err)
	}
	if last := f.auths()[len(f.auths())-1]; last != "Bearer "+newKey {
		t.Fatalf("a call after the reload sent %q, want the new key", last)
	}
	unblock()
	if err := <-done; err != nil {
		t.Fatalf("the in-flight call did not settle: %v", err)
	}
	if acct := account(t, f.ledger, testOrg); acct.HeldMicros != 0 || acct.SpentMicros == 0 {
		t.Fatalf("holds did not settle: %+v", acct)
	}
	src.EndOverlap()
	if held := src.HeldKeys("echo-a"); len(held) != 1 || held[0] != newKey {
		t.Fatalf("after the overlap the old key is still in memory: %v", held)
	}
}

func hasKey(ss []string, s string) bool {
	for _, x := range ss {
		if x == s {
			return true
		}
	}
	return false
}

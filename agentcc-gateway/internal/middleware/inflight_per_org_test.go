package middleware

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
)

func reqWithIdentity(method, path string, id auth.Identity) *http.Request {
	r := httptest.NewRequest(method, path, nil)
	ctx := context.WithValue(r.Context(), keyIdentityContextKey{}, id)
	return r.WithContext(ctx)
}

func TestMaxInFlightPerOrgIsolatesOrganizations(t *testing.T) {
	started := make(chan struct{})
	release := make(chan struct{})
	next := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/hold" {
			close(started)
			<-release
		}
		w.WriteHeader(http.StatusOK)
	})

	h := MaxInFlightPerOrg(1, 0, true)(next)

	done := make(chan int, 1)
	go func() {
		rr := httptest.NewRecorder()
		h.ServeHTTP(rr, reqWithIdentity(http.MethodPost, "/v1/hold", auth.Identity{KeyID: "k-a", OrgID: "org-a"}))
		done <- rr.Code
	}()

	select {
	case <-started:
	case <-time.After(2 * time.Second):
		t.Fatal("org-a request never reached handler")
	}

	// Second concurrent request from org-a is shed with 503 org_overloaded.
	rrA := httptest.NewRecorder()
	h.ServeHTTP(rrA, reqWithIdentity(http.MethodPost, "/v1/chat/completions", auth.Identity{KeyID: "k-a2", OrgID: "org-a"}))
	if rrA.Code != http.StatusServiceUnavailable || !strings.Contains(rrA.Body.String(), "org_overloaded") {
		t.Fatalf("second org-a request = %d %s, want 503 org_overloaded", rrA.Code, rrA.Body.String())
	}
	if got := rrA.Header().Get("Retry-After"); got != "1" {
		t.Fatalf("Retry-After = %q, want 1", got)
	}

	// A request from org-b succeeds while org-a is at its cap.
	rrB := httptest.NewRecorder()
	h.ServeHTTP(rrB, reqWithIdentity(http.MethodPost, "/v1/chat/completions", auth.Identity{KeyID: "k-b", OrgID: "org-b"}))
	if rrB.Code != http.StatusOK {
		t.Fatalf("org-b request = %d %s, want 200", rrB.Code, rrB.Body.String())
	}

	// Health probes and control-plane routes are never shed.
	rrHealth := httptest.NewRecorder()
	h.ServeHTTP(rrHealth, reqWithIdentity(http.MethodGet, "/healthz", auth.Identity{KeyID: "k-a", OrgID: "org-a"}))
	if rrHealth.Code != http.StatusOK {
		t.Fatalf("healthz = %d, want 200", rrHealth.Code)
	}

	close(release)
	if code := <-done; code != http.StatusOK {
		t.Fatalf("org-a held request = %d, want 200", code)
	}

	// Once org-a finishes, its slot is released and a new request succeeds.
	rrAfter := httptest.NewRecorder()
	h.ServeHTTP(rrAfter, reqWithIdentity(http.MethodPost, "/v1/chat/completions", auth.Identity{KeyID: "k-a", OrgID: "org-a"}))
	if rrAfter.Code != http.StatusOK {
		t.Fatalf("org-a after release = %d %s, want 200", rrAfter.Code, rrAfter.Body.String())
	}
}

func TestMaxInFlightPerOrgCapsOrglessKeysByKeyID(t *testing.T) {
	started := make(chan struct{})
	release := make(chan struct{})
	next := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/hold" {
			close(started)
			<-release
		}
		w.WriteHeader(http.StatusOK)
	})

	h := MaxInFlightPerOrg(1, 0, true)(next)
	done := make(chan int, 1)
	go func() {
		rr := httptest.NewRecorder()
		h.ServeHTTP(rr, reqWithIdentity(http.MethodPost, "/v1/hold", auth.Identity{KeyID: "key-1"}))
		done <- rr.Code
	}()
	select {
	case <-started:
	case <-time.After(2 * time.Second):
		t.Fatal("key-1 request never reached handler")
	}

	rrSame := httptest.NewRecorder()
	h.ServeHTTP(rrSame, reqWithIdentity(http.MethodPost, "/v1/chat/completions", auth.Identity{KeyID: "key-1"}))
	if rrSame.Code != http.StatusServiceUnavailable {
		t.Fatalf("same orgless key = %d, want 503", rrSame.Code)
	}

	rrOther := httptest.NewRecorder()
	h.ServeHTTP(rrOther, reqWithIdentity(http.MethodPost, "/v1/chat/completions", auth.Identity{KeyID: "key-2"}))
	if rrOther.Code != http.StatusOK {
		t.Fatalf("other orgless key = %d, want 200", rrOther.Code)
	}

	close(release)
	<-done
}

// A tenant alone has every slot. Once the gateway is full, it gets no more, and
// each other tenant still gets its share.
func TestMaxInFlightPerOrgAppliesOnlyWhenFull(t *testing.T) {
	const maxInFlight, share = 8, 2
	release := make(chan struct{})
	entered := make(chan struct{}, 2*maxInFlight)
	h := MaxInFlightPerOrg(share, maxInFlight, false)(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		entered <- struct{}{}
		<-release
		w.WriteHeader(http.StatusOK)
	}))
	codes := make(chan int, 2*maxInFlight)
	hold := func(id auth.Identity) {
		t.Helper()
		go func() {
			rr := httptest.NewRecorder()
			h.ServeHTTP(rr, reqWithIdentity(http.MethodPost, "/v1/chat/completions", id))
			codes <- rr.Code
		}()
		select {
		case <-entered:
		case code := <-codes:
			t.Fatalf("%+v refused with %d, want a slot", id, code)
		case <-time.After(2 * time.Second):
			t.Fatalf("%+v never reached the handler", id)
		}
	}
	refused := func(id auth.Identity) {
		t.Helper()
		answered := make(chan *httptest.ResponseRecorder, 1)
		go func() {
			rr := httptest.NewRecorder()
			h.ServeHTTP(rr, reqWithIdentity(http.MethodPost, "/v1/chat/completions", id))
			answered <- rr
		}()
		select {
		case rr := <-answered:
			if rr.Code != http.StatusServiceUnavailable || !strings.Contains(rr.Body.String(), "org_overloaded") {
				t.Fatalf("%+v = %d %s, want 503 org_overloaded", id, rr.Code, rr.Body.String())
			}
		case <-entered:
			t.Fatalf("%+v got a slot, want 503 org_overloaded", id)
		}
	}

	orgA := auth.Identity{KeyID: "k-a", OrgID: "org-a"}
	for range maxInFlight {
		hold(orgA)
	}
	refused(orgA)
	// The backend's own key keeps half of maxInFlight, a synced internal key only
	// the share. The last one has no identity, as when auth is off.
	others := []struct {
		id    auth.Identity
		share int
	}{
		{auth.Identity{KeyID: "k-b", OrgID: "org-b"}, share},
		{auth.Identity{KeyID: "k-internal", Internal: true, FromConfig: true}, maxInFlight / 2},
		{auth.Identity{KeyID: "harness_authoring_1", Internal: true}, share},
		{auth.Identity{}, share},
	}
	held := maxInFlight
	for _, o := range others {
		for range o.share {
			hold(o.id)
		}
		refused(o.id)
		held += o.share
	}
	close(release)
	for range held {
		if code := <-codes; code != http.StatusOK {
			t.Fatalf("held request = %d, want 200", code)
		}
	}
}

// A configured cap holds on a gateway with room, but not for the backend's own
// key, which carries the calls of many customers. A synced internal key belongs
// to one hosted run, so it stops at the cap.
func TestMaxInFlightPerOrgHardCapSkipsOnlyTheBackendsKey(t *testing.T) {
	const maxInFlight, share = 8, 2
	for _, tc := range []struct {
		name string
		id   auth.Identity
		want int
	}{
		{"organization", auth.Identity{KeyID: "k-a", OrgID: "org-a"}, share},
		{"customer key without an organization", auth.Identity{KeyID: "k-orgless"}, share},
		{"internal key of an organization", auth.Identity{KeyID: "k-i", OrgID: "org-a", Internal: true}, share},
		{"the backend's key", auth.Identity{KeyID: "k-i", Internal: true, FromConfig: true}, maxInFlight},
		{"synced internal key without an organization", auth.Identity{KeyID: "harness_authoring_1", Internal: true}, share},
		{"no identity", auth.Identity{}, maxInFlight},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var served int
			var h http.Handler
			// Each admitted request sends the next one while it holds its slot.
			h = MaxInFlightPerOrg(share, maxInFlight, true)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				served++
				if served < 2*maxInFlight {
					h.ServeHTTP(httptest.NewRecorder(), r)
				}
				w.WriteHeader(http.StatusOK)
			}))
			h.ServeHTTP(httptest.NewRecorder(), reqWithIdentity(http.MethodPost, "/v1/chat/completions", tc.id))
			if served != tc.want {
				t.Fatalf("%d parallel requests served, want %d", served, tc.want)
			}
		})
	}
}

// With both settings given, a caller stops at its value while the gateway is
// otherwise empty. Beside one that holds 512 it gets the other 512, and then the
// gateway is full.
func TestMaxInFlightPerOrgValueWithTheOperatorsLimit(t *testing.T) {
	t.Setenv("AGENTCC_MAX_IN_FLIGHT", "1024")
	t.Setenv("AGENTCC_MAX_IN_FLIGHT_PER_ORG", "512")
	cfg, err := config.Load("")
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	s := cfg.Server
	var admitted func()
	h := MaxInFlight(s.MaxInFlightCeiling())(MaxInFlightPerOrg(s.EffectiveMaxInFlightPerOrg(), s.MaxInFlight, s.MaxInFlightPerOrg > 0)(
		http.HandlerFunc(func(http.ResponseWriter, *http.Request) { admitted() })))
	// fill sends calls of id, each while those before it hold their slots, until
	// one is refused. Then it runs whileHeld and lets them all end.
	fill := func(id auth.Identity, whileHeld func()) (served int, refusal string) {
		var send func()
		send = func() {
			rr, ok := httptest.NewRecorder(), false
			admitted = func() { ok = true; served++; send() }
			h.ServeHTTP(rr, reqWithIdentity(http.MethodPost, "/v1/chat/completions", id))
			if !ok {
				refusal = rr.Body.String()
				whileHeld()
			}
		}
		send()
		return served, refusal
	}
	check := func(who string, id auth.Identity, want int, code string, whileHeld func()) {
		t.Helper()
		if served, refusal := fill(id, whileHeld); served != want || !strings.Contains(refusal, code) {
			t.Errorf("%s: %d calls served, then %s, want %d, then %s", who, served, refusal, want, code)
		}
	}
	org := auth.Identity{KeyID: "k-a", OrgID: "org-a"}
	orgless := auth.Identity{KeyID: "k-orgless"}
	nothing := func() {}
	check("organization alone", org, 512, "org_overloaded", nothing)
	check("key without an organization alone", orgless, 512, "org_overloaded", nothing)
	check("organization first", org, 512, "org_overloaded", func() {
		check("key without an organization beside it", orgless, 512, "server_overloaded", nothing)
	})
	// The exempt key can take every place, also from the others.
	check("the backend's key first", auth.Identity{KeyID: "k-i", Internal: true, FromConfig: true}, 1024, "server_overloaded", func() {
		check("organization beside it", org, 0, "server_overloaded", nothing)
	})
}

// Calls on a license token have no key identity; they count for the customer
// the token names.
func TestMaxInFlightPerOrgCountsLicenseTokensByCustomer(t *testing.T) {
	licensed := func(customer, license string) *http.Request {
		r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
		return r.WithContext(context.WithValue(r.Context(), licenseClaimsContextKey{}, &licenseClaims{CustomerID: customer, LicenseID: license}))
	}
	var next *http.Request
	var nextCode int
	var h http.Handler
	h = MaxInFlightPerOrg(1, 8, true)(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		if r := next; r != nil {
			next = nil
			rr := httptest.NewRecorder()
			h.ServeHTTP(rr, r)
			nextCode = rr.Code
		}
		w.WriteHeader(http.StatusOK)
	}))
	for _, tc := range []struct {
		name         string
		first, while *http.Request
		want         int
	}{
		{"same customer", licensed("cust-a", "lic-1"), licensed("cust-a", "lic-2"), http.StatusServiceUnavailable},
		{"another customer", licensed("cust-a", "lic-1"), licensed("cust-b", "lic-3"), http.StatusOK},
		{"no customer in the token, same license", licensed("", "lic-1"), licensed("", "lic-1"), http.StatusServiceUnavailable},
		{"no customer in the token, another license", licensed("", "lic-1"), licensed("", "lic-2"), http.StatusOK},
		{"a customer id equal to a license id", licensed("x-1", "lic-1"), licensed("", "x-1"), http.StatusOK},
	} {
		next = tc.while
		h.ServeHTTP(httptest.NewRecorder(), tc.first)
		if nextCode != tc.want {
			t.Errorf("%s: call beside one in progress = %d, want %d", tc.name, nextCode, tc.want)
		}
	}
}

// The refusal has the error shape of the API it answers, as the key gate's
// refusals beside it, and the gate's observer sees it.
func TestMaxInFlightPerOrgRefusalShape(t *testing.T) {
	const message = "Organization has too many concurrent in-flight requests; please retry after backoff"
	for path, want := range map[string]string{
		"/v1/chat/completions":                    `{"error":{"message":"` + message + `","type":"server_error","param":null,"code":"org_overloaded"}}`,
		"/v1/messages":                            `{"type":"error","error":{"type":"overloaded_error","message":"` + message + `","code":"org_overloaded"}}`,
		"/v1beta/models/gemini-x:generateContent": `"status":"UNAVAILABLE"`,
	} {
		t.Run(path, func(t *testing.T) {
			observer := &recordingGateObserver{}
			rr := httptest.NewRecorder()
			var h http.Handler
			h = ObserveGateRefusals(observer)(MaxInFlightPerOrg(1, 8, true)(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
				h.ServeHTTP(rr, reqWithIdentity(http.MethodPost, path, auth.Identity{KeyID: "k-a", OrgID: "org-a"}))
			})))
			h.ServeHTTP(httptest.NewRecorder(), reqWithIdentity(http.MethodPost, path, auth.Identity{KeyID: "k-a", OrgID: "org-a"}))
			if rr.Code != http.StatusServiceUnavailable || !strings.Contains(rr.Body.String(), want) {
				t.Errorf("refusal = %d %s, want 503 with %s", rr.Code, rr.Body.String(), want)
			}
			if got := rr.Header().Get("Retry-After"); got != "1" {
				t.Errorf("Retry-After = %q, want 1", got)
			}
			if len(observer.seen) != 1 || observer.seen[0].code != "org_overloaded" {
				t.Errorf("observer saw %+v, want one org_overloaded", observer.seen)
			}
		})
	}
}

// Known limit: beside one organization that holds every default slot, the
// backend's key alone can take all the extra ones. Every other caller is then
// refused until calls end; the slots that become free go to the others.
func TestInFlightExtraSlotsCanAllGoToTheBackendsKey(t *testing.T) {
	cfg := config.ServerConfig{MaxInFlight: 512} // not through Load: counts as not set
	orgA := auth.Identity{KeyID: "k-a", OrgID: "org-a"}
	backend := auth.Identity{KeyID: "k-internal", Internal: true, FromConfig: true}
	orgB := auth.Identity{KeyID: "k-b", OrgID: "org-b"}
	entered, endA, endOthers := make(chan struct{}), make(chan struct{}), make(chan struct{})
	h := MaxInFlight(cfg.MaxInFlightCeiling())(MaxInFlightPerOrg(cfg.EffectiveMaxInFlightPerOrg(), cfg.MaxInFlight, false)(
		http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			entered <- struct{}{}
			if id, _ := KeyIdentity(r.Context()); id == orgA {
				<-endA
			} else {
				<-endOthers
			}
			w.WriteHeader(http.StatusOK)
		})))
	done := make(chan *httptest.ResponseRecorder)
	// call reports whether the request got a slot, and the refusal if not.
	call := func(id auth.Identity) (bool, *httptest.ResponseRecorder) {
		go func() {
			rr := httptest.NewRecorder()
			h.ServeHTTP(rr, reqWithIdentity(http.MethodPost, "/v1/chat/completions", id))
			done <- rr
		}()
		select {
		case <-entered:
			return true, nil
		case rr := <-done:
			return false, rr
		}
	}
	served := func(id auth.Identity, n int) {
		t.Helper()
		for i := range n {
			if ok, rr := call(id); !ok {
				t.Fatalf("call %d of %+v = %d %s, want a slot", i, id, rr.Code, rr.Body.String())
			}
		}
	}
	refused := func(id auth.Identity, code string) {
		t.Helper()
		if ok, rr := call(id); ok || rr.Code != http.StatusServiceUnavailable || !strings.Contains(rr.Body.String(), code) {
			t.Fatalf("call of %+v served=%v %v, want 503 %s", id, ok, rr, code)
		}
	}

	served(orgA, 512)
	served(backend, 256)
	refused(orgB, "server_overloaded")
	for range 128 {
		endA <- struct{}{}
		<-done
	}
	refused(orgA, "org_overloaded")
	refused(backend, "org_overloaded")
	served(orgB, 128)

	close(endA)
	close(endOthers)
	for range 512 - 128 + 256 + 128 {
		if rr := <-done; rr.Code != http.StatusOK {
			t.Fatalf("held call = %d, want 200", rr.Code)
		}
	}
}

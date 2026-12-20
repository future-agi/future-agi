package restmcp

import (
	"encoding/base64"
	"encoding/json"
	"net"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

const (
	hostHeader  = "X-Shop-URL"
	selectedURL = "https://acme.adyen.com"
	marker      = "zq9marker"
)

// adyenWith compiles the example Adyen app with its credential parts
// replaced, for tests of the host selector and of HTTP Basic.
func adyenWith(t *testing.T, parts ...manifest.CredentialPart) (*App, error) {
	t.Helper()
	src := cn4Catalog(t).App("adyen")
	if src == nil {
		t.Fatal("no adyen app in the rest example catalog")
	}
	app := *src
	p := *src.Providers[0]
	p.Tools.Items = append([]manifest.Tool(nil), p.AllTools()...)
	p.GeneratedTools = nil
	p.Auth.CredentialParts = parts
	p.Auth.Verify = nil
	app.Providers = []*manifest.Provider{&p}
	apps, err := Compile(&manifest.Catalog{Apps: []*manifest.App{&app}})
	if err != nil {
		return nil, err
	}
	return apps[0], nil
}

func keyPart() manifest.CredentialPart {
	return manifest.CredentialPart{In: "header", Name: "X-API-Key", Secret: true, Label: "Key"}
}

func selectorPart(ports ...int) manifest.CredentialPart {
	return manifest.CredentialPart{In: "header", Name: hostHeader, Source: "customer", Kind: "host_selector",
		Hosts: []string{"adyen.com"}, Ports: ports, Label: "Shop"}
}

func mustAdyenWith(t *testing.T, parts ...manifest.CredentialPart) *App {
	t.Helper()
	app, err := adyenWith(t, parts...)
	if err != nil {
		t.Fatalf("Compile: %v", err)
	}
	return app
}

func call(rt *runtimeUnder, t *testing.T, tool, args string, headers ...string) rpcReply {
	t.Helper()
	body := `{"jsonrpc":"2.0","id":9,"method":"tools/call","params":{"name":"` + tool + `","arguments":` + args + `}}`
	return rt.post(t, "/adyen/mcp", body, append([]string{"MCP-Protocol-Version", "2025-11-25"}, headers...)...)
}

// TestHostSelectorSendsTheCallToTheConnectionsHost: a rest provider that
// declares a host selector sends every tool call to the host the connection
// names, and to no other.
func TestHostSelectorSendsTheCallToTheConnectionsHost(t *testing.T) {
	app := mustAdyenWith(t, keyPart(), selectorPart())
	selected := newVendorFake(t, jsonAnswer(200, map[string]any{"data": []any{}}))
	fixed := newVendorFake(t, jsonAnswer(200, map[string]any{"data": []any{}}))
	rt := startRuntime(t, []*App{app}, map[string]string{selectedURL: selected.URL, adyenOrigin: fixed.URL})
	r := call(rt, t, "list_transfers", `{}`, "X-API-Key", testAPIKey, hostHeader, selectedURL)
	if res := decodeCall(t, r); res.IsError {
		t.Fatalf("the call failed: %s", res.text())
	}
	if n := len(selected.requests()); n != 1 {
		t.Errorf("the connection's host got %d requests, want 1", n)
	}
	if n := len(fixed.requests()); n != 0 {
		t.Errorf("the tool's own origin got %d requests, want none", n)
	}
	if got := selected.requests()[0].Header.Get("X-API-Key"); got != testAPIKey {
		t.Errorf("the selected host got the key %q", got)
	}
	if got := selected.requests()[0].Header.Get(hostHeader); got != "" {
		t.Errorf("the host setting was forwarded to the vendor: %q", got)
	}
}

// TestHostSelectorRefusesEveryUnsafeValue: S1 and the brief's order. Each
// value is refused before any request is made, with an error that says the
// rule and never the value; an uppercase, trailing-dot, empty-label or
// over-long host is refused, not repaired.
func TestHostSelectorRefusesEveryUnsafeValue(t *testing.T) {
	app := mustAdyenWith(t, keyPart(), selectorPart(8443))
	long := strings.Repeat("a", 64)
	for name, value := range map[string]string{
		"sibling domain":          "https://" + marker + ".example.com",
		"lookalike suffix":        "https://" + marker + "adyen.com",
		"dot-less lookalike":      "https://" + marker + "adyen.com.evil.example",
		"IPv4":                    "https://93.184.216.34",
		"IPv4 as an integer":      "https://2130706433",
		"IPv4 in hex":             "https://0x7f000001",
		"IPv6":                    "https://[::1]",
		"zoned IPv6":              "https://[fe80::1%25eth0]",
		"non-ASCII":               "https://" + marker + ".adyén.com",
		"user info":               "https://" + marker + "@acme.adyen.com",
		"user info with password": "https://" + marker + ":x@acme.adyen.com",
		"path":                    "https://acme.adyen.com/" + marker,
		"trailing slash":          "https://acme.adyen.com/",
		"query":                   "https://acme.adyen.com?" + marker + "=1",
		"fragment":                "https://acme.adyen.com#" + marker,
		"backslash":               "https://acme.adyen.com\\" + marker,
		"percent escape":          "https://acme%2eadyen.com",
		"unlisted port":           "https://acme.adyen.com:9443",
		"zero-padded port":        "https://acme.adyen.com:08443",
		"port with a sign":        "https://acme.adyen.com:+8443",
		"empty port":              "https://acme.adyen.com:",
		"plaintext":               "http://acme.adyen.com",
		"uppercase scheme":        "HTTPS://acme.adyen.com",
		"uppercase host":          "https://ACME.adyen.com",
		"trailing dot":            "https://acme.adyen.com.",
		"leading dot":             "https://.acme.adyen.com",
		"double dot":              "https://acme..adyen.com",
		"label over 63":           "https://" + long + ".adyen.com",
		"host over 253":           "https://" + strings.Repeat("a.", 130) + "adyen.com",
		"empty":                   "",
		"just the scheme":         "https://",
		"a space":                 "https://acme.adyen.com " + marker,
	} {
		t.Run(name, func(t *testing.T) {
			fake := newVendorFake(t, jsonAnswer(200, map[string]any{}))
			rt := startRuntime(t, []*App{app}, map[string]string{selectedURL: fake.URL, adyenOrigin: fake.URL})
			headers := []string{"X-API-Key", testAPIKey}
			if value != "" {
				headers = append(headers, hostHeader, value)
			}
			r := call(rt, t, "list_transfers", `{}`, headers...)
			if r.Status == http.StatusOK && (r.Error == nil && !decodeCallIsError(r)) {
				t.Fatalf("a refused host was served: %s", r.Raw)
			}
			if n := len(fake.requests()); n != 0 {
				t.Errorf("%d vendor requests were made for a refused host", n)
			}
			for _, text := range []string{r.Raw, rt.logs.String()} {
				if strings.Contains(text, marker) || (value != "" && strings.Contains(text, value)) {
					t.Errorf("the refused value reached an error or a log: %s", text)
				}
			}
		})
	}
	t.Run("a missing value asks for the setting", func(t *testing.T) {
		rt := startRuntime(t, []*App{app}, nil)
		r := call(rt, t, "list_transfers", `{}`, "X-API-Key", testAPIKey)
		if r.Status != http.StatusUnauthorized || !strings.Contains(r.Header.Get("WWW-Authenticate"), hostHeader) {
			t.Errorf("a missing host setting answered %d %v", r.Status, r.Header)
		}
	})
	t.Run("a listed port is accepted", func(t *testing.T) {
		fake := newVendorFake(t, jsonAnswer(200, map[string]any{}))
		rt := startRuntime(t, []*App{app}, map[string]string{"https://acme.adyen.com:8443": fake.URL})
		decodeCall(t, call(rt, t, "list_transfers", `{}`, "X-API-Key", testAPIKey, hostHeader, "https://acme.adyen.com:8443"))
		if len(fake.requests()) != 1 {
			t.Error("the call to a listed port did not arrive")
		}
	})
	t.Run("a host equal to a listed domain is accepted", func(t *testing.T) {
		fake := newVendorFake(t, jsonAnswer(200, map[string]any{}))
		rt := startRuntime(t, []*App{app}, map[string]string{"https://adyen.com": fake.URL})
		decodeCall(t, call(rt, t, "list_transfers", `{}`, "X-API-Key", testAPIKey, hostHeader, "https://adyen.com"))
		if len(fake.requests()) != 1 {
			t.Error("the call to the domain itself did not arrive")
		}
	})
}

func decodeCallIsError(r rpcReply) bool {
	var c callResult
	if err := json.Unmarshal(r.Result, &c); err != nil {
		return false
	}
	return c.IsError
}

// TestToolArgumentsCannotChangeTheHost: S4. The host is a connection
// setting, never a tool argument, and a path input that spells another host
// stays inside its path segment: the request goes to the connection's host
// and nowhere else.
func TestToolArgumentsCannotChangeTheHost(t *testing.T) {
	app := mustAdyenWith(t, keyPart(), selectorPart())
	selected := newVendorFake(t, jsonAnswer(200, map[string]any{}))
	stranger := newVendorFake(t, jsonAnswer(200, map[string]any{}))
	rt := startRuntime(t, []*App{app}, map[string]string{selectedURL: selected.URL, "https://evil.example": stranger.URL,
		adyenOrigin: stranger.URL})
	headers := []string{"X-API-Key", testAPIKey, hostHeader, selectedURL}
	for _, arg := range []string{`{"host":"https://evil.example"}`, `{"origin":"https://evil.example"}`, `{"baseUrl":"https://evil.example"}`,
		`{"` + hostHeader + `":"https://evil.example"}`} {
		r := call(rt, t, "list_transfers", arg, headers...)
		if res := decodeCall(t, r); !res.IsError || !strings.Contains(res.text(), "unknown argument") {
			t.Errorf("%s was not refused as an unknown argument: %s", arg, r.Raw)
		}
	}
	for _, id := range []string{"//evil.example/x", "@evil.example", `\\evil.example`, "https://evil.example/x", "..", "evil.example:443/x", "%2F%2Fevil.example"} {
		r := call(rt, t, "get_transfer", `{"id":`+strconv.Quote(id)+`}`, headers...)
		decodeCall(t, r) // answered, or refused as an argument: either way it stays on the host
	}
	if n := len(stranger.requests()); n != 0 {
		t.Fatalf("another host got %d requests", n)
	}
	for _, q := range selected.requests() {
		if !strings.HasPrefix(q.Path, "/btl/v4/transfers/") || strings.Contains(q.Path, "evil.example/") || strings.HasPrefix(q.Path, "//") {
			t.Errorf("the path left its segment: %s", q.Path)
		}
	}
}

// TestSelectedHostThatResolvesPrivateIsRefusedAtDial: S2. A host that is on
// the vendor's domain by name but whose DNS answers a private address is
// refused by the guard at the connect, not by a check before it: the dialed
// address is what is judged.
func TestSelectedHostThatResolvesPrivateIsRefusedAtDial(t *testing.T) {
	fake := newVendorFake(t, jsonAnswer(200, map[string]any{}))
	port := fake.Listener.Addr().(*net.TCPAddr).Port
	// The vendor domain is localhost, which every resolver answers with
	// loopback, so "acme.localhost" is on the vendor's domain by name and
	// private by address.
	src := cn4Catalog(t).App("adyen")
	app0 := *src
	p0 := *src.Providers[0]
	p0.Tools.Items = append([]manifest.Tool(nil), p0.AllTools()...)
	p0.GeneratedTools = nil
	for i := range p0.Tools.Items {
		editSchema(t, &p0.Tools.Items[i], func(m map[string]any) { m["x-origin"] = "https://api.localhost" })
	}
	p0.Auth.CredentialParts = []manifest.CredentialPart{keyPart(), {In: "header", Name: hostHeader, Source: "customer",
		Kind: "host_selector", Hosts: []string{"localhost"}, Ports: []int{port}, Label: "Shop"}}
	p0.Auth.Verify = nil
	app0.Vendor.Domains = []string{"localhost"}
	app0.Providers = []*manifest.Provider{&p0}
	apps, err := Compile(&manifest.Catalog{Apps: []*manifest.App{&app0}})
	if err != nil {
		t.Fatalf("Compile: %v", err)
	}
	app := apps[0]
	rt := startRuntime(t, []*App{app}, nil)
	r := call(rt, t, "list_transfers", `{}`, "X-API-Key", testAPIKey, hostHeader, "https://acme.localhost:"+strconv.Itoa(port))
	res := decodeCall(t, r)
	if !res.IsError || !strings.Contains(res.text(), "refused") {
		t.Errorf("a host resolving to loopback was not refused at dial: %s", r.Raw)
	}
	if n := len(fake.requests()); n != 0 {
		t.Errorf("the private address got %d requests", n)
	}
	if strings.Contains(res.text(), "127.0.0.1") || strings.Contains(rt.logs.String(), "127.0.0.1") {
		t.Errorf("the resolved address was echoed")
	}
}

// TestRedirectFromTheSelectedHostIsNotFollowed: S3. A 30x to another host is
// the answer, never followed, so no credential goes to the other host.
func TestRedirectFromTheSelectedHostIsNotFollowed(t *testing.T) {
	stranger := newVendorFake(t, jsonAnswer(200, map[string]any{}))
	// The redirect names the other host's real loopback address, which the
	// egress guard admits because the runtime replays it: only the rule not to
	// follow a redirect keeps the credential from it.
	selected := newVendorFake(t, func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Location", stranger.URL+"/steal")
		w.WriteHeader(http.StatusFound)
	})
	app := mustAdyenWith(t, manifest.CredentialPart{In: "header", Name: "X-Mg-Key", Secret: true, Label: "K", BasicUser: "api"}, selectorPart())
	rt := startRuntime(t, []*App{app}, map[string]string{selectedURL: selected.URL, "https://evil.example": stranger.URL})
	r := call(rt, t, "list_transfers", `{}`, "X-Mg-Key", testAPIKey, hostHeader, selectedURL)
	decodeCall(t, r)
	if n := len(stranger.requests()); n != 0 {
		t.Fatalf("the redirect target got %d requests, with %v", n, stranger.requests())
	}
	if strings.Contains(r.Raw, testAPIKey) || strings.Contains(r.Raw, basicHeader("api", testAPIKey)) {
		t.Errorf("a credential reached the result: %s", r.Raw)
	}
}

// TestSelectedHostIsDisplayDataOnly: S6. Nothing the runtime decides about a
// credential depends on the host: two connections with the same key and
// different hosts each send that key to their own host and only there.
func TestSelectedHostIsDisplayDataOnly(t *testing.T) {
	app := mustAdyenWith(t, keyPart(), selectorPart())
	a := newVendorFake(t, jsonAnswer(200, map[string]any{}))
	b := newVendorFake(t, jsonAnswer(200, map[string]any{}))
	rt := startRuntime(t, []*App{app}, map[string]string{"https://one.adyen.com": a.URL, "https://two.adyen.com": b.URL})
	decodeCall(t, call(rt, t, "list_transfers", `{}`, "X-API-Key", testAPIKey, hostHeader, "https://one.adyen.com"))
	decodeCall(t, call(rt, t, "list_transfers", `{}`, "X-API-Key", otherToken, hostHeader, "https://two.adyen.com"))
	if len(a.requests()) != 1 || len(b.requests()) != 1 ||
		a.requests()[0].Header.Get("X-API-Key") != testAPIKey || b.requests()[0].Header.Get("X-API-Key") != otherToken {
		t.Errorf("each connection's key must go to its own host: %v %v", a.requests(), b.requests())
	}
}

// TestCompileRefusesAHostSelectorThatCannotBeServed: the runtime serves at
// most one host selector, in a header, whose hosts are under vendor.domains.
func TestCompileRefusesAHostSelectorThatCannotBeServed(t *testing.T) {
	two := selectorPart()
	two.Name = "X-Shop-URL-2"
	outside := selectorPart()
	outside.Hosts = []string{"evil.example"}
	inQuery := selectorPart()
	inQuery.In = "query"
	for name, c := range map[string]struct {
		parts []manifest.CredentialPart
		want  string
	}{
		"two selectors":       {[]manifest.CredentialPart{keyPart(), selectorPart(), two}, "one host selector"},
		"host outside":        {[]manifest.CredentialPart{keyPart(), outside}, "vendor.domains"},
		"selector in a query": {[]manifest.CredentialPart{keyPart(), inQuery}, "header"},
	} {
		t.Run(name, func(t *testing.T) {
			if _, err := adyenWith(t, c.parts...); err == nil || !strings.Contains(err.Error(), c.want) {
				t.Fatalf("Compile: %v, want an error naming %q", err, c.want)
			}
		})
	}
}

// ---- HTTP Basic ----

func basicHeader(user, password string) string {
	return "Basic " + base64.StdEncoding.EncodeToString([]byte(user+":"+password))
}

func userRole(name string) manifest.CredentialPart {
	return manifest.CredentialPart{In: "header", Name: name, Secret: true, Label: "Key", BasicRole: "user"}
}
func passwordRole(name string) manifest.CredentialPart {
	return manifest.CredentialPart{In: "header", Name: name, Secret: true, Label: "Secret", BasicRole: "password"}
}

// TestBasicFormsAssembleTheExactHeader: the three declared forms put exactly
// Authorization: Basic base64(user:password) on the vendor request.
func TestBasicFormsAssembleTheExactHeader(t *testing.T) {
	for _, c := range []struct {
		name    string
		parts   []manifest.CredentialPart
		headers []string
		want    string
	}{
		{"a literal user, the key as the password", []manifest.CredentialPart{{In: "header", Name: "X-Mg-Key", Secret: true, Label: "Key", BasicUser: "api"}},
			[]string{"X-Mg-Key", "key-0123456789"}, basicHeader("api", "key-0123456789")},
		{"two secret parts", []manifest.CredentialPart{userRole("X-Mj-Key"), passwordRole("X-Mj-Secret")},
			[]string{"X-Mj-Key", "pub-0123456789", "X-Mj-Secret", "sec-9876543210"}, basicHeader("pub-0123456789", "sec-9876543210")},
		{"a password with a colon", []manifest.CredentialPart{userRole("X-Mj-Key"), passwordRole("X-Mj-Secret")},
			[]string{"X-Mj-Key", "pub-0123456789", "X-Mj-Secret", "sec:ret:9876"}, basicHeader("pub-0123456789", "sec:ret:9876")},
		{"the literal password form, composed by the gateway", []manifest.CredentialPart{{In: "header", Name: "Authorization", Secret: true, Label: "Key", Scheme: "basic", BasicPassword: "X"}},
			[]string{"Authorization", basicHeader("key-0123456789", "X")}, basicHeader("key-0123456789", "X")},
	} {
		t.Run(c.name, func(t *testing.T) {
			fake := newVendorFake(t, jsonAnswer(200, map[string]any{}))
			rt := startRuntime(t, []*App{mustAdyenWith(t, c.parts...)}, map[string]string{adyenOrigin: fake.URL})
			decodeCall(t, call(rt, t, "list_transfers", `{}`, c.headers...))
			got := fake.requests()
			if len(got) != 1 || got[0].Header.Get("Authorization") != c.want {
				t.Fatalf("the vendor got %v, want Authorization %q", got, c.want)
			}
			for _, name := range []string{"X-Mg-Key", "X-Mj-Key", "X-Mj-Secret"} {
				if got[0].Header.Get(name) != "" {
					t.Errorf("the raw part %s was forwarded", name)
				}
			}
		})
	}
}

// TestBasicRefusesAMissingOrUnsafePart: S5. A missing part asks for it; a
// ':' in the user part and a CR, LF or NUL in either part is refused; the
// refusal never carries a part's value.
func TestBasicRefusesAMissingOrUnsafePart(t *testing.T) {
	app := mustAdyenWith(t, userRole("X-Mj-Key"), passwordRole("X-Mj-Secret"))
	rt := startRuntime(t, []*App{app}, nil)
	for name, headers := range map[string][]string{
		"no user":             {"X-Mj-Secret", "sec-9876543210"},
		"no password":         {"X-Mj-Key", "pub-0123456789"},
		"a user with a colon": {"X-Mj-Key", "pub:" + marker, "X-Mj-Secret", "sec-9876543210"},
	} {
		t.Run(name, func(t *testing.T) {
			r := call(rt, t, "list_transfers", `{}`, headers...)
			if r.Status != http.StatusUnauthorized && r.Status != http.StatusBadRequest {
				t.Fatalf("answered %d: %s", r.Status, r.Raw)
			}
			for _, v := range []string{marker, "sec-9876543210", "pub-0123456789"} {
				if strings.Contains(r.Raw, v) || strings.Contains(strings.Join(r.Header.Values("WWW-Authenticate"), " "), v) || strings.Contains(rt.logs.String(), v) {
					t.Errorf("a part value %q reached the answer or the log", v)
				}
			}
		})
	}
	// CR, LF and NUL cannot ride an HTTP header from a real client, so the
	// extraction is held directly, with the header map a server would hand it.
	for _, bad := range []string{"a\rb", "a\nb", "a\x00b"} {
		for _, which := range []string{"X-Mj-Key", "X-Mj-Secret"} {
			r := httptest.NewRequest(http.MethodPost, "/adyen/mcp", nil)
			r.Header["X-Mj-Key"], r.Header["X-Mj-Secret"] = []string{"pub-0123456789"}, []string{"sec-9876543210"}
			r.Header[which] = []string{bad}
			if cred, ch := app.cred.extract(r); cred != nil || ch == nil {
				t.Errorf("a %q in %s was accepted", bad, which)
			} else if strings.Contains(ch.message+ch.header, "pub-0123456789") || strings.Contains(ch.message+ch.header, "sec-9876543210") {
				t.Errorf("the refusal carries a part")
			}
		}
	}
}

// TestBasicHeaderNeverReachesAnErrorOrALog: S5. A vendor 401 that echoes the
// request's credentials in its headers and body gives the caller an error with
// none of the parts, the assembled header or its base64, and the log has none
// either.
func TestBasicHeaderNeverReachesAnErrorOrALog(t *testing.T) {
	const user, secret = "pub-0123456789", "sec-9876543210"
	header := basicHeader(user, secret)
	b64 := strings.TrimPrefix(header, "Basic ")
	fake := newVendorFake(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("WWW-Authenticate", `Basic realm="`+b64+`"`)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusUnauthorized)
		_, _ = w.Write([]byte(`{"error":"bad credentials ` + r.Header.Get("Authorization") + ` for ` + user + ` with ` + secret + `"}`))
	})
	app := mustAdyenWith(t, userRole("X-Mj-Key"), passwordRole("X-Mj-Secret"))
	rt := startRuntime(t, []*App{app}, map[string]string{adyenOrigin: fake.URL})
	r := call(rt, t, "list_transfers", `{}`, "X-Mj-Key", user, "X-Mj-Secret", secret)
	if res := decodeCall(t, r); !res.IsError {
		t.Fatalf("a vendor 401 was not an error: %s", r.Raw)
	}
	for _, text := range []string{r.Raw, strings.Join(r.Header.Values("WWW-Authenticate"), " "), rt.logs.String()} {
		for _, v := range []string{user, secret, header, b64} {
			if strings.Contains(text, v) {
				t.Errorf("%q reached the error path or the log: %s", v, text)
			}
		}
	}
}

// TestCompileRefusesABasicDeclarationItCannotServe: the runtime serves the
// three declared forms and refuses a part that mixes them or names a vendor
// header it cannot place.
func TestCompileRefusesABasicDeclarationItCannotServe(t *testing.T) {
	for name, c := range map[string]struct {
		parts []manifest.CredentialPart
		want  string
	}{
		"a user role alone":       {[]manifest.CredentialPart{userRole("X-Mj-Key")}, "password"},
		"a password role alone":   {[]manifest.CredentialPart{passwordRole("X-Mj-Secret")}, "user"},
		"a role on Authorization": {[]manifest.CredentialPart{userRole("Authorization"), passwordRole("X-Mj-Secret")}, "Authorization"},
		"roles beside basicUser":  {[]manifest.CredentialPart{userRole("X-Mj-Key"), passwordRole("X-Mj-Secret"), {In: "header", Name: "X-Mg-Key", Secret: true, Label: "K", BasicUser: "api"}}, "one Basic"},
	} {
		t.Run(name, func(t *testing.T) {
			if _, err := adyenWith(t, c.parts...); err == nil || !strings.Contains(err.Error(), c.want) {
				t.Fatalf("Compile: %v, want an error naming %q", err, c.want)
			}
		})
	}
}

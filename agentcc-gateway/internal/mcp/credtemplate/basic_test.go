package credtemplate_test

import (
	"encoding/base64"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
)

var basicCatalog = fakeCatalog{
	"fresh/api-key": {"1.0.0", []credtemplate.Declared{
		{In: credtemplate.InHeader, Name: "Authorization", Secret: true, Scheme: credtemplate.SchemeBasic, BasicPassword: "X"},
	}},
	"badpw/api-key": {"1.0.0", []credtemplate.Declared{
		{In: credtemplate.InHeader, Name: "Authorization", Secret: true, Scheme: credtemplate.SchemeBasic, BasicPassword: "a:b"},
	}},
	"longpw/api-key": {"1.0.0", []credtemplate.Declared{
		{In: credtemplate.InHeader, Name: "Authorization", Secret: true, Scheme: credtemplate.SchemeBasic, BasicPassword: strings.Repeat("p", 17)},
	}},
	"nopw/api-key": {"1.0.0", []credtemplate.Declared{
		{In: credtemplate.InHeader, Name: "Authorization", Secret: true, Scheme: credtemplate.SchemeBasic},
	}},
	"elsewhere/api-key": {"1.0.0", []credtemplate.Declared{
		{In: credtemplate.InHeader, Name: "X-Api-Key", Secret: true, Scheme: credtemplate.SchemeBasic, BasicPassword: "X"},
	}},
	"withprefix/api-key": {"1.0.0", []credtemplate.Declared{
		{In: credtemplate.InHeader, Name: "Authorization", Secret: true, Prefix: "Token ", Scheme: credtemplate.SchemeBasic, BasicPassword: "X"},
	}},
	"queryarg/api-key": {"1.0.0", []credtemplate.Declared{
		{In: credtemplate.InQuery, Name: "k", Secret: true, Scheme: credtemplate.SchemeBasic, BasicPassword: "X"},
	}},
}

func basicSecret(key string) credtemplate.Secret {
	return credtemplate.Secret{Type: "api_key", Header: "Authorization", Value: key}
}

func basicHeader(key, pw string) string {
	return "Basic " + base64.StdEncoding.EncodeToString([]byte(key+":"+pw))
}

// TestBasicPlacementBuildsBase64KeyX: a key pushed for a provider that
// declares scheme basic with password X goes out as exactly
// "Authorization: Basic base64(<key>:X)", once, and nowhere else.
func TestBasicPlacementBuildsBase64KeyX(t *testing.T) {
	const key = "fd-test-key-91ac"
	srv, rec := serve(t, http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	tpl, err := credtemplate.ForCatalogSecret(srv.URL+"/mcp", basicSecret(key), basicCatalog, "fresh/api-key@1.0.0")
	if err != nil {
		t.Fatalf("ForCatalogSecret: %v", err)
	}
	get(t, tpl.RoundTripper(http.DefaultTransport), srv.URL+"/mcp")
	reqs := rec.all()
	if len(reqs) != 1 {
		t.Fatalf("%d requests, want 1", len(reqs))
	}
	got := reqs[0].header.Values("Authorization")
	if want := basicHeader(key, "X"); len(got) != 1 || got[0] != want {
		t.Errorf("Authorization = %q, want exactly %q", got, want)
	}
	if got := headerCarrying(reqs[0].header, key); len(got) != 0 {
		t.Errorf("the bare key is in %v", got)
	}
}

// TestBasicKeyRefusedAtAdd: a key Basic cannot carry (a colon, CR, LF, NUL,
// TAB, DEL or any other control character) is refused, naming the field and
// never the value.
func TestBasicKeyRefusedAtAdd(t *testing.T) {
	for name, key := range map[string]string{
		"colon": "ab:cd", "cr": "ab\rcd", "lf": "ab\ncd", "crlf": "ab\r\nX-Injected: 1",
		"nul": "ab\x00cd", "tab": "ab\tcd", "del": "ab\x7fcd", "esc": "ab\x1bcd", "colon at end": "abcd:",
	} {
		t.Run(name, func(t *testing.T) {
			_, err := credtemplate.ForCatalogSecret("https://x.example.com/mcp", basicSecret(key), basicCatalog, "fresh/api-key@1.0.0")
			var ref *credtemplate.Error
			if err == nil || !errors.As(err, &ref) {
				t.Fatalf("err = %v, want a refusal", err)
			}
			if ref.Field != "value" && ref.Field != "header" {
				t.Errorf("refusal names %q", ref.Field)
			}
			if strings.Contains(err.Error(), key) {
				t.Error("the refusal holds the key")
			}
		})
	}
}

// TestBasicDeclarationOnlyAuthorizationWithBoundedLiteral: the catalog's
// declaration is refused unless it is an Authorization header part with a
// printable password of at most 16 characters without ':', and no prefix.
func TestBasicDeclarationOnlyAuthorizationWithBoundedLiteral(t *testing.T) {
	for _, ref := range []string{"badpw", "longpw", "nopw", "elsewhere", "withprefix", "queryarg"} {
		t.Run(ref, func(t *testing.T) {
			_, err := credtemplate.ForCatalogSecret("https://x.example.com/mcp", basicSecret("k1"), basicCatalog, ref+"/api-key@1.0.0")
			if err == nil {
				t.Fatal("a declaration Basic cannot carry was accepted")
			}
		})
	}
}

// TestBasicComposedHeaderRedacted: Scrub, an error of the transport, and the
// template's printed forms hold neither the key nor base64(key:X) in any
// base64 spelling nor the composed header value.
func TestBasicComposedHeaderRedacted(t *testing.T) {
	const key = "fd-test-key-91ac"
	tpl, err := credtemplate.ForCatalogSecret("https://x.example.com/mcp", basicSecret(key), basicCatalog, "fresh/api-key@1.0.0")
	if err != nil {
		t.Fatal(err)
	}
	raw := []byte(key + ":X")
	b64 := []string{
		base64.StdEncoding.EncodeToString(raw), base64.RawStdEncoding.EncodeToString(raw),
		base64.URLEncoding.EncodeToString(raw), base64.RawURLEncoding.EncodeToString(raw),
	}
	for _, s := range append([]string{key, basicHeader(key, "X"), "Authorization: " + basicHeader(key, "X")}, b64...) {
		out := tpl.Scrub("upstream said: " + s + " bad")
		for _, f := range append(b64, key) {
			if strings.Contains(out, f) {
				t.Errorf("Scrub(%q...) still holds %q", s[:6], f[:6])
			}
		}
	}
	for _, shown := range []string{tpl.String()} {
		for _, f := range append(b64, key) {
			if strings.Contains(shown, f) {
				t.Error("the printed template holds a spelling of the credential")
			}
		}
	}
	// A transport error that quotes the header is scrubbed too.
	rt := tpl.RoundTripper(failingTransport{msg: "dial failed with Authorization: " + basicHeader(key, "X")})
	req, _ := http.NewRequest(http.MethodGet, "https://x.example.com/mcp", nil)
	_, err = rt.RoundTrip(req)
	if err == nil {
		t.Fatal("expected an error")
	}
	for _, f := range append(b64, key) {
		if strings.Contains(err.Error(), f) {
			t.Errorf("the error holds %q", f[:6])
		}
	}
}

type failingTransport struct{ msg string }

func (f failingTransport) RoundTrip(*http.Request) (*http.Response, error) {
	return nil, errors.New(f.msg)
}

// TestBasicNotSentOnRedirectToAnotherHost: a redirect to another host
// carries no Authorization.
func TestBasicNotSentOnRedirectToAnotherHost(t *testing.T) {
	const key = "fd-test-key-91ac"
	other, otherRec := serve(t, http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, other.URL+"/landing", http.StatusFound)
	}))
	defer srv.Close()
	tpl, err := credtemplate.ForCatalogSecret(srv.URL+"/mcp", basicSecret(key), basicCatalog, "fresh/api-key@1.0.0")
	if err != nil {
		t.Fatal(err)
	}
	req, _ := http.NewRequest(http.MethodGet, srv.URL+"/mcp", nil)
	resp, err := (&http.Client{Transport: tpl.RoundTripper(http.DefaultTransport)}).Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	reqs := otherRec.all()
	if len(reqs) != 1 {
		t.Fatalf("%d requests reached the other host, want 1", len(reqs))
	}
	for k, vs := range reqs[0].header {
		for _, v := range vs {
			if strings.Contains(v, key) || strings.Contains(v, base64.StdEncoding.EncodeToString([]byte(key+":X"))) || strings.EqualFold(k, "Authorization") {
				t.Errorf("the redirect target received %s", k)
			}
		}
	}
}

// TestBasicPasswordIsCatalogLiteralOnly: nothing a push carries sets the
// password: a key pushed as type bearer for a Basic provider is refused, and
// the Basic header is built only from the catalog's declared literal.
func TestBasicPasswordIsCatalogLiteralOnly(t *testing.T) {
	_, err := credtemplate.ForCatalogSecret("https://x.example.com/mcp",
		credtemplate.Secret{Type: "bearer", Value: "k1"}, basicCatalog, "fresh/api-key@1.0.0")
	if err == nil {
		t.Error("a bearer secret was accepted for a Basic provider")
	}
	_, err = credtemplate.ForCatalogSecret("https://x.example.com/mcp",
		credtemplate.Secret{Type: "api_key", Header: "Authorization", Value: "k1",
			Parts: []credtemplate.SecretPart{{In: "header", Name: "Authorization", Value: "k2"}}},
		basicCatalog, "fresh/api-key@1.0.0")
	if err == nil {
		t.Error("a second Authorization part was accepted")
	}
}

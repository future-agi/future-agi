package mcp

import (
	"encoding/base64"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/catalog/connectors"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/restmcp"
	gatewayadmin "github.com/futureagi/agentcc-gateway/internal/contracts/generated"
	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate/catalogparts"
)

// A credential of two secret parts (Mailjet's API key and secret key, which
// the connectors runtime combines as HTTP Basic) reaches the probe as the
// push carries it: the first part in auth's own header and value, the second
// in auth.parts. The probe checks the parts by the push's own rule, sends
// each in its header as the pool would, and runs the provider's verify tool,
// so a pair the vendor refuses is refused at add.

const (
	mailjetUserHdr = "X-Mailjet-API-Key"
	mailjetPassHdr = "X-Mailjet-Secret-Key"
	mailjetUser    = "test-r2-mailjet-api-key-5d1e"
	mailjetPass    = "test-r2-mailjet-secret-key-9b07"
	mailjetOrigin  = "https://api.mailjet.com"
)

// mailjetAuth is the probe auth Django sends for a Mailjet pair
// (Secret.push_form of a credential of two parts).
func mailjetAuth(user, pass string) map[string]any {
	return map[string]any{"type": "api_key", "header": mailjetUserHdr, "value": user,
		"parts": []map[string]any{{"in": "header", "name": mailjetPassHdr, "value": pass}}}
}

// mailjetVendor is a loopback stand-in for api.mailjet.com: it answers a
// request whose Authorization is Basic of the good pair, and 401s any other.
type mailjetVendor struct {
	mu   sync.Mutex
	reqs []*http.Request
}

func (v *mailjetVendor) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	v.mu.Lock()
	v.reqs = append(v.reqs, r.Clone(r.Context()))
	v.mu.Unlock()
	w.Header().Set("Content-Type", "application/json")
	want := "Basic " + base64.StdEncoding.EncodeToString([]byte(mailjetUser+":"+mailjetPass))
	if r.Header.Get("Authorization") != want {
		w.WriteHeader(http.StatusUnauthorized)
		_, _ = w.Write([]byte(`{"ErrorMessage":"API key authentication/authorization failure","StatusCode":401}`))
		return
	}
	_, _ = w.Write([]byte(`{"Count":1,"Data":[{"CompanyName":"Synthetic"}],"Total":1}`))
}

func (v *mailjetVendor) requests() []*http.Request {
	v.mu.Lock()
	defer v.mu.Unlock()
	return append([]*http.Request(nil), v.reqs...)
}

// mailjetSetup is the repository catalog's Mailjet record served by the
// connectors runtime over a loopback vendor, and a probe server that reads
// the same catalog. It returns the probe server, the runtime's Mailjet URL,
// the record's catalog_ref and the vendor.
func mailjetSetup(t *testing.T) (*Server, string, string, *mailjetVendor) {
	t.Helper()
	_, file, _, _ := runtime.Caller(0)
	cat, err := connectors.LoadDir(filepath.Join(filepath.Dir(file), "..", "..", "catalog", "connectors"))
	if err != nil {
		t.Fatalf("the repository catalog does not load: %v", err)
	}
	app := cat.Records.App("mailjet")
	if app == nil || len(app.Providers) != 1 {
		t.Fatal("the repository catalog has no single-provider mailjet app")
	}
	provider := app.Providers[0]
	if provider.Auth.Verify == nil || provider.Auth.Verify.Tool == "" {
		t.Fatal("the Mailjet record declares no verify tool")
	}
	apps, err := restmcp.Compile(cat.Records)
	if err != nil {
		t.Fatalf("Compile: %v", err)
	}
	var served []*restmcp.App
	for _, a := range apps {
		if a.ID == "mailjet" {
			served = append(served, a)
		}
	}
	if len(served) != 1 {
		t.Fatalf("%d compiled mailjet apps, want 1", len(served))
	}
	vendor := &mailjetVendor{}
	vendorSrv := httptest.NewServer(vendor)
	t.Cleanup(vendorSrv.Close)
	rt, err := restmcp.New(served, restmcp.Options{Replay: map[string]string{mailjetOrigin: vendorSrv.URL}, Version: "test"})
	if err != nil {
		t.Fatalf("restmcp.New: %v", err)
	}
	rtSrv := httptest.NewServer(rt)
	t.Cleanup(rtSrv.Close)
	s := probeServer(t, hostOf(t, rtSrv.URL))
	s.SetProbeCatalog(catalogparts.FromManifest(cat.Records))
	return s, rtSrv.URL + served[0].Path, "mailjet/" + provider.ID + "@" + provider.Version, vendor
}

func mailjetProbeBody(url, ref string, auth map[string]any) string {
	return probeBody(map[string]any{"org_id": "org-a", "url": url, "transport": "http", "catalog_ref": ref, "auth": auth})
}

// TestProbeCredentialPartsRequestMatchesContract: the probe request Django
// sends for a credential of two parts decodes strictly into the generated
// mcp-probe-v1 request type, keeping each part.
func TestProbeCredentialPartsRequestMatchesContract(t *testing.T) {
	body := mailjetProbeBody("https://connectors.example.test/mailjet/mcp", "mailjet/futureagi-rest@1.0.0", mailjetAuth(mailjetUser, mailjetPass))
	var contract gatewayadmin.MCPProbeRequest
	dec := json.NewDecoder(strings.NewReader(body))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&contract); err != nil {
		t.Fatalf("a probe request with credential parts does not match MCPProbeRequest: %v", err)
	}
	again, err := json.Marshal(contract)
	if err != nil {
		t.Fatal(err)
	}
	var round struct {
		Auth struct {
			Parts []map[string]string `json:"parts"`
		} `json:"auth"`
	}
	if err := json.Unmarshal(again, &round); err != nil {
		t.Fatal(err)
	}
	if want := []map[string]string{{"in": "header", "name": mailjetPassHdr, "value": mailjetPass}}; len(round.Auth.Parts) != 1 ||
		round.Auth.Parts[0]["in"] != want[0]["in"] || round.Auth.Parts[0]["name"] != want[0]["name"] || round.Auth.Parts[0]["value"] != want[0]["value"] {
		t.Fatalf("the contract kept parts %v, want %v", round.Auth.Parts, want)
	}
}

// TestProbeChecksAMailjetPairWithTheRuntimesBasic: the probe sends each part
// in its header, the runtime combines them as HTTP Basic, and the record's
// verify tool is run once: the right pair lists the tools, and a pair the
// vendor answers 401 is auth_required.
func TestProbeChecksAMailjetPairWithTheRuntimesBasic(t *testing.T) {
	s, url, ref, vendor := mailjetSetup(t)
	code, raw, res := probe(t, s, mailjetProbeBody(url, ref, mailjetAuth(mailjetUser, mailjetPass)))
	if code != http.StatusOK || !res.OK || res.ToolCount == nil || *res.ToolCount == 0 {
		t.Fatalf("the right pair: status %d (%s), want the listing", code, raw)
	}
	reqs := vendor.requests()
	if len(reqs) != 1 || reqs[0].Method != http.MethodGet || reqs[0].URL.Path != "/v3/REST/myprofile" {
		t.Fatalf("the vendor got %d requests, want the verify tool's GET /v3/REST/myprofile once", len(reqs))
	}
	if reqs[0].Header.Get(mailjetUserHdr) != "" || reqs[0].Header.Get(mailjetPassHdr) != "" {
		t.Fatal("a raw Basic part reached the vendor")
	}
	if strings.Contains(raw, mailjetUser) || strings.Contains(raw, mailjetPass) {
		t.Fatal("the probe's answer holds a part")
	}

	for name, auth := range map[string]map[string]any{
		"wrong secret key": mailjetAuth(mailjetUser, "test-r2-mailjet-wrong-secret-31ff"),
		"wrong API key":    mailjetAuth("test-r2-mailjet-wrong-key-a0c2", mailjetPass),
	} {
		code, raw, res := probe(t, s, mailjetProbeBody(url, ref, auth))
		if code != http.StatusOK || res.OK || errorCode(res) != ProbeErrAuthRequired {
			t.Errorf("%s: status %d (%s), want auth_required", name, code, raw)
		}
	}
}

// partsUpstream counts the requests that reach it.
func partsUpstream(t *testing.T) (string, *atomic.Int64) {
	t.Helper()
	var reached atomic.Int64
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		reached.Add(1)
		w.WriteHeader(http.StatusAccepted)
	}))
	t.Cleanup(srv.Close)
	return srv.URL + "/mcp", &reached
}

// TestProbeRefusesMalformedPartsByThePushRule: a part the push would refuse
// is refused by the probe (400 invalid_probe_request) for the same reason the
// gateway's credential template gives a pushed one, never echoing a value,
// before anything is sent.
func TestProbeRefusesMalformedPartsByThePushRule(t *testing.T) {
	target, reached := partsUpstream(t)
	s := probeServer(t, hostOf(t, target))
	const marker = "test-r2-part-marker-6e1a"
	part := func(in, name, value string) map[string]any {
		return map[string]any{"in": in, "name": name, "value": value}
	}
	var eight []credtemplate.SecretPart
	var eightJSON []map[string]any
	for i := 0; i < credtemplate.MaxParts; i++ {
		name := "X-Part-" + string(rune('a'+i))
		eight = append(eight, credtemplate.SecretPart{In: "header", Name: name, Value: marker})
		eightJSON = append(eightJSON, part("header", name, marker))
	}
	for name, c := range map[string]struct {
		parts []map[string]any
		push  []credtemplate.SecretPart // the same parts as the push carries them; nil: no push rule to compare
	}{
		"control character": {[]map[string]any{part("header", "X-Second", marker+"\x01")}, []credtemplate.SecretPart{{In: "header", Name: "X-Second", Value: marker + "\x01"}}},
		"line break":        {[]map[string]any{part("header", "X-Second", marker+"\r\nX-Evil: 1")}, []credtemplate.SecretPart{{In: "header", Name: "X-Second", Value: marker + "\r\nX-Evil: 1"}}},
		"surrounding space": {[]map[string]any{part("header", "X-Second", " "+marker)}, []credtemplate.SecretPart{{In: "header", Name: "X-Second", Value: " " + marker}}},
		"empty value":       {[]map[string]any{part("header", "X-Second", "")}, []credtemplate.SecretPart{{In: "header", Name: "X-Second", Value: ""}}},
		"Authorization":     {[]map[string]any{part("header", "Authorization", marker)}, []credtemplate.SecretPart{{In: "header", Name: "Authorization", Value: marker}}},
		"Proxy-Authorization": {[]map[string]any{part("header", "Proxy-Authorization", marker)},
			[]credtemplate.SecretPart{{In: "header", Name: "Proxy-Authorization", Value: marker}}},
		"MCP header":         {[]map[string]any{part("header", "Mcp-Session-Id", marker)}, []credtemplate.SecretPart{{In: "header", Name: "Mcp-Session-Id", Value: marker}}},
		"framing header":     {[]map[string]any{part("header", "Content-Type", marker)}, []credtemplate.SecretPart{{In: "header", Name: "Content-Type", Value: marker}}},
		"not a header name":  {[]map[string]any{part("header", "X Second", marker)}, []credtemplate.SecretPart{{In: "header", Name: "X Second", Value: marker}}},
		"unknown placement":  {[]map[string]any{part("body", "X-Second", marker)}, []credtemplate.SecretPart{{In: "body", Name: "X-Second", Value: marker}}},
		"the first's header": {[]map[string]any{part("header", "x-verify-key", marker)}, []credtemplate.SecretPart{{In: "header", Name: "x-verify-key", Value: marker}}},
		"too many parts":     {eightJSON, eight},
		"unknown field":      {[]map[string]any{{"in": "header", "name": "X-Second", "value": marker, "prefix": "Bearer "}}, nil},
	} {
		auth := map[string]any{"type": "api_key", "header": "X-Verify-Key", "value": marker, "parts": c.parts}
		code, raw, _ := probe(t, s, probeBody(map[string]any{"org_id": "org-a", "url": target, "transport": "http", "auth": auth}))
		if code != http.StatusBadRequest || !strings.Contains(raw, "invalid_probe_request") || strings.Contains(raw, marker) {
			t.Errorf("%s: status %d (%s), want 400 invalid_probe_request without the value", name, code, raw)
			continue
		}
		if c.push == nil {
			continue
		}
		_, err := credtemplate.ForSecret(target, credtemplate.Secret{Type: "api_key", Header: "X-Verify-Key", Value: marker, Parts: c.push})
		var ce *credtemplate.Error
		if !errors.As(err, &ce) {
			t.Fatalf("%s: the push rule takes these parts (%v); the case is wrong", name, err)
		}
		var body struct{ Message string }
		_ = json.Unmarshal([]byte(raw), &body)
		if want := "auth." + ce.Field + ": " + ce.Reason; body.Message != want {
			t.Errorf("%s: message %q, want the push rule's %q", name, body.Message, want)
		}
	}
	if n := reached.Load(); n != 0 {
		t.Fatalf("%d refused probes reached the upstream", n)
	}
}

// TestProbeRefusesPartsTheRecordDoesNotDeclare: with a catalog_ref, the
// parts are held to the provider's record as a pushed credential is: a part
// it does not declare, or a declared secret part left out, is refused before
// anything is sent.
func TestProbeRefusesPartsTheRecordDoesNotDeclare(t *testing.T) {
	s, url, ref, vendor := mailjetSetup(t)
	for name, auth := range map[string]map[string]any{
		"an undeclared part": {"type": "api_key", "header": mailjetUserHdr, "value": mailjetUser, "parts": []map[string]any{
			{"in": "header", "name": mailjetPassHdr, "value": mailjetPass}, {"in": "header", "name": "X-Other", "value": "test-r2-other"}}},
		"the secret key left out": {"type": "api_key", "header": mailjetUserHdr, "value": mailjetUser},
		"the API key left out":    {"type": "api_key", "header": mailjetPassHdr, "value": mailjetPass},
		"the parts swapped into another header": {"type": "api_key", "header": mailjetUserHdr, "value": mailjetUser,
			"parts": []map[string]any{{"in": "header", "name": "X-Mailjet-Secret", "value": mailjetPass}}},
	} {
		code, raw, _ := probe(t, s, mailjetProbeBody(url, ref, auth))
		if code != http.StatusBadRequest || !strings.Contains(raw, "invalid_probe_request") ||
			strings.Contains(raw, mailjetUser) || strings.Contains(raw, mailjetPass) {
			t.Errorf("%s: status %d (%s), want 400 invalid_probe_request without a part", name, code, raw)
		}
	}
	if n := len(vendor.requests()); n != 0 {
		t.Fatalf("%d refused probes reached the vendor", n)
	}
}

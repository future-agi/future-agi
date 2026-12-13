package mcp

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
)

// A verify tool may take fixed arguments from the catalog record
// (auth.verify.arguments), such as Shopify's read-only { shop { name } }
// query: the probe calls the tool with exactly those, and runs it only when
// they give every argument the listed tool requires.

// verifyArgsCatalog is a verifyCatalog whose providers may also give their
// verify tool fixed arguments.
type verifyArgsCatalog struct {
	verifyCatalog
	args map[string]json.RawMessage
}

func (c verifyArgsCatalog) VerifyArguments(app, provider string) json.RawMessage {
	return c.args[app+"/"+provider]
}

// argsRecorder records the arguments of each tools/call before verifyUpstream
// answers it.
type argsRecorder struct {
	*verifyUpstream
	mu   sync.Mutex
	args []map[string]any
}

func (a *argsRecorder) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	raw, _ := io.ReadAll(r.Body)
	var req struct {
		Method string `json:"method"`
		Params struct {
			Arguments map[string]any `json:"arguments"`
		} `json:"params"`
	}
	if json.Unmarshal(raw, &req) == nil && req.Method == "tools/call" {
		a.mu.Lock()
		a.args = append(a.args, req.Params.Arguments)
		a.mu.Unlock()
	}
	r.Body = io.NopCloser(bytes.NewReader(raw))
	a.verifyUpstream.ServeHTTP(w, r)
}

func verifyArgsProbe(t *testing.T, key, tool string, args json.RawMessage) (ProbeResult, *argsRecorder) {
	t.Helper()
	rec := &argsRecorder{verifyUpstream: &verifyUpstream{}}
	srv := httptest.NewServer(rec)
	t.Cleanup(srv.Close)
	s := probeServer(t, hostOf(t, srv.URL))
	s.SetProbeCatalog(verifyArgsCatalog{
		verifyCatalog: verifyCatalog{
			probeConstCatalog: probeConstCatalog{
				"restish/futureagi-rest": {{In: credtemplate.InHeader, Name: "X-Verify-Key", Secret: true}},
			},
			verify: map[string]string{"restish/futureagi-rest": tool},
		},
		args: map[string]json.RawMessage{"restish/futureagi-rest": args},
	})
	body := probeBody(map[string]any{"org_id": "org-a", "url": srv.URL + "/mcp", "transport": "http", "catalog_ref": verifyRef,
		"auth": map[string]any{"type": "api_key", "header": "X-Verify-Key", "value": key}})
	code, raw, res := probe(t, s, body)
	if code != http.StatusOK {
		t.Fatalf("status %d, body %s", code, raw)
	}
	return res, rec
}

func TestProbeCallsTheVerifyToolWithTheCatalogsFixedArguments(t *testing.T) {
	args := json.RawMessage(`{"id":"d-1"}`)
	res, rec := verifyArgsProbe(t, verifyBadKey, "get_domain", args)
	if res.OK || errorCode(res) != ProbeErrAuthRequired {
		t.Fatalf("wrong key: ok %v, error %q; want auth_required", res.OK, errorCode(res))
	}
	if got := rec.called(); len(got) != 1 || got[0] != "get_domain" {
		t.Fatalf("tools called %v, want [get_domain] once", got)
	}
	rec.mu.Lock()
	sent := rec.args[0]
	rec.mu.Unlock()
	if !reflect.DeepEqual(sent, map[string]any{"id": "d-1"}) {
		t.Fatalf("the verify call sent %v, want the catalog's arguments", sent)
	}

	res, rec = verifyArgsProbe(t, verifyGoodKey, "get_domain", args)
	if !res.OK {
		t.Fatalf("right key: error %q, want the listing", errorCode(res))
	}
	if got := rec.called(); len(got) != 1 {
		t.Fatalf("tools called %v, want get_domain once", got)
	}
}

func TestProbeRunsNoVerifyToolWhoseFixedArgumentsDoNotFit(t *testing.T) {
	for name, c := range map[string]struct {
		tool string
		args string
	}{
		"a required argument left out": {"get_domain", `{"other":"x"}`},
		"not an object":                {"get_domain", `["d-1"]`},
		"not read-only":                {"send_message", `{"id":"d-1"}`},
	} {
		res, rec := verifyArgsProbe(t, verifyBadKey, c.tool, json.RawMessage(c.args))
		if !res.OK {
			t.Errorf("%s: error %q, want the listing", name, errorCode(res))
		}
		if got := rec.called(); len(got) != 0 {
			t.Errorf("%s: tools called %v, want none", name, got)
		}
	}
}

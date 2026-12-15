package main

import (
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"regexp"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
)

// A /-/batches batch's items are judged by every IP rule (an org's ip_acl,
// the node's ip_acl, a key's allowed_ips) by the address that submitted the
// batch, as the Test Playground's calls are: each item carries the submit
// request's client address and its X-Forwarded-For / X-Real-IP (R7-BATCH,
// internal/batch CallerFor). For a console batch that is the app backend's
// address. These tests run the real binary in a child process, as
// readiness_test.go does, and submit from 127.0.0.1.
//
// A submitter those rules deny never gets a batch: a delegated POST
// /-/batches applies the gateway's ip_acl and then the principal org's to the
// submitting address before the batch is read (#16262), and a denied
// submitter is refused 403 "Access denied: IP address is not allowed" at
// submit, with no batch stored and no item run. So a batch that is accepted
// has an allowed submitter, and its items are judged by that submitter's
// address, never by an address header a caller sent that no trusted proxy
// vouches for.
//
// Since 733 a batch is submitted the way FA submits a person's console batch:
// an fe1 request envelope bound to the route and the exact body, beside that
// person's batch grant, never with the admin bearer or a batch key. Its items
// run as that person in the envelope's org. The app below lists no API key at
// all; its delegation snapshot names the person as a live member of both orgs.

const (
	r7fBatchOrgIn  = "7f000001-0000-4000-8000-000000000001" // allow list [127.0.0.1/32]
	r7fBatchOrgOut = "7f000001-0000-4000-8000-000000000002" // allow list [10.9.9.9/32]
	r7fBatchUser   = "7f000001-0000-4000-8000-0000000000aa" // a member of both orgs, holding no API key
	r7fBatchRun    = "7f000001-0000-4000-8000-0000000000bb" // the grant's batch:<id> subject
)

// r7fOrgConfig gives an org the gateway's openai provider with a key of its
// own, as readiness_test.go's app does, and an ip_acl allowing only allow.
func r7fOrgConfig(allow string) string {
	return `{"providers":{"openai":{"enabled":true,"api_key":"org-provider","models":["gpt-4o"]}},` +
		`"ip_acl":{"enabled":true,"allow":["` + allow + `"]}}`
}

// r7fControlPlane stands in for the app: an authoritative key list with no
// keys, the delegation snapshot, and both orgs' configs.
func r7fControlPlane(t *testing.T) *httptest.Server {
	t.Helper()
	app := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/agentcc/api-keys/bulk/":
			fmt.Fprintf(w, `{"status":true,"result":[],"snapshot":{"complete":true,"issued_ever":0},"retired":[],"config_conflicts":[],`+
				`"delegation":{"complete":true,"fetched_at":%q,"members":[`+
				`{"org_id":%q,"user_id":%q,"workspace_id":"-"},{"org_id":%q,"user_id":%q,"workspace_id":"-"}],"revoked_grants":[]}}`,
				time.Now().UTC().Format(time.RFC3339), r7fBatchOrgIn, r7fBatchUser, r7fBatchOrgOut, r7fBatchUser)
		case "/agentcc/org-configs/bulk/":
			fmt.Fprintf(w, `{"status":true,"result":{%q:%s,%q:%s}}`,
				r7fBatchOrgIn, r7fOrgConfig("127.0.0.1/32"), r7fBatchOrgOut, r7fOrgConfig("10.9.9.9/32"))
		default:
			fmt.Fprint(w, `{"status":true,"result":{}}`)
		}
	}))
	t.Cleanup(app.Close)
	return app
}

// r7fGateway is a batch gateway and the number of chat completions its
// provider has served: one per batch item that ran.
type r7fGateway struct {
	*readinessGateway
	chats *atomic.Int64
}

func r7fBatchGateway(t *testing.T, serverExtra, extra string) *r7fGateway {
	t.Helper()
	provider := startR7MediaProvider(t)
	chats := new(atomic.Int64)
	counted := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.HasSuffix(r.URL.Path, "/chat/completions") {
			chats.Add(1)
		}
		provider.Config.Handler.ServeHTTP(w, r)
	}))
	t.Cleanup(counted.Close)
	app := r7fControlPlane(t)
	g := startReadinessGateway(t, `server:
  host: 127.0.0.1
  port: %d
`+serverExtra+r7IPProviderBlock(counted.URL)+`auth:
  enabled: true
control_plane:
  url: `+app.URL+`
  sync_on_startup: true
admin:
  token: `+testAdminToken+`
`+extra)
	// Ready: past the nonce epoch E + 5 s, with the first key list, and so
	// the delegation snapshot, applied. Then both orgs' configs have loaded.
	for deadline := time.Now().Add(30 * time.Second); g.get("/readyz") != http.StatusOK; time.Sleep(20 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatal("/readyz did not answer 200 within 30 s")
		}
	}
	for _, org := range []string{r7fBatchOrgIn, r7fBatchOrgOut} {
		for deadline := time.Now().Add(15 * time.Second); ; time.Sleep(20 * time.Millisecond) {
			code, out := r7Admin(t, g, http.MethodGet, "/-/orgs/"+org+"/config", "")
			if code == http.StatusOK {
				break
			}
			if time.Now().After(deadline) {
				t.Fatalf("GET /-/orgs/%s/config -> %d %s: the app's org config never loaded", org, code, out)
			}
		}
	}
	return &r7fGateway{readinessGateway: g, chats: chats}
}

// r7fDelegation is FA's side of r7fBatchUser's console batch in org: a batch
// grant and a request envelope bound to POST /-/batches and body. The subject
// here is the IP rules, not the wire, so the envelope comes from
// auth.SignEnvelope; internal/auth and internal/server pin the wire itself
// with independent builders and the shared vectors. The gateway cannot verify
// the grant's own MAC (FA's), so any 32 bytes stand in for it.
func r7fDelegation(t *testing.T, org, body string) (envelope, grant string) {
	t.Helper()
	// /readyz answered 200, so now >= E + 5 s: the next whole second is past
	// the nonce epoch and within the 5 s of allowed clock skew.
	iat := time.Now().Unix() + 1
	grantID, err := auth.NewEnvelopeID()
	if err != nil {
		t.Fatal(err)
	}
	canonical := strings.Join([]string{"fe1", "grant", auth.EnvelopeKid, "fa", "fa-eval-grant", "-", "-",
		strconv.FormatInt(iat, 10), strconv.FormatInt(iat+600, 10), grantID, "batch", org, "-", r7fBatchUser,
		"person", "batch:" + r7fBatchRun, "eval", "-", "-"}, "\n")
	standIn := sha256.Sum256([]byte("r7f stand-in for FA's grant MAC\n" + canonical))
	grant = "fe1." + base64.RawURLEncoding.EncodeToString([]byte(canonical)) + "." + base64.RawURLEncoding.EncodeToString(standIn[:])
	id, err := auth.NewEnvelopeID()
	if err != nil {
		t.Fatal(err)
	}
	envelope, err = auth.SignEnvelope(testAdminToken, auth.EnvelopeClaims{
		Mode: "request", Kid: auth.EnvelopeKid, Iss: "fa", Aud: "gw-delegated",
		Method: http.MethodPost, Route: "/-/batches", Iat: iat, Exp: iat + 60, ID: id,
		Kind: "-", Org: org, Workspace: "-", User: r7fBatchUser, Via: "grant:" + grantID, Sub: "-",
		Scope: "batch", Body: auth.EnvelopeDigest([]byte(body)), Grant: auth.EnvelopeDigest([]byte(grant)),
	})
	if err != nil {
		t.Fatalf("sign the batch envelope: %v", err)
	}
	return envelope, grant
}

// r7fBatchBody is a two-item batch; itemExtra (empty, or `,"field":value`)
// is added to each item.
func r7fBatchBody(itemExtra string) string {
	return `{"requests":[{"model":"gpt-4o","messages":[{"role":"user","content":"a"}]` + itemExtra + `},` +
		`{"model":"gpt-4o","messages":[{"role":"user","content":"b"}]` + itemExtra + `}],"max_concurrency":2}`
}

// r7fForwarded is the request header naming forwardedFor as X-Forwarded-For,
// or no header when it is empty.
func r7fForwarded(forwardedFor string) http.Header {
	h := http.Header{}
	if forwardedFor != "" {
		h.Set("X-Forwarded-For", forwardedFor)
	}
	return h
}

// r7fSubmit posts body to /-/batches as FA does for r7fBatchUser in org (a
// fresh envelope and grant bound to it), with the extra request headers in
// header, and returns the answer's status and body.
func r7fSubmit(t *testing.T, g *r7fGateway, org, body string, header http.Header) (int, string) {
	t.Helper()
	req, _ := http.NewRequest(http.MethodPost, g.url+"/-/batches", strings.NewReader(body))
	for name, values := range header {
		req.Header[name] = append([]string(nil), values...)
	}
	req.Header.Set("Content-Type", "application/json")
	envelope, grant := r7fDelegation(t, org, body)
	req.Header.Set(auth.EnvelopeHeader, envelope)
	req.Header.Set(auth.GrantHeader, grant)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("POST /-/batches: %v", err)
	}
	raw, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	return resp.StatusCode, string(raw)
}

// r7fRunBatch submits a two-item batch as FA does for r7fBatchUser in org (a
// fresh envelope and grant, and the given forwarded address, if any), waits
// for it to finish and returns each item's status and error. A denied
// submitter is refused 403 at submit: then it checks that no batch was stored
// and no item ran, and returns nil items (r7fExpectItems accepts nil only for
// a denied submitter).
func r7fRunBatch(t *testing.T, g *r7fGateway, org, forwardedFor string) []map[string]any {
	t.Helper()
	return r7fRunBatchReadFrom(t, g, org, forwardedFor, "")
}

// r7fAdminFrom is r7Admin from the address forwardedFor names, as the node's
// one trusted ip_acl hop reports it (ip_acl.trusted_proxies: 1).
func r7fAdminFrom(t *testing.T, g *r7fGateway, path, forwardedFor string) (int, string) {
	t.Helper()
	req, _ := http.NewRequest(http.MethodGet, g.url+path, nil)
	req.Header.Set("Authorization", "Bearer "+testAdminToken)
	req.Header.Set("X-Forwarded-For", forwardedFor)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("GET %s: %v", path, err)
	}
	defer resp.Body.Close()
	b, _ := io.ReadAll(resp.Body)
	return resp.StatusCode, string(b)
}

// r7fRunBatchReadFrom is r7fRunBatch with the administrator reading the
// batch from adminFrom (a forwarded address, through r7fAdminFrom) when it is
// set: the node's network rules judge a stored batch's reads by the reader's
// address, as they judge its items by the submitter's.
func r7fRunBatchReadFrom(t *testing.T, g *r7fGateway, org, forwardedFor, adminFrom string) []map[string]any {
	t.Helper()
	return r7fRunBatchWith(t, g, org, r7fBatchBody(""), r7fForwarded(forwardedFor), adminFrom)
}

// r7fRunBatchWith is r7fRunBatchReadFrom with the batch body and the submit
// request's extra headers given.
func r7fRunBatchWith(t *testing.T, g *r7fGateway, org, body string, header http.Header, adminFrom string) []map[string]any {
	t.Helper()
	stored, chats := r7fStoredBatches(t, g, adminFrom), g.chats.Load()
	status, raw := r7fSubmit(t, g, org, body, header)
	if status == http.StatusForbidden && strings.Contains(raw, "IP address is not allowed") {
		// Refused at submit: nothing may have been stored or run. Were a
		// batch stored, its items would start at once; give them the time a
		// stored batch's items take to reach the provider here.
		if strings.Contains(raw, "batch_id") {
			t.Errorf("POST /-/batches refused with a batch: %s", raw)
		}
		time.Sleep(250 * time.Millisecond)
		if got := r7fStoredBatches(t, g, adminFrom); got != stored {
			t.Errorf("a refused submit stored a batch: %d batches, want %d", got, stored)
		}
		if got := g.chats.Load(); got != chats {
			t.Errorf("a refused submit ran %d items, want none", got-chats)
		}
		return nil
	}
	if status != http.StatusAccepted {
		t.Fatalf("POST /-/batches -> %d %s", status, raw)
	}
	var sub struct {
		BatchID string `json:"batch_id"`
	}
	if err := json.Unmarshal([]byte(raw), &sub); err != nil || sub.BatchID == "" {
		t.Fatalf("POST /-/batches body %s: no batch_id", raw)
	}
	path := fmt.Sprintf("/-/batches/%s?org_id=%s", sub.BatchID, org)
	for deadline := time.Now().Add(15 * time.Second); ; time.Sleep(20 * time.Millisecond) {
		code, out := r7fAdminGet(t, g, path, adminFrom)
		if code != http.StatusOK {
			t.Fatalf("GET %s -> %d %s", path, code, out)
		}
		var b struct {
			Status  string           `json:"status"`
			Results []map[string]any `json:"results"`
		}
		if err := json.Unmarshal([]byte(out), &b); err != nil {
			t.Fatalf("GET %s body %s: %v", path, out, err)
		}
		if b.Status == "completed" || b.Status == "cancelled" {
			if len(b.Results) != 2 {
				t.Fatalf("batch %s: %d results, want 2: %s", sub.BatchID, len(b.Results), out)
			}
			return b.Results
		}
		if time.Now().After(deadline) {
			t.Fatalf("batch %s still %s after 15 s", sub.BatchID, b.Status)
		}
	}
}

// r7fExpectItems checks a batch's items: an allowed submitter's must all
// succeed, and a denied submitter must have been refused at submit (nil
// items, from r7fRunBatch). An allowed submit that is refused, and a denied
// submit that is accepted, both fail.
func r7fExpectItems(t *testing.T, what string, items []map[string]any, allowed bool) {
	t.Helper()
	if items == nil {
		if allowed {
			t.Errorf("%s: POST /-/batches refused 403 \"Access denied: IP address is not allowed\"; want the batch accepted and its items run", what)
		}
		return
	}
	for i, item := range items {
		status, _ := item["status"].(string)
		errText := fmt.Sprint(item["error"])
		switch {
		case allowed && status != "success":
			t.Errorf("%s: item %d status %q error %s; want success", what, i, status, errText)
		case !allowed:
			t.Errorf("%s: item %d status %q error %s; want the submit refused 403 \"Access denied: IP address is not allowed\", with no batch", what, i, status, errText)
		}
	}
}

// r7fAdminGet is the administrator's GET of path, from adminFrom (a
// forwarded address, through r7fAdminFrom) when it is set.
func r7fAdminGet(t *testing.T, g *r7fGateway, path, adminFrom string) (int, string) {
	t.Helper()
	if adminFrom != "" {
		return r7fAdminFrom(t, g, path, adminFrom)
	}
	return r7Admin(t, g.readinessGateway, http.MethodGet, path, "")
}

// r7fStoredBatches is the number of batches the gateway holds, from the
// administrator's inventory (GET /-/batches), read from adminFrom as
// r7fAdminGet reads.
func r7fStoredBatches(t *testing.T, g *r7fGateway, adminFrom string) int {
	t.Helper()
	code, out := r7fAdminGet(t, g, "/-/batches", adminFrom)
	if code != http.StatusOK {
		t.Fatalf("GET /-/batches -> %d %s", code, out)
	}
	var inv struct {
		Batches *[]json.RawMessage `json:"batches"`
	}
	if err := json.Unmarshal([]byte(out), &inv); err != nil || inv.Batches == nil {
		t.Fatalf("GET /-/batches body %s: no batches list (%v)", out, err)
	}
	return len(*inv.Batches)
}

func TestR7fBatchItemsAreJudgedByTheSubmittingAddress(t *testing.T) {
	t.Run("org ip_acl, node switch off, trusted proxy set", func(t *testing.T) {
		g := r7fBatchGateway(t, r7iUnusedProxy, "")
		r7fExpectItems(t, "submit from 127.0.0.1, org allow list [127.0.0.1/32]",
			r7fRunBatch(t, g, r7fBatchOrgIn, ""), true)
		r7fExpectItems(t, "submit from 127.0.0.1, org allow list [10.9.9.9/32]",
			r7fRunBatch(t, g, r7fBatchOrgOut, ""), false)
	})

	t.Run("node ip_acl.enabled, no trusted proxy", func(t *testing.T) {
		g := r7fBatchGateway(t, "", "ip_acl:\n  enabled: true\n")
		r7fExpectItems(t, "ip_acl.enabled, submit from 127.0.0.1, org allow list [127.0.0.1/32]",
			r7fRunBatch(t, g, r7fBatchOrgIn, ""), true)
		r7fExpectItems(t, "ip_acl.enabled, submit from 127.0.0.1, org allow list [10.9.9.9/32]",
			r7fRunBatch(t, g, r7fBatchOrgOut, ""), false)
	})

	// The node's own allow list judges a batch's items by the same address
	// (the org's list allows it, so only the node's list decides), and a
	// submitter it refuses is refused at submit. It also judges who reads the
	// batches: the administrator reads them from 192.0.2.50, which the list
	// admits, through the node's one trusted ip_acl hop; the submitter sends
	// no forwarded address, so its own address, 127.0.0.1, is the one it and
	// its items are judged by.
	t.Run("node ip_acl allow list", func(t *testing.T) {
		for _, c := range []struct {
			allow   string
			allowed bool
		}{{"127.0.0.1/32", true}, {"10.9.9.9/32", false}} {
			g := r7fBatchGateway(t, "", "ip_acl:\n  enabled: true\n  trusted_proxies: 1\n  allow: [\""+c.allow+"\", \"192.0.2.50/32\"]\n")
			r7fExpectItems(t, "node allow list ["+c.allow+", 192.0.2.50/32], submit from 127.0.0.1, org allow list [127.0.0.1/32]",
				r7fRunBatchReadFrom(t, g, r7fBatchOrgIn, "", "192.0.2.50"), c.allowed)
		}
	})

	// Behind a trusted proxy the submitting address is the one the proxy
	// vouches for, as on any request. The first batch's items are allowed
	// only because they carry the submit's X-Forwarded-For: judged by the
	// proxy's own address, 127.0.0.1, they would be refused.
	t.Run("forwarded address from a trusted proxy", func(t *testing.T) {
		g := r7fBatchGateway(t, "  trusted_proxies: [\"127.0.0.1/32\"]\n", "")
		r7fExpectItems(t, "submit forwarded for 10.9.9.9, org allow list [10.9.9.9/32]",
			r7fRunBatch(t, g, r7fBatchOrgOut, "10.9.9.9"), true)
		r7fExpectItems(t, "submit forwarded for 10.9.9.9, org allow list [127.0.0.1/32]",
			r7fRunBatch(t, g, r7fBatchOrgIn, "10.9.9.9"), false)
		r7fExpectItems(t, "submit from the proxy itself, org allow list [10.9.9.9/32]",
			r7fRunBatch(t, g, r7fBatchOrgOut, ""), false)
	})

	// An address header no trusted proxy vouches for changes nothing. The
	// submit from 127.0.0.1 (no trusted proxy is the peer) names a denied
	// address, 10.9.9.9, in X-Forwarded-For and X-Real-IP; CallerFor copies
	// both onto every item's request, and each item also asks for them in
	// its own body (extra_headers). The items are still judged by the
	// submitter's allowed address, 127.0.0.1, and run; and the same headers
	// naming an allowed address do not get a refused submitter in.
	t.Run("spoofed address headers", func(t *testing.T) {
		spoofed := http.Header{}
		spoofed.Set("X-Forwarded-For", "10.9.9.9")
		spoofed.Set("X-Real-IP", "10.9.9.9")
		itemSpoof := r7fBatchBody(`,"extra_headers":{"X-Forwarded-For":"10.9.9.9","X-Real-IP":"10.9.9.9"}`)
		for _, c := range []struct{ name, serverExtra, extra string }{
			{"org allow list, untrusted peer", r7iUnusedProxy, ""},
			{"node allow list [127.0.0.1/32], no trusted proxy", "", "ip_acl:\n  enabled: true\n  allow: [\"127.0.0.1/32\"]\n"},
		} {
			g := r7fBatchGateway(t, c.serverExtra, c.extra)
			r7fExpectItems(t, c.name+": submit from 127.0.0.1 claiming 10.9.9.9, org allow list [127.0.0.1/32]",
				r7fRunBatchWith(t, g, r7fBatchOrgIn, itemSpoof, spoofed, ""), true)
			r7fExpectItems(t, c.name+": submit from 127.0.0.1 claiming 10.9.9.9, org allow list [10.9.9.9/32]",
				r7fRunBatchWith(t, g, r7fBatchOrgOut, itemSpoof, spoofed, ""), false)
		}
	})
}

// The shipped texts say how a batch's items are judged: by the address that
// submitted the batch (config.example.yaml in the org-sections note and in
// the ip_acl block, the Helm chart's values.yaml, release note U16).
func TestR7fBatchIPRuleTextsMatchTheGateway(t *testing.T) {
	stale := []*regexp.Regexp{
		regexp.MustCompile(`(?i)batch[^.]{0,80}no client IP`),
		regexp.MustCompile(`(?i)refuses every (item of an admin batch|/-/batches item)`),
		regexp.MustCompile(`(?i)every item of an admin batch[^.]{0,40}fails`),
	}
	const want = "by the address that submitted the batch"
	for _, f := range []struct {
		path string
		min  int
	}{
		{"../../config.example.yaml", 2},
		{"../../../deploy/helm/futureagi/values.yaml", 1},
		{"../../../docs/gateway/release-notes.md", 1},
	} {
		raw, err := os.ReadFile(f.path)
		if err != nil {
			if os.IsNotExist(err) && strings.HasPrefix(f.path, "../../../docs/") {
				continue
			}
			t.Fatal(err)
		}
		// Comments wrap: read each file as one line of words, without the
		// YAML comment markers.
		text := strings.Join(strings.Fields(strings.ReplaceAll(string(raw), "#", " ")), " ")
		for _, re := range stale {
			if m := re.FindString(text); m != "" {
				t.Errorf("%s says %q: a batch's items carry the submitting address", f.path, m)
			}
		}
		if n := strings.Count(text, want); n < f.min {
			t.Errorf("%s says %q %d times, want at least %d", f.path, want, n, f.min)
		}
	}
}

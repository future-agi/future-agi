package connectorproxy

import (
	"crypto/sha256"
	"encoding/hex"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pcae"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
)

func TestP0_1_ConnectorProxyClientHeaderCannotBypassServerClassifierOrFailClosed(t *testing.T) {
	now := time.Unix(1_765_000_000, 0)
	secret := []byte("connectorproxy-p01-secret-32byte")
	v, err := pcae.NewVerifier(pcae.VerifierConfig{
		Keys: map[string]pcae.SigningKey{
			"k1": {Algorithm: pcae.AlgHMACSHA256, HMACSecret: secret},
		},
		Now: func() time.Time { return now },
	})
	if err != nil {
		t.Fatalf("NewVerifier: %v", err)
	}
	gate := pcae.NewGate(v)
	gate.FailClosedOnUnknown = true

	upstreamCalls := 0
	h, _, _ := proxyHarness(t, func(r *http.Request) (*http.Response, error) {
		upstreamCalls++
		return proxyResponse(200, `{"ok":true}`), nil
	})
	h.WithPCAEGate(gate, func(_ string, method, path string) pcae.EffectClass {
		if method == "POST" && strings.HasPrefix(path, "/wires") {
			return pcae.EffectIrreversible
		}
		if method == "POST" && strings.HasPrefix(path, "/unclassified") {
			return "" // unknown effect
		}
		return pcae.EffectPure
	}).WithTenantResolver(func(_ *http.Request) string { return "tenant-a" })

	// 1. Server classifies POST /wires as EffectIrreversible; client tries to downgrade with X-Omega-Effect-Class.
	for _, spoof := range []string{"pure", "reversible", "idempotent", "bogus"} {
		req := httptest.NewRequest(http.MethodPost, "/v1/connectors/mine/proxy",
			strings.NewReader(`{"method":"POST","path":"/wires","body":{"amount":500}}`))
		req.Header.Set(pcae.HeaderEffectClass, spoof)
		w := httptest.NewRecorder()
		h.Serve(w, req, "mine")
		if w.Code != http.StatusForbidden || upstreamCalls != 0 {
			t.Fatalf("P0-1 bypass: spoof header %q bypassed EffectIrreversible (code=%d upstream=%d body=%s)",
				spoof, w.Code, upstreamCalls, w.Body.String())
		}
	}

	// 2. Server returns "" (unknown) with FailClosedOnUnknown=true; client sends "pure" or "bogus" -> MUST fail closed.
	for _, spoof := range []string{"", "pure", "bogus"} {
		req := httptest.NewRequest(http.MethodPost, "/v1/connectors/mine/proxy",
			strings.NewReader(`{"method":"POST","path":"/unclassified","body":{}}`))
		if spoof != "" {
			req.Header.Set(pcae.HeaderEffectClass, spoof)
		}
		w := httptest.NewRecorder()
		h.Serve(w, req, "mine")
		if w.Code != http.StatusForbidden || upstreamCalls != 0 {
			t.Fatalf("P0-1 bypass: spoof header %q bypassed FailClosedOnUnknown (code=%d upstream=%d body=%s)",
				spoof, w.Code, upstreamCalls, w.Body.String())
		}
	}
}

func TestP0_3_ConnectorProxyTenantStateRootAndHeaderBinding(t *testing.T) {
	now := time.Unix(1_765_000_000, 0)
	secret := []byte("connectorproxy-p03-secret-32byte")
	v, err := pcae.NewVerifier(pcae.VerifierConfig{
		Keys: map[string]pcae.SigningKey{
			"k1": {Algorithm: pcae.AlgHMACSHA256, HMACSecret: secret},
		},
		Now: func() time.Time { return now },
	})
	if err != nil {
		t.Fatalf("NewVerifier: %v", err)
	}
	gate := pcae.NewGate(v)

	serverRootSum := sha256.Sum256([]byte("server-authoritative-root-v2"))
	serverRoot := hex.EncodeToString(serverRootSum[:])
	staleRootSum := sha256.Sum256([]byte("stale-root-v1"))
	staleRoot := hex.EncodeToString(staleRootSum[:])

	upstreamCalls := 0
	h, _, _ := proxyHarness(t, func(r *http.Request) (*http.Response, error) {
		upstreamCalls++
		return proxyResponse(200, `{"wire":"ok"}`), nil
	})
	h.WithPCAEGate(gate, func(_ string, method, _ string) pcae.EffectClass {
		if method == "POST" {
			return pcae.EffectIrreversible
		}
		return pcae.EffectPure
	}).WithStateRootResolver(func(_ *http.Request, _, _ string) (string, error) {
		return serverRoot, nil
	})

	signCert := func(tenant, stateRoot string, headers http.Header, nonce int64) string {
		cert := &pcae.ProofCertificate{
			CertificateID:    "cert-p03",
			TenantID:         tenant,
			ToolName:         "mine:POST:/wires",
			EffectClass:      pcae.EffectIrreversible,
			ActionDigest:     pcae.ComputeActionDigestWithHeaders("mine", "POST", "/wires", nil, headers, []byte(`{"amount":100}`)),
			StateRootHash:    stateRoot,
			InvariantsPassed: []string{"ok"},
			Nonce:            nonce,
			IssuedAtMs:       now.UnixMilli(),
			ExpiresAtMs:      now.Add(time.Minute).UnixMilli(),
			KeyID:            "k1",
		}
		if err := pcae.SignHMAC(cert, secret); err != nil {
			t.Fatalf("SignHMAC: %v", err)
		}
		enc, err := pcae.EncodeCertificateHeader(cert)
		if err != nil {
			t.Fatalf("EncodeCertificateHeader: %v", err)
		}
		return enc
	}

	payloadNoHdr := `{"method":"POST","path":"/wires","body":{"amount":100}}`

	// Wire real middleware.KeyAuth with two org keys to prove TenantID comes strictly
	// from authenticated server KeyIdentity (never untrusted X-Omega-Tenant-ID).
	ks := auth.NewKeyStore(config.AuthConfig{
		Enabled: true,
		Keys: []config.AuthKeyConfig{
			{Name: "att", Key: "sk-test-attacker-key", Metadata: map[string]string{"org_id": "tenant-attacker"}},
			{Name: "vic", Key: "sk-test-victim-key", Metadata: map[string]string{"org_id": "tenant-victim"}},
		},
	})
	serveAuthed := func(w *httptest.ResponseRecorder, req *http.Request, bearer string) {
		req.Header.Set("Authorization", "Bearer "+bearer)
		authed := middleware.KeyAuth(ks, true, nil)(http.HandlerFunc(func(rw http.ResponseWriter, rr *http.Request) {
			h.Serve(rw, rr, "mine")
		}))
		authed.ServeHTTP(w, req)
	}

	// 1. Cross-tenant spoof: authenticated KeyIdentity is tenant-attacker, cert + header claim tenant-victim -> BLOCKED!
	reqCrossTenant := httptest.NewRequest(http.MethodPost, "/v1/connectors/mine/proxy", strings.NewReader(payloadNoHdr))
	reqCrossTenant.Header.Set(pcae.HeaderTenantID, "tenant-victim")
	reqCrossTenant.Header.Set(pcae.HeaderCertificate, signCert("tenant-victim", serverRoot, nil, 1))
	wCross := httptest.NewRecorder()
	serveAuthed(wCross, reqCrossTenant, "sk-test-attacker-key")
	if wCross.Code != http.StatusForbidden || upstreamCalls != 0 {
		t.Fatalf("P0-3 bypass: cross-tenant header spoof succeeded (code=%d upstream=%d body=%s)", wCross.Code, upstreamCalls, wCross.Body.String())
	}

	// 2. Omitting X-Omega-State-Root CANNOT bypass server-authoritative state root binding!
	reqStaleRoot := httptest.NewRequest(http.MethodPost, "/v1/connectors/mine/proxy", strings.NewReader(payloadNoHdr))
	reqStaleRoot.Header.Set(pcae.HeaderCertificate, signCert("tenant-victim", staleRoot, nil, 2))
	wStale := httptest.NewRecorder()
	serveAuthed(wStale, reqStaleRoot, "sk-test-victim-key")
	if wStale.Code != http.StatusForbidden || upstreamCalls != 0 {
		t.Fatalf("P0-3 bypass: omitted state root header bypassed server state root verification (code=%d upstream=%d body=%s)", wStale.Code, upstreamCalls, wStale.Body.String())
	}

	// 3. Forwarded vendor header tampering MUST invalidate ActionDigest!
	// Cert was signed for empty headers, attacker injects X-Stripe-Account: acct_victim.
	payloadTamperedHdr := `{"method":"POST","path":"/wires","headers":{"X-Stripe-Account":"acct_victim"},"body":{"amount":100}}`
	reqHdrTamper := httptest.NewRequest(http.MethodPost, "/v1/connectors/mine/proxy", strings.NewReader(payloadTamperedHdr))
	reqHdrTamper.Header.Set(pcae.HeaderCertificate, signCert("tenant-victim", serverRoot, nil, 3))
	wTamper := httptest.NewRecorder()
	serveAuthed(wTamper, reqHdrTamper, "sk-test-victim-key")
	if wTamper.Code != http.StatusForbidden || upstreamCalls != 0 {
		t.Fatalf("P0-3 bypass: tampered forwarded header bypassed ActionDigest (code=%d upstream=%d body=%s)", wTamper.Code, upstreamCalls, wTamper.Body.String())
	}

	// 4. Legitimate request with matching authenticated tenant, server state root, and bound forwarded headers -> 200 OK!
	signedHdrs := http.Header{"X-Stripe-Account": {"acct_legit"}}
	payloadValidHdr := `{"method":"POST","path":"/wires","headers":{"X-Stripe-Account":"acct_legit"},"body":{"amount":100}}`
	reqValid := httptest.NewRequest(http.MethodPost, "/v1/connectors/mine/proxy", strings.NewReader(payloadValidHdr))
	reqValid.Header.Set(pcae.HeaderCertificate, signCert("tenant-victim", serverRoot, signedHdrs, 4))
	wValid := httptest.NewRecorder()
	serveAuthed(wValid, reqValid, "sk-test-victim-key")
	if wValid.Code != http.StatusOK || upstreamCalls != 1 {
		t.Fatalf("valid bound connector proxy request failed: code=%d upstream=%d body=%s", wValid.Code, upstreamCalls, wValid.Body.String())
	}
}

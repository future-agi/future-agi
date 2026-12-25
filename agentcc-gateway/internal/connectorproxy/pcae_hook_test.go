package connectorproxy

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/guardrails/pcae"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
)

func TestConnectorProxyPCAEFailClosedIrreversibleHook(t *testing.T) {
	now := time.Unix(1_765_000_000, 0)
	secret := []byte("connectorproxy-pcae-hmac-secret!")
	verifier, err := pcae.NewVerifier(pcae.VerifierConfig{
		Keys: map[string]pcae.SigningKey{
			"gw-key-1": {Algorithm: pcae.AlgHMACSHA256, HMACSecret: secret},
		},
		Now: func() time.Time { return now },
	})
	if err != nil {
		t.Fatalf("NewVerifier: %v", err)
	}
	gate := pcae.NewGate(verifier, "ledger_balanced")

	upstreamCalls := 0
	h, _, auth := proxyHarness(t, func(r *http.Request) (*http.Response, error) {
		upstreamCalls++
		return proxyResponse(200, `{"wire":"sent"}`), nil
	})
	h.WithPCAEGate(gate, func(_ string, method, path string) pcae.EffectClass {
		if method == "POST" && strings.HasPrefix(path, "/wires") {
			return pcae.EffectIrreversible
		}
		return pcae.EffectPure
	}).WithTenantResolver(func(_ *http.Request) string {
		return "tenant-fin"
	})

	payload := `{"method":"POST","path":"/wires","body":{"amount":1000}}`
	actionDigest := pcae.ComputeActionDigest("mine", "POST", "/wires", nil, []byte(`{"amount":1000}`))
	rootSum := sha256.Sum256([]byte("state-root-99"))
	stateRoot := hex.EncodeToString(rootSum[:])

	// 1. Uncertified irreversible connector proxy call -> HTTP 403 fail-closed, 0 upstream calls.
	reqNoCert := httptest.NewRequest(http.MethodPost, "/v1/connectors/mine/proxy", strings.NewReader(payload))
	reqNoCert.Header.Set(pcae.HeaderTenantID, "tenant-fin")
	wNoCert := httptest.NewRecorder()
	h.Serve(wNoCert, reqNoCert, "mine")
	if wNoCert.Code != http.StatusForbidden || upstreamCalls != 0 {
		t.Fatalf("uncertified irreversible proxy call not blocked: code=%d body=%s upstreamCalls=%d",
			wNoCert.Code, wNoCert.Body.String(), upstreamCalls)
	}

	// 2. Valid PCAE certificate -> HTTP 200, 1 upstream call, verified header set.
	cert := &pcae.ProofCertificate{
		CertificateID:    "proxy-cert-1",
		TenantID:         "tenant-fin",
		ToolName:         "mine:POST:/wires",
		EffectClass:      pcae.EffectIrreversible,
		ActionDigest:     actionDigest,
		StateRootHash:    stateRoot,
		InvariantsPassed: []string{"ledger_balanced"},
		Nonce:            1,
		IssuedAtMs:       now.UnixMilli(),
		ExpiresAtMs:      now.Add(60 * time.Second).UnixMilli(),
		KeyID:            "gw-key-1",
	}
	if err := pcae.SignHMAC(cert, secret); err != nil {
		t.Fatalf("SignHMAC: %v", err)
	}
	encoded, err := pcae.EncodeCertificateHeader(cert)
	if err != nil {
		t.Fatalf("EncodeCertificateHeader: %v", err)
	}

	// A limit refuses first, so the certificate is still good for the next try.
	auth.Admit = func(context.Context) (*mcp.AuthOverride, func(bool), *mcp.Denial) {
		return nil, nil, &mcp.Denial{Code: "tool_rate_limited"}
	}
	reqLimited := httptest.NewRequest(http.MethodPost, "/v1/connectors/mine/proxy", strings.NewReader(payload))
	reqLimited.Header.Set(pcae.HeaderTenantID, "tenant-fin")
	reqLimited.Header.Set(pcae.HeaderStateRoot, stateRoot)
	reqLimited.Header.Set(pcae.HeaderCertificate, encoded)
	wLimited := httptest.NewRecorder()
	h.Serve(wLimited, reqLimited, "mine")
	if wLimited.Code != http.StatusTooManyRequests || upstreamCalls != 0 {
		t.Fatalf("call over a limit: code=%d body=%s upstreamCalls=%d", wLimited.Code, wLimited.Body.String(), upstreamCalls)
	}
	auth.Admit = nil

	reqValid := httptest.NewRequest(http.MethodPost, "/v1/connectors/mine/proxy", strings.NewReader(payload))
	reqValid.Header.Set(pcae.HeaderTenantID, "tenant-fin")
	reqValid.Header.Set(pcae.HeaderStateRoot, stateRoot)
	reqValid.Header.Set(pcae.HeaderCertificate, encoded)
	wValid := httptest.NewRecorder()
	h.Serve(wValid, reqValid, "mine")
	if wValid.Code != http.StatusOK || upstreamCalls != 1 || wValid.Header().Get(pcae.HeaderVerified) != "true" {
		t.Fatalf("valid certified call failed: code=%d body=%s upstreamCalls=%d verified=%q",
			wValid.Code, wValid.Body.String(), upstreamCalls, wValid.Header().Get(pcae.HeaderVerified))
	}

	// 3. Replay of the exact same certificate -> HTTP 403 fail-closed, upstream NOT called again.
	reqReplay := httptest.NewRequest(http.MethodPost, "/v1/connectors/mine/proxy", strings.NewReader(payload))
	reqReplay.Header.Set(pcae.HeaderTenantID, "tenant-fin")
	reqReplay.Header.Set(pcae.HeaderStateRoot, stateRoot)
	reqReplay.Header.Set(pcae.HeaderCertificate, encoded)
	wReplay := httptest.NewRecorder()
	h.Serve(wReplay, reqReplay, "mine")
	if wReplay.Code != http.StatusForbidden || upstreamCalls != 1 {
		t.Fatalf("replayed cert not blocked: code=%d body=%s upstreamCalls=%d",
			wReplay.Code, wReplay.Body.String(), upstreamCalls)
	}

	// 4. Tampered body with fresh valid-signature cert for original body -> HTTP 403 fail-closed.
	tamperedPayload := `{"method":"POST","path":"/wires","body":{"amount":999999}}`
	cert2 := *cert
	cert2.CertificateID = "proxy-cert-2"
	cert2.Nonce = 2
	_ = pcae.SignHMAC(&cert2, secret)
	encoded2, _ := pcae.EncodeCertificateHeader(&cert2)

	reqTampered := httptest.NewRequest(http.MethodPost, "/v1/connectors/mine/proxy", strings.NewReader(tamperedPayload))
	reqTampered.Header.Set(pcae.HeaderTenantID, "tenant-fin")
	reqTampered.Header.Set(pcae.HeaderStateRoot, stateRoot)
	reqTampered.Header.Set(pcae.HeaderCertificate, encoded2)
	wTampered := httptest.NewRecorder()
	h.Serve(wTampered, reqTampered, "mine")
	if wTampered.Code != http.StatusForbidden || upstreamCalls != 1 {
		t.Fatalf("tampered body not blocked: code=%d body=%s upstreamCalls=%d",
			wTampered.Code, wTampered.Body.String(), upstreamCalls)
	}

	// 5. Irreversible header against a Handler with NO PCAE gate configured -> fail-closed HTTP 403!
	hNoGate, _, _ := proxyHarness(t, func(r *http.Request) (*http.Response, error) {
		t.Fatal("upstream must never be invoked when irreversible call lacks verifier")
		return nil, nil
	})
	reqUnconfigured := httptest.NewRequest(http.MethodPost, "/v1/connectors/mine/proxy", strings.NewReader(payload))
	reqUnconfigured.Header.Set(pcae.HeaderEffectClass, string(pcae.EffectIrreversible))
	wUnconfigured := httptest.NewRecorder()
	hNoGate.Serve(wUnconfigured, reqUnconfigured, "mine")
	if wUnconfigured.Code != http.StatusForbidden {
		t.Fatalf("expected fail-closed 403 when verifier unconfigured, got %d body=%s",
			wUnconfigured.Code, wUnconfigured.Body.String())
	}
}

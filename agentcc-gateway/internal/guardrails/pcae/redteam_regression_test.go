package pcae

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"math"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestP0_1_PCAEMiddlewareClientCannotDowngradeOrBypassFailClosed(t *testing.T) {
	now := time.Unix(1_765_000_000, 0)
	secret := []byte("pcae-p01-test-hmac-secret-32byte")
	v, err := NewVerifier(VerifierConfig{
		Keys: map[string]SigningKey{
			"k1": {Algorithm: AlgHMACSHA256, HMACSecret: secret},
		},
		Now: func() time.Time { return now },
	})
	if err != nil {
		t.Fatalf("NewVerifier: %v", err)
	}
	gate := NewGate(v)
	gate.FailClosedOnUnknown = true

	// 1. EnforceCall MUST treat invalid/unknown EffectClass as fail-closed when FailClosedOnUnknown=true.
	for _, bogus := range []EffectClass{"", "unknown", "bogus", "PURE", "safe"} {
		err := gate.EnforceCall(ActionContext{
			TenantID:     "t-1",
			ToolName:     "tool.op",
			EffectClass:  bogus,
			ActionDigest: sha256Hex("op"),
		}, nil)
		if err == nil {
			t.Fatalf("P0-1 regression: EnforceCall allowed invalid effect class %q with FailClosedOnUnknown=true", bogus)
		}
	}

	// 2. HTTPMiddleware: server extractor returns EffectIrreversible; attacker sends X-Omega-Effect-Class: pure / bogus.
	var hits atomic.Int64
	mwIrrev := HTTPMiddleware(gate, func(_ *http.Request) (ActionContext, error) {
		return ActionContext{
			TenantID:     "t-1",
			ToolName:     "bank.wire",
			EffectClass:  EffectIrreversible,
			ActionDigest: sha256Hex("wire"),
		}, nil
	}, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		hits.Add(1)
		w.WriteHeader(http.StatusOK)
	}))

	for _, hdr := range []string{"pure", "reversible", "idempotent", "bogus"} {
		req := httptest.NewRequest(http.MethodPost, "/wire", nil)
		req.Header.Set(HeaderEffectClass, hdr)
		rec := httptest.NewRecorder()
		mwIrrev.ServeHTTP(rec, req)
		if rec.Code != http.StatusForbidden || hits.Load() != 0 {
			t.Fatalf("P0-1 regression: client header %q bypassed server EffectIrreversible (code=%d hits=%d)", hdr, rec.Code, hits.Load())
		}
	}

	// 3. HTTPMiddleware: server extractor returns empty (unclassified) with FailClosedOnUnknown=true;
	// client sending X-Omega-Effect-Class: pure MUST NOT bypass fail-closed.
	mwUnknown := HTTPMiddleware(gate, func(_ *http.Request) (ActionContext, error) {
		return ActionContext{
			TenantID:     "t-1",
			ToolName:     "unknown.op",
			EffectClass:  "",
			ActionDigest: sha256Hex("unknown"),
		}, nil
	}, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		hits.Add(1)
		w.WriteHeader(http.StatusOK)
	}))

	reqDowngrade := httptest.NewRequest(http.MethodPost, "/unknown", nil)
	reqDowngrade.Header.Set(HeaderEffectClass, "pure")
	recDowngrade := httptest.NewRecorder()
	mwUnknown.ServeHTTP(recDowngrade, reqDowngrade)
	if recDowngrade.Code != http.StatusForbidden || hits.Load() != 0 {
		t.Fatalf("P0-1 regression: client header 'pure' bypassed FailClosedOnUnknown (code=%d hits=%d)", recDowngrade.Code, hits.Load())
	}

	// 4. Client header CAN escalate a server-classified pure call to irreversible (requiring proof).
	mwPure := HTTPMiddleware(gate, func(_ *http.Request) (ActionContext, error) {
		return ActionContext{
			TenantID:     "t-1",
			ToolName:     "read.op",
			EffectClass:  EffectPure,
			ActionDigest: sha256Hex("read"),
		}, nil
	}, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		hits.Add(1)
		w.WriteHeader(http.StatusOK)
	}))

	reqEscalate := httptest.NewRequest(http.MethodPost, "/read", nil)
	reqEscalate.Header.Set(HeaderEffectClass, string(EffectIrreversible))
	recEscalate := httptest.NewRecorder()
	mwPure.ServeHTTP(recEscalate, reqEscalate)
	if recEscalate.Code != http.StatusForbidden || hits.Load() != 0 {
		t.Fatalf("expected client escalation to irreversible to require proof (code=%d hits=%d)", recEscalate.Code, hits.Load())
	}
}

func TestP1_6_TTLInt64OverflowAndMaxInt64NonceBlocked(t *testing.T) {
	now := time.Unix(1_765_000_000, 0)
	secret := []byte("pcae-p16-overflow-test-secret-32")
	v, err := NewVerifier(VerifierConfig{
		Keys: map[string]SigningKey{
			"k1": {Algorithm: AlgHMACSHA256, HMACSecret: secret},
		},
		MaxTTL: 5 * time.Minute,
		Now:    func() time.Time { return now },
	})
	if err != nil {
		t.Fatalf("NewVerifier: %v", err)
	}

	actx := ActionContext{
		TenantID:      "t-overflow",
		ToolName:      "bank.wire",
		EffectClass:   EffectIrreversible,
		ActionDigest:  sha256Hex("wire-1"),
		StateRootHash: sha256Hex("root-1"),
	}

	// Exploit: negative IssuedAtMs + huge positive ExpiresAtMs wraps int64(ExpiresAtMs - IssuedAtMs) < 0.
	immortal := &ProofCertificate{
		CertificateID:    "cert-immortal",
		TenantID:         actx.TenantID,
		ToolName:         actx.ToolName,
		EffectClass:      EffectIrreversible,
		ActionDigest:     actx.ActionDigest,
		StateRootHash:    actx.StateRootHash,
		InvariantsPassed: []string{"ok"},
		Nonce:            1,
		IssuedAtMs:       -5_000_000_000_000_000_000,
		ExpiresAtMs:      5_000_000_000_000_000_000,
		KeyID:            "k1",
	}
	if err := SignHMAC(immortal, secret); err != nil {
		t.Fatalf("SignHMAC: %v", err)
	}
	if err := v.VerifyCertificate(immortal, actx); err != ErrCertificateTTL {
		t.Fatalf("P1-6 regression: int64 TTL overflow not rejected with ErrCertificateTTL, got %v", err)
	}

	// Non-positive IssuedAtMs (0) must also fail closed.
	zeroIssued := *immortal
	zeroIssued.IssuedAtMs = 0
	zeroIssued.ExpiresAtMs = now.Add(time.Minute).UnixMilli()
	_ = SignHMAC(&zeroIssued, secret)
	if err := v.VerifyCertificate(&zeroIssued, actx); err != ErrCertificateTTL {
		t.Fatalf("expected ErrCertificateTTL for IssuedAtMs=0, got %v", err)
	}

	// math.MaxInt64 nonce must be rejected so it cannot permanently brick a principal.
	maxNonce := *immortal
	maxNonce.IssuedAtMs = now.UnixMilli()
	maxNonce.ExpiresAtMs = now.Add(time.Minute).UnixMilli()
	maxNonce.Nonce = math.MaxInt64
	if err := SignHMAC(&maxNonce, secret); err != ErrNonceInvalid {
		t.Fatalf("expected ErrNonceInvalid for math.MaxInt64 nonce on SignHMAC, got %v", err)
	}
	if err := v.VerifyCertificate(&maxNonce, actx); err != ErrNonceInvalid {
		t.Fatalf("expected ErrNonceInvalid for math.MaxInt64 nonce on Verify, got %v", err)
	}
}

func TestP1_6_ReplayShardExpiryPruningPreventsPermanentLockout(t *testing.T) {
	now := time.Unix(1_765_000_000, 0)
	secret := []byte("pcae-p16-shard-prune-secret-32by")
	v, err := NewVerifier(VerifierConfig{
		Keys: map[string]SigningKey{
			"k1": {Algorithm: AlgHMACSHA256, HMACSecret: secret},
		},
		MaxTTL:              2 * time.Minute,
		ReplayShards:        1,
		MaxReplayPrincipals: 16,
		Now:                 func() time.Time { return now },
	})
	if err != nil {
		t.Fatalf("NewVerifier: %v", err)
	}

	makeSigned := func(tenant string, nonce int64, issued, exp time.Time) (*ProofCertificate, ActionContext) {
		actx := ActionContext{
			TenantID:      tenant,
			ToolName:      "bank.wire",
			EffectClass:   EffectIrreversible,
			ActionDigest:  sha256Hex(tenant),
			StateRootHash: sha256Hex("root"),
		}
		cert := &ProofCertificate{
			CertificateID:    fmt.Sprintf("c-%s-%d", tenant, nonce),
			TenantID:         tenant,
			ToolName:         actx.ToolName,
			EffectClass:      EffectIrreversible,
			ActionDigest:     actx.ActionDigest,
			StateRootHash:    actx.StateRootHash,
			InvariantsPassed: []string{"ok"},
			Nonce:            nonce,
			IssuedAtMs:       issued.UnixMilli(),
			ExpiresAtMs:      exp.UnixMilli(),
			KeyID:            "k1",
		}
		if err := SignHMAC(cert, secret); err != nil {
			t.Fatalf("SignHMAC: %v", err)
		}
		return cert, actx
	}

	// Fill all 16 active principals on shard 0.
	firstCert, firstCtx := makeSigned("tenant-0", 1, now, now.Add(30*time.Second))
	if err := v.VerifyCertificate(firstCert, firstCtx); err != nil {
		t.Fatalf("tenant-0 failed: %v", err)
	}
	for i := 1; i < 16; i++ {
		c, ctx := makeSigned(fmt.Sprintf("tenant-%d", i), 1, now, now.Add(30*time.Second))
		if err := v.VerifyCertificate(c, ctx); err != nil {
			t.Fatalf("tenant-%d failed: %v", i, err)
		}
	}

	// While all 16 are still unexpired, a 17th principal must fail closed with ErrReplayCapacity.
	c17, ctx17 := makeSigned("tenant-16", 1, now, now.Add(30*time.Second))
	if err := v.VerifyCertificate(c17, ctx17); err != ErrReplayCapacity {
		t.Fatalf("expected ErrReplayCapacity when all 16 principals active, got %v", err)
	}

	// Advance clock past expiry of the initial 16 certs -> stale principals must be pruned,
	// preventing permanent shard lockout DoS!
	now = now.Add(35 * time.Second)
	c17Fresh, ctx17Fresh := makeSigned("tenant-16", 1, now, now.Add(30*time.Second))
	if err := v.VerifyCertificate(c17Fresh, ctx17Fresh); err != nil {
		t.Fatalf("P1-6 regression: expired principals permanently locked shard: %v", err)
	}

	// Replaying any pruned expired cert is STILL unconditionally blocked by expiry check.
	if err := v.VerifyCertificate(firstCert, firstCtx); err != ErrCertificateExpired {
		t.Fatalf("expired cert replay must fail with ErrCertificateExpired, got %v", err)
	}
}

func TestP2_3_HeaderAmbiguitySizeCapAndTrailingJSON(t *testing.T) {
	// 1. Oversized raw header (>16 KiB) rejected.
	huge := "{" + strings.Repeat(" ", MaxCertificateHeaderBytes+10) + "}"
	if _, err := DecodeCertificateHeader(huge); err != ErrMalformedField {
		t.Fatalf("expected ErrMalformedField for oversized cert header, got %v", err)
	}

	// 2. Trailing JSON rejected.
	trailing := `{"version":"omega.pcae.v1","certificateId":"c1","tenantId":"t1","toolName":"op","effectClass":"irreversible","actionDigest":"` + sha256Hex("a") + `","stateRootHash":"` + sha256Hex("b") + `","invariantsPassed":[],"nonce":1,"issuedAtMs":1000,"expiresAtMs":2000,"keyId":"k1","algorithm":"hmac-sha256","signature":"00"}{"smuggled":true}`
	if _, err := DecodeCertificateHeader(trailing); err != ErrMalformedField {
		t.Fatalf("expected ErrMalformedField for trailing JSON, got %v", err)
	}

	// 3. Duplicate and conflicting PCAE headers rejected.
	reqDup := httptest.NewRequest(http.MethodPost, "/tool", nil)
	reqDup.Header.Add(HeaderEffectClass, "pure")
	reqDup.Header.Add(HeaderEffectClass, "irreversible")
	if _, err := ExtractEffectClassStrict(reqDup); err != ErrMalformedField {
		t.Fatalf("expected ErrMalformedField for duplicate effect header, got %v", err)
	}

	reqConflict := httptest.NewRequest(http.MethodPost, "/tool", nil)
	reqConflict.Header.Set(HeaderTenantID, "tenant-a")
	reqConflict.Header.Set(HeaderTenantIDAlt, "tenant-b")
	if _, err := ExtractTenantIDStrict(reqConflict); err != ErrMalformedField {
		t.Fatalf("expected ErrMalformedField for conflicting tenant alias headers, got %v", err)
	}
}

// TestCrossLanguageTSGoCanonicalSigningInterop verifies 100% byte-for-byte
// compatibility with packages/core/src/pcae-kernel.ts buildPcaeCanonicalSigningString.
func TestCrossLanguageTSGoCanonicalSigningInterop(t *testing.T) {
	secret := []byte("omega-pcae-cross-lang-shared-key")
	cert := &ProofCertificate{
		Version:          VersionV1,
		CertificateID:    "cert-interop-1",
		TenantID:         "tenant-omega",
		ToolName:         "stripe.transfer",
		EffectClass:      EffectIrreversible,
		ActionDigest:     sha256Hex("action-payload"),
		StateRootHash:    sha256Hex("state-root"),
		InvariantsPassed: []string{"financial_conservation", "pii_non_interference"},
		Nonce:            42,
		IssuedAtMs:       1765000000000,
		ExpiresAtMs:      1765000060000,
		KeyID:            "omega-k1",
		Algorithm:        AlgHMACSHA256,
	}

	gotBytes, err := CanonicalPayload(cert)
	if err != nil {
		t.Fatalf("CanonicalPayload: %v", err)
	}

	// Exact LF-delimited format emitted by buildPcaeCanonicalSigningString in pcae-kernel.ts.
	wantString := strings.Join([]string{
		"omega.pcae.v1",
		"certificateId=cert-interop-1",
		"tenantId=tenant-omega",
		"toolName=stripe.transfer",
		"effectClass=irreversible",
		"actionDigest=" + cert.ActionDigest,
		"stateRootHash=" + cert.StateRootHash,
		"invariantsPassed=financial_conservation,pii_non_interference",
		"nonce=42",
		"issuedAtMs=1765000000000",
		"expiresAtMs=1765000060000",
		"keyId=omega-k1",
	}, "\n")

	if string(gotBytes) != wantString {
		t.Fatalf("TS <-> Go canonical payload mismatch:\ngot:\n%s\nwant:\n%s", string(gotBytes), wantString)
	}

	if err := SignHMAC(cert, secret); err != nil {
		t.Fatalf("SignHMAC: %v", err)
	}
	mac := hmac.New(sha256.New, secret)
	mac.Write([]byte(wantString))
	wantSig := hex.EncodeToString(mac.Sum(nil))
	if cert.Signature != wantSig {
		t.Fatalf("TS <-> Go HMAC signature mismatch: got=%s want=%s", cert.Signature, wantSig)
	}
}

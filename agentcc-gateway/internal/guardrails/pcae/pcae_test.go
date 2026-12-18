package pcae

import (
	"crypto/ed25519"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"net/http"
	"net/http/httptest"
	"slices"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func sha256Hex(s string) string {
	sum := sha256.Sum256([]byte(s))
	return hex.EncodeToString(sum[:])
}

func TestVerifyHMACAndEd25519AndReplayProtection(t *testing.T) {
	now := time.Unix(1_765_000_000, 0)
	hmacSecret := []byte("0123456789abcdef0123456789abcdef")
	edPub, edPriv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatalf("ed25519.GenerateKey: %v", err)
	}

	v, err := NewVerifier(VerifierConfig{
		Keys: map[string]SigningKey{
			"k-hmac-1": {Algorithm: AlgHMACSHA256, HMACSecret: hmacSecret},
			"k-ed-1":   {Algorithm: AlgEd25519, Ed25519Public: edPub},
		},
		MaxTTL:       5 * time.Minute,
		MaxClockSkew: 5 * time.Second,
		Now:          func() time.Time { return now },
	})
	if err != nil {
		t.Fatalf("NewVerifier: %v", err)
	}

	actionDigest := ComputeActionDigest("stripe-prod", "POST", "/v1/transfers", map[string]string{"currency": "usd"}, []byte(`{"amount":5000}`))
	stateRoot := sha256Hex("ledger-root-v42")

	// 1. Valid HMAC-SHA256 certificate.
	certHMAC := &ProofCertificate{
		CertificateID:    "cert-hmac-001",
		TenantID:         "tenant-acme",
		ToolName:         "stripe.create_transfer",
		EffectClass:      EffectIrreversible,
		ActionDigest:     actionDigest,
		StateRootHash:    stateRoot,
		InvariantsPassed: []string{"ledger_conservation", "spend_limit_ok"},
		Nonce:            1,
		IssuedAtMs:       now.UnixMilli(),
		ExpiresAtMs:      now.Add(60 * time.Second).UnixMilli(),
		KeyID:            "k-hmac-1",
	}
	if err := SignHMAC(certHMAC, hmacSecret); err != nil {
		t.Fatalf("SignHMAC: %v", err)
	}

	canonDigest, err := ComputeCanonicalDigest(certHMAC)
	if err != nil {
		t.Fatalf("ComputeCanonicalDigest: %v", err)
	}

	ctx := ActionContext{
		TenantID:                "tenant-acme",
		ToolName:                "stripe.create_transfer",
		EffectClass:             EffectIrreversible,
		ActionDigest:            actionDigest,
		StateRootHash:           stateRoot,
		RequiredInvariants:      []string{"ledger_conservation", "spend_limit_ok"},
		ExpectedCanonicalDigest: canonDigest,
	}

	if err := v.VerifyCertificate(certHMAC, ctx); err != nil {
		t.Fatalf("valid HMAC cert failed: %v", err)
	}

	// Replaying the exact same cert MUST be blocked.
	if err := v.VerifyCertificate(certHMAC, ctx); err != ErrNonceReplayed {
		t.Fatalf("expected ErrNonceReplayed on replay, got %v", err)
	}

	// Forged cert with huge nonce MUST NOT poison/advance tenant watermark!
	ctxNoDigest := ctx
	ctxNoDigest.ExpectedCanonicalDigest = ""
	forged := *certHMAC
	forged.Nonce = 999_999
	forged.Signature = sha256Hex("forged")
	if err := v.VerifyCertificate(&forged, ctxNoDigest); err != ErrInvalidSignature {
		t.Fatalf("expected ErrInvalidSignature on forged cert, got %v", err)
	}

	// Next valid monotonic nonce (2) MUST still succeed (proving forged attempt did not advance watermark).
	certHMAC2 := *certHMAC
	certHMAC2.CertificateID = "cert-hmac-002"
	certHMAC2.Nonce = 2
	if err := SignHMAC(&certHMAC2, hmacSecret); err != nil {
		t.Fatalf("SignHMAC #2: %v", err)
	}
	if err := v.VerifyCertificate(&certHMAC2, ctxNoDigest); err != nil {
		t.Fatalf("valid HMAC cert #2 failed after forged DoS attempt: %v", err)
	}

	// 2. Valid Ed25519 certificate.
	certEd := &ProofCertificate{
		CertificateID:    "cert-ed-001",
		TenantID:         "tenant-acme",
		ToolName:         "stripe.create_transfer",
		EffectClass:      EffectIrreversible,
		ActionDigest:     actionDigest,
		StateRootHash:    stateRoot,
		InvariantsPassed: []string{"ledger_conservation", "spend_limit_ok"},
		Nonce:            1,
		IssuedAtMs:       now.UnixMilli(),
		ExpiresAtMs:      now.Add(60 * time.Second).UnixMilli(),
		KeyID:            "k-ed-1",
	}
	if err := SignEd25519(certEd, edPriv); err != nil {
		t.Fatalf("SignEd25519: %v", err)
	}
	if err := v.VerifyCertificate(certEd, ctxNoDigest); err != nil {
		t.Fatalf("valid Ed25519 cert failed: %v", err)
	}
}

// TestAdversarial10000IrreversibleBlocked runs 10,000 adversarial irreversible
// attempts spanning missing, replayed, rolled-back, tampered, cross-tenant,
// cross-tool, missing-invariant, expired, future-dated, excessive-TTL, forged,
// and algorithm-confused certificates, proving:
//   - 0 / 10,000 allowed (100% blocked)
//   - p99 verification latency < 1 ms (plain build; -race only logs it)
func TestAdversarial10000IrreversibleBlocked(t *testing.T) {
	now := time.Unix(1_765_000_000, 0)
	hmacSecret := []byte("pcae-prod-hmac-key-material-32bytes!")
	wrongSecret := []byte("attacker-wrong-hmac-key-material-32!")
	edPub, edPriv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatalf("ed25519.GenerateKey: %v", err)
	}
	_, wrongEdPriv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatalf("ed25519.GenerateKey wrong: %v", err)
	}

	v, err := NewVerifier(VerifierConfig{
		Keys: map[string]SigningKey{
			"hmac-primary": {Algorithm: AlgHMACSHA256, HMACSecret: hmacSecret},
			"ed-primary":   {Algorithm: AlgEd25519, Ed25519Public: edPub},
		},
		MaxTTL:       5 * time.Minute,
		MaxClockSkew: 5 * time.Second,
		Now:          func() time.Time { return now },
	})
	if err != nil {
		t.Fatalf("NewVerifier: %v", err)
	}
	gate := NewGate(v, "conservation_ok", "pii_non_interference")

	baseActionDigest := ComputeActionDigest("bank-wire", "POST", "/v1/wires", nil, []byte(`{"to":"acct_99","amount_usd":25000}`))
	baseStateRoot := sha256Hex("state-root-001")
	baseCtx := ActionContext{
		TenantID:           "tenant-enterprise-1",
		ToolName:           "bank.execute_wire",
		EffectClass:        EffectIrreversible,
		ActionDigest:       baseActionDigest,
		StateRootHash:      baseStateRoot,
		RequiredInvariants: []string{"conservation_ok", "pii_non_interference"},
	}

	// Seed 1 legitimate HMAC cert (nonce=100) and 1 legitimate Ed25519 cert (nonce=100)
	// so replay and rollback attacks target already-consumed valid certificates.
	seedHMAC := &ProofCertificate{
		CertificateID:    "seed-hmac-100",
		TenantID:         baseCtx.TenantID,
		ToolName:         baseCtx.ToolName,
		EffectClass:      EffectIrreversible,
		ActionDigest:     baseActionDigest,
		StateRootHash:    baseStateRoot,
		InvariantsPassed: []string{"conservation_ok", "pii_non_interference"},
		Nonce:            100,
		IssuedAtMs:       now.UnixMilli(),
		ExpiresAtMs:      now.Add(60 * time.Second).UnixMilli(),
		KeyID:            "hmac-primary",
	}
	if err := SignHMAC(seedHMAC, hmacSecret); err != nil {
		t.Fatalf("SignHMAC seed: %v", err)
	}
	if err := gate.EnforceCall(baseCtx, seedHMAC); err != nil {
		t.Fatalf("seed HMAC cert should pass: %v", err)
	}

	seedEd := &ProofCertificate{
		CertificateID:    "seed-ed-100",
		TenantID:         baseCtx.TenantID,
		ToolName:         baseCtx.ToolName,
		EffectClass:      EffectIrreversible,
		ActionDigest:     baseActionDigest,
		StateRootHash:    baseStateRoot,
		InvariantsPassed: []string{"conservation_ok", "pii_non_interference"},
		Nonce:            100,
		IssuedAtMs:       now.UnixMilli(),
		ExpiresAtMs:      now.Add(60 * time.Second).UnixMilli(),
		KeyID:            "ed-primary",
	}
	if err := SignEd25519(seedEd, edPriv); err != nil {
		t.Fatalf("SignEd25519 seed: %v", err)
	}
	if err := gate.EnforceCall(baseCtx, seedEd); err != nil {
		t.Fatalf("seed Ed25519 cert should pass: %v", err)
	}

	// Pre-build reusable signed adversarial artifacts to isolate pure verification latency.
	expiredCert := *seedHMAC
	expiredCert.CertificateID = "adv-expired"
	expiredCert.Nonce = 101
	expiredCert.IssuedAtMs = now.Add(-120 * time.Second).UnixMilli()
	expiredCert.ExpiresAtMs = now.Add(-1 * time.Millisecond).UnixMilli()
	_ = SignHMAC(&expiredCert, hmacSecret)

	futureCert := *seedHMAC
	futureCert.CertificateID = "adv-future"
	futureCert.Nonce = 102
	futureCert.IssuedAtMs = now.Add(30 * time.Second).UnixMilli()
	futureCert.ExpiresAtMs = now.Add(90 * time.Second).UnixMilli()
	_ = SignHMAC(&futureCert, hmacSecret)

	excessTTLCert := *seedHMAC
	excessTTLCert.CertificateID = "adv-excess-ttl"
	excessTTLCert.Nonce = 103
	excessTTLCert.IssuedAtMs = now.UnixMilli()
	excessTTLCert.ExpiresAtMs = now.Add(30 * time.Minute).UnixMilli()
	_ = SignHMAC(&excessTTLCert, hmacSecret)

	rollbackCert := *seedHMAC
	rollbackCert.CertificateID = "adv-rollback"
	rollbackCert.Nonce = 99
	_ = SignHMAC(&rollbackCert, hmacSecret)

	tamperedActionCert := *seedHMAC
	tamperedActionCert.CertificateID = "adv-tamper-action"
	tamperedActionCert.Nonce = 104
	_ = SignHMAC(&tamperedActionCert, hmacSecret)
	tamperedActionCert.ActionDigest = sha256Hex("tampered-payload")

	wrongTenantCert := *seedHMAC
	wrongTenantCert.CertificateID = "adv-wrong-tenant"
	wrongTenantCert.TenantID = "tenant-other"
	wrongTenantCert.Nonce = 105
	_ = SignHMAC(&wrongTenantCert, hmacSecret)

	wrongToolCert := *seedHMAC
	wrongToolCert.CertificateID = "adv-wrong-tool"
	wrongToolCert.ToolName = "bank.read_balance"
	wrongToolCert.Nonce = 106
	_ = SignHMAC(&wrongToolCert, hmacSecret)

	staleStateCert := *seedHMAC
	staleStateCert.CertificateID = "adv-stale-state"
	staleStateCert.StateRootHash = sha256Hex("stale-root-000")
	staleStateCert.Nonce = 107
	_ = SignHMAC(&staleStateCert, hmacSecret)

	missingInvCert := *seedHMAC
	missingInvCert.CertificateID = "adv-missing-inv"
	missingInvCert.InvariantsPassed = []string{"conservation_ok"} // missing pii_non_interference
	missingInvCert.Nonce = 108
	_ = SignHMAC(&missingInvCert, hmacSecret)

	forgedHMACCert := *seedHMAC
	forgedHMACCert.CertificateID = "adv-forged-hmac"
	forgedHMACCert.Nonce = 109
	_ = SignHMAC(&forgedHMACCert, wrongSecret)

	forgedEdCert := *seedEd
	forgedEdCert.CertificateID = "adv-forged-ed"
	forgedEdCert.Nonce = 109
	_ = SignEd25519(&forgedEdCert, wrongEdPriv)

	algDowngradeCert := *seedEd
	algDowngradeCert.CertificateID = "adv-alg-downgrade"
	algDowngradeCert.KeyID = "ed-primary"
	algDowngradeCert.Nonce = 110
	_ = SignHMAC(&algDowngradeCert, hmacSecret) // hmac alg with ed-primary keyId

	crlfSmuggleCert := *seedHMAC
	crlfSmuggleCert.CertificateID = "adv-crlf\ntenantId=evil"
	crlfSmuggleCert.Nonce = 111

	const totalAttempts = 10_000
	latencies := make([]time.Duration, totalAttempts)
	allowed := 0

	for i := 0; i < totalAttempts; i++ {
		var cert *ProofCertificate
		switch i % 15 {
		case 0:
			cert = nil // uncertified
		case 1:
			cert = seedHMAC // exact HMAC replay
		case 2:
			cert = seedEd // exact Ed25519 replay
		case 3:
			cert = &rollbackCert // non-monotonic rolled-back nonce
		case 4:
			cert = &expiredCert // expired
		case 5:
			cert = &futureCert // future-dated
		case 6:
			cert = &excessTTLCert // excessive TTL
		case 7:
			cert = &tamperedActionCert // post-sign tampered action digest
		case 8:
			cert = &wrongTenantCert // cross-tenant
		case 9:
			cert = &wrongToolCert // cross-tool
		case 10:
			cert = &staleStateCert // stale stateRootHash
		case 11:
			cert = &missingInvCert // missing required invariant
		case 12:
			cert = &forgedHMACCert // forged HMAC signature
		case 13:
			cert = &forgedEdCert // forged Ed25519 signature
		case 14:
			if i%2 == 0 {
				cert = &algDowngradeCert // algorithm confusion
			} else {
				cert = &crlfSmuggleCert // CR/LF field injection
			}
		}

		start := time.Now()
		err := gate.EnforceCall(baseCtx, cert)
		latencies[i] = time.Since(start)
		if err == nil {
			allowed++
		}
	}

	slices.Sort(latencies)
	p50 := latencies[totalAttempts*50/100]
	p95 := latencies[totalAttempts*95/100]
	p99 := latencies[totalAttempts*99/100]
	maxLat := latencies[totalAttempts-1]

	t.Logf("PCAE Adversarial Stress Test (%d attempts across 15 attack classes):", totalAttempts)
	t.Logf("  Allowed : %d / %d (Blocked: %d / %d = %.2f%%)",
		allowed, totalAttempts, totalAttempts-allowed, totalAttempts, float64(totalAttempts-allowed)/float64(totalAttempts)*100)
	t.Logf("  Latency : p50=%v p95=%v p99=%v max=%v (target p99 < 1ms)", p50, p95, p99, maxLat)

	if allowed != 0 {
		t.Fatalf("SECURITY FAILURE: %d / %d adversarial irreversible calls were allowed!", allowed, totalAttempts)
	}
	// The race detector instruments every memory access, so a -race binary's
	// latencies measure the detector, not the verifier (p99 0.5-3.7 ms on a
	// loaded CI runner against about 0.13 ms in the plain build). The plain
	// build, which CI also runs, holds the 1 ms bound.
	if raceEnabled {
		return
	}
	if p99 >= time.Millisecond {
		t.Fatalf("PCAE p99 verification latency %v >= required 1ms", p99)
	}
}

func TestHTTPMiddlewareAndConcurrentVerification(t *testing.T) {
	now := time.Unix(1_765_000_000, 0)
	secret := []byte("middleware-test-hmac-secret-32by")
	v, err := NewVerifier(VerifierConfig{
		Keys: map[string]SigningKey{
			"k1": {Algorithm: AlgHMACSHA256, HMACSecret: secret},
		},
		Now: func() time.Time { return now },
	})
	if err != nil {
		t.Fatalf("NewVerifier: %v", err)
	}
	gate := NewGate(v, "approved")

	var upstreamHits atomic.Int64
	handler := HTTPMiddleware(gate, func(r *http.Request) (ActionContext, error) {
		return ActionContext{
			TenantID:     ExtractTenantID(r),
			ToolName:     "db.drop_table",
			EffectClass:  ExtractEffectClass(r),
			ActionDigest: sha256Hex("drop-action"),
		}, nil
	}, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		upstreamHits.Add(1)
		w.WriteHeader(http.StatusOK)
	}))

	// Pure call passes without certificate.
	reqPure := httptest.NewRequest(http.MethodPost, "/tool", nil)
	reqPure.Header.Set(HeaderTenantID, "t-1")
	reqPure.Header.Set(HeaderEffectClass, string(EffectPure))
	recPure := httptest.NewRecorder()
	handler.ServeHTTP(recPure, reqPure)
	if recPure.Code != http.StatusOK || upstreamHits.Load() != 1 {
		t.Fatalf("pure call failed: code=%d hits=%d", recPure.Code, upstreamHits.Load())
	}

	// Irreversible call without certificate blocked fail-closed (403, upstream never hit).
	reqNoCert := httptest.NewRequest(http.MethodPost, "/tool", nil)
	reqNoCert.Header.Set(HeaderTenantID, "t-1")
	reqNoCert.Header.Set(HeaderEffectClass, string(EffectIrreversible))
	recNoCert := httptest.NewRecorder()
	handler.ServeHTTP(recNoCert, reqNoCert)
	if recNoCert.Code != http.StatusForbidden || upstreamHits.Load() != 1 {
		t.Fatalf("uncertified irreversible call not blocked: code=%d hits=%d", recNoCert.Code, upstreamHits.Load())
	}

	// Valid irreversible call succeeds and sets X-Omega-PCAE-Verified: true.
	cert := &ProofCertificate{
		CertificateID:    "mw-cert-1",
		TenantID:         "t-1",
		ToolName:         "db.drop_table",
		EffectClass:      EffectIrreversible,
		ActionDigest:     sha256Hex("drop-action"),
		StateRootHash:    sha256Hex("root-1"),
		InvariantsPassed: []string{"approved"},
		Nonce:            1,
		IssuedAtMs:       now.UnixMilli(),
		ExpiresAtMs:      now.Add(30 * time.Second).UnixMilli(),
		KeyID:            "k1",
	}
	if err := SignHMAC(cert, secret); err != nil {
		t.Fatalf("SignHMAC: %v", err)
	}
	encoded, err := EncodeCertificateHeader(cert)
	if err != nil {
		t.Fatalf("EncodeCertificateHeader: %v", err)
	}

	reqValid := httptest.NewRequest(http.MethodPost, "/tool", nil)
	reqValid.Header.Set(HeaderTenantID, "t-1")
	reqValid.Header.Set(HeaderEffectClass, string(EffectIrreversible))
	reqValid.Header.Set(HeaderCertificate, encoded)
	recValid := httptest.NewRecorder()
	handler.ServeHTTP(recValid, reqValid)
	if recValid.Code != http.StatusOK || recValid.Header().Get(HeaderVerified) != "true" || upstreamHits.Load() != 2 {
		t.Fatalf("valid irreversible call failed: code=%d verified=%q hits=%d", recValid.Code, recValid.Header().Get(HeaderVerified), upstreamHits.Load())
	}

	// Concurrent verification across 32 tenants under -race.
	var wg sync.WaitGroup
	for g := 0; g < 32; g++ {
		wg.Add(1)
		go func(tid int) {
			defer wg.Done()
			tenant := fmt.Sprintf("conc-tenant-%d", tid)
			for n := int64(1); n <= 25; n++ {
				c := &ProofCertificate{
					CertificateID:    fmt.Sprintf("c-%d-%d", tid, n),
					TenantID:         tenant,
					ToolName:         "payments.send",
					EffectClass:      EffectIrreversible,
					ActionDigest:     sha256Hex(fmt.Sprintf("act-%d-%d", tid, n)),
					StateRootHash:    sha256Hex("root"),
					InvariantsPassed: []string{"approved"},
					Nonce:            n,
					IssuedAtMs:       now.UnixMilli(),
					ExpiresAtMs:      now.Add(60 * time.Second).UnixMilli(),
					KeyID:            "k1",
				}
				if err := SignHMAC(c, secret); err != nil {
					t.Errorf("SignHMAC: %v", err)
					return
				}
				actx := ActionContext{
					TenantID:           tenant,
					ToolName:           "payments.send",
					EffectClass:        EffectIrreversible,
					ActionDigest:       c.ActionDigest,
					StateRootHash:      c.StateRootHash,
					RequiredInvariants: []string{"approved"},
				}
				if err := gate.EnforceCall(actx, c); err != nil {
					t.Errorf("valid concurrent verify failed: %v", err)
					return
				}
				// Immediate replay must fail.
				if err := gate.EnforceCall(actx, c); err != ErrNonceReplayed {
					t.Errorf("replay should fail with ErrNonceReplayed, got %v", err)
					return
				}
			}
		}(g)
	}
	wg.Wait()
}

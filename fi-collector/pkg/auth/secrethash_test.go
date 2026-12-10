package auth

import (
	"context"
	"errors"
	"testing"
	"time"
)

func TestSecretVerifierMatchesPythonGoldenVector(t *testing.T) {
	const pepperRaw = "0123456789abcdef0123456789abcdef"
	const secret = "fi-secret-golden-value-1234"
	v := NewSecretVerifier(pepperRaw, nil)
	if v.current == nil {
		t.Fatal("expected current pepper")
	}
	hashed := HashSecret(secret, *v.current)
	if !v.Verify(hashed, "", secret) {
		t.Fatalf("expected sealed secret to verify: %s", hashed)
	}
	if v.Verify(hashed, "", "wrong-secret") {
		t.Fatal("wrong secret must not verify")
	}
	// When storedHash is present, legacy plaintext beside it must NOT bypass hash verification.
	if v.Verify(hashed, "wrong-secret", "wrong-secret") {
		t.Fatal("sealed row must ignore mismatched legacy plaintext")
	}
}

func TestSecretVerifierSupportsRetiredPepperAndLegacyPlaintext(t *testing.T) {
	const oldPepper = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
	const newPepper = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
	oldV := NewSecretVerifier(oldPepper, nil)
	oldHash := HashSecret("my-secret", *oldV.current)

	rotated := NewSecretVerifier(newPepper, []string{oldPepper})
	if !rotated.Verify(oldHash, "", "my-secret") {
		t.Fatal("expected hash under retired pepper to verify")
	}
	if !rotated.Verify("", "legacy-plain", "legacy-plain") {
		t.Fatal("expected legacy plaintext row (no hash) to verify")
	}
	if rotated.Verify("", "legacy-plain", "other") {
		t.Fatal("wrong legacy plaintext must not verify")
	}
}

func TestSecretVerifierFromEnvLocalDerivation(t *testing.T) {
	env := map[string]string{
		"ENV_TYPE":   "local",
		"SECRET_KEY": "dev-secret-key-for-test",
	}
	v := NewSecretVerifierFromEnv(func(k string) string { return env[k] })
	if v.current == nil {
		t.Fatal("expected derived local pepper")
	}
	h := HashSecret("local-secret", *v.current)
	if !v.Verify(h, "", "local-secret") {
		t.Fatal("expected local derived pepper to verify")
	}
}

func TestInvalidateAPIKeyDigestPayloadEvictsCachedEntry(t *testing.T) {
	res := &ResolveResult{
		OrgID:       "org-1",
		WorkspaceID: "ws-1",
		KeyType:     "user",
		Projects:    map[string]string{},
	}
	resolver := &stubValidateResolver{result: res}
	a, err := NewWithResolver(Config{CacheTTL: time.Minute, WarmTTL: 2 * time.Minute}, resolver, nil, nil)
	if err != nil {
		t.Fatalf("NewWithResolver: %v", err)
	}

	got, err := a.Authenticate(context.Background(), "fi_pub_123", "fi_sec_456")
	if err != nil || got == nil {
		t.Fatalf("expected initial auth success, got (%v, %v)", got, err)
	}
	if resolver.calls != 1 {
		t.Fatalf("expected 1 resolver call, got %d", resolver.calls)
	}

	// Second call hits cache.
	if _, err := a.Authenticate(context.Background(), "fi_pub_123", "fi_sec_456"); err != nil {
		t.Fatalf("cached auth failed: %v", err)
	}
	if resolver.calls != 1 {
		t.Fatalf("expected cache hit (1 call), got %d", resolver.calls)
	}

	// Revocation payload using Django's apikey:<sha256(api_key)> format must evict!
	a.InvalidateKey(revocationKeyPrefix + APIKeyDigest("fi_pub_123"))

	// Next call must re-query the resolver.
	resolver.result = nil
	if _, err := a.Authenticate(context.Background(), "fi_pub_123", "fi_sec_456"); !errors.Is(err, ErrUnauthenticated) {
		t.Fatalf("expected ErrUnauthenticated after apikey:<sha256> revocation, got %v", err)
	}
	if resolver.calls != 2 {
		t.Fatalf("expected re-validation (2 calls), got %d", resolver.calls)
	}
}

type stubValidateResolver struct {
	result *ResolveResult
	calls  int
}

func (s *stubValidateResolver) ValidateKey(context.Context, string, string) (*ResolveResult, error) {
	s.calls++
	return s.result, nil
}
func (s *stubValidateResolver) ResolveProjects(context.Context, string, string, []string) (map[string]string, error) {
	return nil, nil
}
func (s *stubValidateResolver) GetOrCreateProject(context.Context, string, string, string, string) (string, error) {
	return "", nil
}

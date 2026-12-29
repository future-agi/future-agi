// Package pcae implements the Proof-Carrying Agent Execution (PCAE) pre-commit
// cryptographic certificate verifier and fail-closed enforcement gate.
//
// Wire format (`omega.pcae.v1`) is bit-for-bit compatible with @omega/core's
// PCAE kernel, supporting both HMAC-SHA256 and Ed25519 signatures, strict
// canonical payload binding against (tenantId, toolName, effectClass,
// actionDigest, stateRootHash, invariantsPassed), monotonic nonce anti-replay
// protection, and strict issuance/expiry windows.
package pcae

import (
	"crypto/ed25519"
	"crypto/hmac"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"hash/fnv"
	"io"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"
)

const (
	// VersionV1 is the wire protocol version shared with @omega/core/pcae-kernel.
	VersionV1 = "omega.pcae.v1"

	// DefaultMaxTTL caps certificate validity so immortal certificates are rejected.
	DefaultMaxTTL = 5 * time.Minute
	// DefaultMaxClockSkew allows small clock drift on IssuedAtMs.
	DefaultMaxClockSkew = 5 * time.Second
	// DefaultReplayShards partitions the monotonic anti-replay cache across locks.
	DefaultReplayShards = 64
	// DefaultMaxReplayPrincipals bounds memory for (tenantId, keyId) watermarks.
	DefaultMaxReplayPrincipals = 100_000
	// MaxCertificateHeaderBytes caps raw encoded/JSON certificate header size (16 KiB).
	MaxCertificateHeaderBytes = 16 << 10
	// MaxSafeNonce matches JS Number.MAX_SAFE_INTEGER (2^53 - 1) for TS <-> Go
	// parity and prevents math.MaxInt64 principal lockout.
	MaxSafeNonce int64 = (1 << 53) - 1
)

// EffectClass classifies the algebraic effect of a tool or connector call.
type EffectClass string

const (
	EffectPure         EffectClass = "pure"
	EffectIdempotent   EffectClass = "idempotent"
	EffectReversible   EffectClass = "reversible"
	EffectIrreversible EffectClass = "irreversible"
)

// Valid reports whether e is a known algebraic effect class.
func (e EffectClass) Valid() bool {
	switch e {
	case EffectPure, EffectIdempotent, EffectReversible, EffectIrreversible:
		return true
	default:
		return false
	}
}

// Algorithm identifies the cryptographic signature algorithm.
type Algorithm string

const (
	AlgHMACSHA256 Algorithm = "hmac-sha256"
	AlgEd25519    Algorithm = "ed25519"
)

var (
	ErrVerifierNil         = errors.New("pcae: verifier is nil")
	ErrCertificateNil      = errors.New("pcae: certificate is missing")
	ErrUnsupportedVersion  = errors.New("pcae: unsupported certificate version")
	ErrMalformedField      = errors.New("pcae: malformed or unsafe certificate field")
	ErrUnsupportedAlg      = errors.New("pcae: unsupported signature algorithm")
	ErrUnknownKey          = errors.New("pcae: unknown or mismatched signing key")
	ErrInvalidSignature    = errors.New("pcae: invalid cryptographic signature")
	ErrContextMismatch     = errors.New("pcae: certificate does not match action context")
	ErrMissingInvariant    = errors.New("pcae: required invariant not satisfied")
	ErrCertificateExpired  = errors.New("pcae: certificate expired")
	ErrCertificateNotYet   = errors.New("pcae: certificate issued in the future")
	ErrCertificateTTL      = errors.New("pcae: certificate validity window invalid or exceeds max TTL")
	ErrNonceInvalid        = errors.New("pcae: nonce must be >= 1")
	ErrNonceReplayed       = errors.New("pcae: monotonic nonce replayed or out of order")
	ErrReplayCapacity      = errors.New("pcae: anti-replay table capacity exceeded")
	ErrIrreversibleBlocked = errors.New("pcae: irreversible action blocked without valid proof certificate")
)

// ProofCertificate is the `omega.pcae.v1` cryptographic proof envelope.
type ProofCertificate struct {
	Version          string      `json:"version"`
	CertificateID    string      `json:"certificateId"`
	TenantID         string      `json:"tenantId"`
	ToolName         string      `json:"toolName"`
	EffectClass      EffectClass `json:"effectClass"`
	ActionDigest     string      `json:"actionDigest"`
	StateRootHash    string      `json:"stateRootHash"`
	InvariantsPassed []string    `json:"invariantsPassed"`
	Nonce            int64       `json:"nonce"`
	IssuedAtMs       int64       `json:"issuedAtMs"`
	ExpiresAtMs      int64       `json:"expiresAtMs"`
	KeyID            string      `json:"keyId"`
	Algorithm        Algorithm   `json:"algorithm"`
	Signature        string      `json:"signature"`
}

// ActionContext describes the concrete tool/connector action being authorized.
type ActionContext struct {
	TenantID                string
	ToolName                string
	EffectClass             EffectClass
	ActionDigest            string
	StateRootHash           string
	RequiredInvariants      []string
	ExpectedCanonicalDigest string
}

// SigningKey holds a verification key pinned to a single Algorithm to prevent
// cross-algorithm confusion attacks.
type SigningKey struct {
	Algorithm     Algorithm
	HMACSecret    []byte
	Ed25519Public ed25519.PublicKey
}

// ReplayStore is an optional external (e.g. Redis-backed) monotonic anti-replay
// store for multi-replica deployments. AdvanceNonce must atomically verify that
// nonce > currentHighWater for (tenantID, keyID) and update it with TTL >= cert expiry.
type ReplayStore interface {
	AdvanceNonce(tenantID, keyID string, nonce, expiresAtMs, nowMs int64) error
}

// VerifierConfig configures a PCAE Verifier.
type VerifierConfig struct {
	Keys                map[string]SigningKey
	MaxTTL              time.Duration
	MaxClockSkew        time.Duration
	ReplayShards        int
	MaxReplayPrincipals int
	ReplayStore         ReplayStore
	Now                 func() time.Time
}

// Verifier validates `omega.pcae.v1` proof certificates fail-closed with
// sharded monotonic nonce anti-replay enforcement.
type Verifier struct {
	keys         map[string]SigningKey
	maxTTLMs     int64
	maxSkewMs    int64
	now          func() time.Time
	replayStore  ReplayStore
	replayShards []*replayShard
	shardMask    uint32
}

type replayEntry struct {
	highWater      int64
	maxExpiresAtMs int64
}

type replayShard struct {
	mu      sync.Mutex
	maxKeys int
	entries map[string]replayEntry
}

// NewVerifier constructs a fail-closed PCAE Verifier.
func NewVerifier(cfg VerifierConfig) (*Verifier, error) {
	keys := make(map[string]SigningKey, len(cfg.Keys))
	for id, k := range cfg.Keys {
		if id == "" || hasForbiddenChars(id) {
			return nil, ErrMalformedField
		}
		switch k.Algorithm {
		case AlgHMACSHA256:
			if len(k.HMACSecret) < 16 {
				return nil, ErrMalformedField
			}
			cp := make([]byte, len(k.HMACSecret))
			copy(cp, k.HMACSecret)
			keys[id] = SigningKey{Algorithm: AlgHMACSHA256, HMACSecret: cp}
		case AlgEd25519:
			if len(k.Ed25519Public) != ed25519.PublicKeySize {
				return nil, ErrMalformedField
			}
			cp := make(ed25519.PublicKey, len(k.Ed25519Public))
			copy(cp, k.Ed25519Public)
			keys[id] = SigningKey{Algorithm: AlgEd25519, Ed25519Public: cp}
		default:
			return nil, ErrUnsupportedAlg
		}
	}

	maxTTL := cfg.MaxTTL
	if maxTTL <= 0 {
		maxTTL = DefaultMaxTTL
	}
	maxSkew := cfg.MaxClockSkew
	if maxSkew < 0 {
		maxSkew = 0
	}
	if cfg.MaxClockSkew == 0 {
		maxSkew = DefaultMaxClockSkew
	}
	shardCount := pow2(cfg.ReplayShards)
	if cfg.ReplayShards <= 0 {
		shardCount = DefaultReplayShards
	}
	maxPrincipals := cfg.MaxReplayPrincipals
	if maxPrincipals <= 0 {
		maxPrincipals = DefaultMaxReplayPrincipals
	}
	nowFn := cfg.Now
	if nowFn == nil {
		nowFn = time.Now
	}

	perShard := maxPrincipals / shardCount
	if perShard < 16 {
		perShard = 16
	}
	shards := make([]*replayShard, shardCount)
	for i := range shards {
		shards[i] = &replayShard{
			maxKeys: perShard,
			entries: make(map[string]replayEntry),
		}
	}

	return &Verifier{
		keys:         keys,
		maxTTLMs:     maxTTL.Milliseconds(),
		maxSkewMs:    maxSkew.Milliseconds(),
		now:          nowFn,
		replayStore:  cfg.ReplayStore,
		replayShards: shards,
		shardMask:    uint32(shardCount - 1),
	}, nil
}

func pow2(v int) int {
	if v <= 1 {
		return 1
	}
	p := 1
	for p < v && p < 1024 {
		p <<= 1
	}
	return p
}

func hasForbiddenChars(s string) bool {
	return strings.ContainsAny(s, "\r\n\x00")
}

// CanonicalPayload returns the exact LF-joined `omega.pcae.v1` signing string.
// It rejects any CR/LF/NUL characters in fields and commas/unsorted/duplicate
// entries in InvariantsPassed to prevent field-smuggling attacks.
func CanonicalPayload(cert *ProofCertificate) ([]byte, error) {
	if cert == nil {
		return nil, ErrCertificateNil
	}
	if cert.Version != VersionV1 {
		return nil, ErrUnsupportedVersion
	}
	if cert.CertificateID == "" || cert.TenantID == "" || cert.ToolName == "" ||
		cert.ActionDigest == "" || cert.StateRootHash == "" || cert.KeyID == "" {
		return nil, ErrMalformedField
	}
	if !cert.EffectClass.Valid() {
		return nil, ErrMalformedField
	}
	if cert.Nonce < 1 || cert.Nonce > MaxSafeNonce {
		return nil, ErrNonceInvalid
	}
	for _, s := range []string{
		cert.CertificateID,
		cert.TenantID,
		cert.ToolName,
		string(cert.EffectClass),
		cert.ActionDigest,
		cert.StateRootHash,
		cert.KeyID,
	} {
		if hasForbiddenChars(s) {
			return nil, ErrMalformedField
		}
	}

	for i, inv := range cert.InvariantsPassed {
		if inv == "" || hasForbiddenChars(inv) || strings.ContainsRune(inv, ',') {
			return nil, ErrMalformedField
		}
		if i > 0 && cert.InvariantsPassed[i-1] >= inv {
			// Must be strictly sorted with no duplicates.
			return nil, ErrMalformedField
		}
	}

	var b strings.Builder
	b.Grow(320)
	b.WriteString(VersionV1)
	b.WriteString("\ncertificateId=")
	b.WriteString(cert.CertificateID)
	b.WriteString("\ntenantId=")
	b.WriteString(cert.TenantID)
	b.WriteString("\ntoolName=")
	b.WriteString(cert.ToolName)
	b.WriteString("\neffectClass=")
	b.WriteString(string(cert.EffectClass))
	b.WriteString("\nactionDigest=")
	b.WriteString(cert.ActionDigest)
	b.WriteString("\nstateRootHash=")
	b.WriteString(cert.StateRootHash)
	b.WriteString("\ninvariantsPassed=")
	b.WriteString(strings.Join(cert.InvariantsPassed, ","))
	b.WriteString("\nnonce=")
	b.WriteString(strconv.FormatInt(cert.Nonce, 10))
	b.WriteString("\nissuedAtMs=")
	b.WriteString(strconv.FormatInt(cert.IssuedAtMs, 10))
	b.WriteString("\nexpiresAtMs=")
	b.WriteString(strconv.FormatInt(cert.ExpiresAtMs, 10))
	b.WriteString("\nkeyId=")
	b.WriteString(cert.KeyID)
	return []byte(b.String()), nil
}

// ComputeCanonicalDigest returns the lowercase hex SHA-256 digest of the
// certificate's canonical signing payload.
func ComputeCanonicalDigest(cert *ProofCertificate) (string, error) {
	payload, err := CanonicalPayload(cert)
	if err != nil {
		return "", err
	}
	sum := sha256.Sum256(payload)
	return hex.EncodeToString(sum[:]), nil
}

// ComputeActionDigest computes a deterministic SHA-256 hex digest binding a
// tool/connector invocation's method, path, sorted query parameters, and raw body.
func ComputeActionDigest(serverID, method, path string, query map[string]string, body []byte) string {
	return ComputeActionDigestWithHeaders(serverID, method, path, query, nil, body)
}

// ComputeActionDigestWithHeaders computes a deterministic SHA-256 hex digest
// binding a tool/connector invocation's serverID, method, path, sorted query
// parameters, raw body, and (when non-empty) canonicalized forwarded headers.
// When headers is nil or empty, the digest is identical to ComputeActionDigest.
func ComputeActionDigestWithHeaders(serverID, method, path string, query map[string]string, headers http.Header, body []byte) string {
	h := sha256.New()
	writeLP := func(s string) {
		_, _ = h.Write([]byte(strconv.Itoa(len(s))))
		_, _ = h.Write([]byte{':'})
		_, _ = h.Write([]byte(s))
		_, _ = h.Write([]byte{'\n'})
	}
	writeLP(serverID)
	writeLP(method)
	writeLP(path)
	if len(query) > 0 {
		keys := make([]string, 0, len(query))
		for k := range query {
			keys = append(keys, k)
		}
		slices.Sort(keys)
		for _, k := range keys {
			writeLP(k)
			writeLP(query[k])
		}
	}
	_, _ = h.Write([]byte(strconv.Itoa(len(body))))
	_, _ = h.Write([]byte{':'})
	_, _ = h.Write(body)
	if len(headers) > 0 {
		// Unambiguous length-prefixed suffix binding all forwarded headers.
		// Lowercased canonical keys ensure case-insensitive header equivalence.
		norm := make(map[string][]string, len(headers))
		for k, vals := range headers {
			lk := strings.ToLower(strings.TrimSpace(k))
			if lk == "" {
				continue
			}
			norm[lk] = append(norm[lk], vals...)
		}
		if len(norm) > 0 {
			hkeys := make([]string, 0, len(norm))
			for k := range norm {
				hkeys = append(hkeys, k)
			}
			slices.Sort(hkeys)
			_, _ = h.Write([]byte("\nheaders:"))
			_, _ = h.Write([]byte(strconv.Itoa(len(hkeys))))
			_, _ = h.Write([]byte{'\n'})
			for _, k := range hkeys {
				vals := norm[k]
				slices.Sort(vals)
				writeLP(k)
				_, _ = h.Write([]byte(strconv.Itoa(len(vals))))
				_, _ = h.Write([]byte{'\n'})
				for _, v := range vals {
					writeLP(v)
				}
			}
		}
	}
	return hex.EncodeToString(h.Sum(nil))
}

// SignHMAC signs cert in-place using HMAC-SHA256 over its canonical payload.
func SignHMAC(cert *ProofCertificate, secret []byte) error {
	if cert == nil {
		return ErrCertificateNil
	}
	if len(secret) < 16 {
		return ErrMalformedField
	}
	cert.Version = VersionV1
	cert.Algorithm = AlgHMACSHA256
	if len(cert.InvariantsPassed) > 1 {
		slices.Sort(cert.InvariantsPassed)
	}
	payload, err := CanonicalPayload(cert)
	if err != nil {
		return err
	}
	mac := hmac.New(sha256.New, secret)
	_, _ = mac.Write(payload)
	cert.Signature = hex.EncodeToString(mac.Sum(nil))
	return nil
}

// SignEd25519 signs cert in-place using Ed25519 over its canonical payload.
func SignEd25519(cert *ProofCertificate, priv ed25519.PrivateKey) error {
	if cert == nil {
		return ErrCertificateNil
	}
	if len(priv) != ed25519.PrivateKeySize {
		return ErrMalformedField
	}
	cert.Version = VersionV1
	cert.Algorithm = AlgEd25519
	if len(cert.InvariantsPassed) > 1 {
		slices.Sort(cert.InvariantsPassed)
	}
	payload, err := CanonicalPayload(cert)
	if err != nil {
		return err
	}
	sig := ed25519.Sign(priv, payload)
	cert.Signature = hex.EncodeToString(sig)
	return nil
}

// DecodeCertificateHeader parses a ProofCertificate from raw JSON, standard
// base64, or URL-safe base64 (with or without padding).
func DecodeCertificateHeader(raw string) (*ProofCertificate, error) {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return nil, ErrCertificateNil
	}
	if len(trimmed) > MaxCertificateHeaderBytes {
		return nil, ErrMalformedField
	}
	var data []byte
	if strings.HasPrefix(trimmed, "{") {
		data = []byte(trimmed)
	} else {
		var err error
		data, err = base64.RawURLEncoding.DecodeString(trimmed)
		if err != nil {
			data, err = base64.URLEncoding.DecodeString(trimmed)
		}
		if err != nil {
			data, err = base64.StdEncoding.DecodeString(trimmed)
		}
		if err != nil {
			return nil, ErrMalformedField
		}
	}
	if len(data) > MaxCertificateHeaderBytes {
		return nil, ErrMalformedField
	}
	var cert ProofCertificate
	dec := json.NewDecoder(strings.NewReader(string(data)))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&cert); err != nil {
		return nil, ErrMalformedField
	}
	if err := dec.Decode(new(any)); err != io.EOF {
		return nil, ErrMalformedField
	}
	return &cert, nil
}

// EncodeCertificateHeader encodes a ProofCertificate as URL-safe base64 JSON.
func EncodeCertificateHeader(cert *ProofCertificate) (string, error) {
	if cert == nil {
		return "", ErrCertificateNil
	}
	b, err := json.Marshal(cert)
	if err != nil {
		return "", err
	}
	return base64.RawURLEncoding.EncodeToString(b), nil
}

// VerifyCertificate verifies a ProofCertificate fail-closed against expected
// ActionContext. It enforces:
//  1. Canonical payload structure & field safety (no CR/LF/NUL, sorted invariants)
//  2. Exact context binding (tenantId, toolName, effectClass, actionDigest,
//     stateRootHash, required invariants, optional expected canonical digest)
//  3. Strict expiry & clock-skew window (issuedAtMs, expiresAtMs, maxTTL)
//  4. Cryptographic signature verification (HMAC-SHA256 or Ed25519, algorithm pinned to KeyID)
//  5. Monotonic anti-replay nonce check & advance (ONLY after steps 1-4 succeed!)
func (v *Verifier) VerifyCertificate(cert *ProofCertificate, expected ActionContext) error {
	if v == nil {
		return ErrVerifierNil
	}
	if cert == nil {
		return ErrCertificateNil
	}

	// 1. Build and validate canonical payload.
	payload, err := CanonicalPayload(cert)
	if err != nil {
		return err
	}

	// 2. Validate strict expiry window before touching replay state.
	// Require positive IssuedAtMs and overflow-safe unsigned TTL/skew comparisons
	// so negative IssuedAtMs + large ExpiresAtMs can never wrap int64 subtraction.
	if cert.IssuedAtMs <= 0 || cert.ExpiresAtMs <= cert.IssuedAtMs {
		return ErrCertificateTTL
	}
	if uint64(cert.ExpiresAtMs-cert.IssuedAtMs) > uint64(v.maxTTLMs) {
		return ErrCertificateTTL
	}
	nowMs := v.now().UnixMilli()
	if cert.IssuedAtMs > nowMs && uint64(cert.IssuedAtMs-nowMs) > uint64(v.maxSkewMs) {
		return ErrCertificateNotYet
	}
	if nowMs >= cert.ExpiresAtMs {
		return ErrCertificateExpired
	}

	// 3. Enforce exact action context binding.
	if expected.TenantID == "" || expected.ToolName == "" || expected.ActionDigest == "" {
		return ErrContextMismatch
	}
	if cert.TenantID != expected.TenantID || cert.ToolName != expected.ToolName {
		return ErrContextMismatch
	}
	if expected.EffectClass != "" && cert.EffectClass != expected.EffectClass {
		return ErrContextMismatch
	}
	if subtle.ConstantTimeCompare([]byte(cert.ActionDigest), []byte(expected.ActionDigest)) != 1 {
		return ErrContextMismatch
	}
	if expected.StateRootHash != "" &&
		subtle.ConstantTimeCompare([]byte(cert.StateRootHash), []byte(expected.StateRootHash)) != 1 {
		return ErrContextMismatch
	}
	if expected.ExpectedCanonicalDigest != "" {
		sum := sha256.Sum256(payload)
		gotDigest := hex.EncodeToString(sum[:])
		if subtle.ConstantTimeCompare([]byte(gotDigest), []byte(expected.ExpectedCanonicalDigest)) != 1 {
			return ErrContextMismatch
		}
	}
	// Verify every required invariant is present in cert.InvariantsPassed (sorted).
	for _, reqInv := range expected.RequiredInvariants {
		if _, found := slices.BinarySearch(cert.InvariantsPassed, reqInv); !found {
			return ErrMissingInvariant
		}
	}

	// 4. Verify cryptographic signature with strict algorithm pinning per KeyID.
	key, ok := v.keys[cert.KeyID]
	if !ok || key.Algorithm != cert.Algorithm {
		return ErrUnknownKey
	}
	sigBytes, err := hex.DecodeString(cert.Signature)
	if err != nil || len(sigBytes) == 0 {
		return ErrInvalidSignature
	}

	switch cert.Algorithm {
	case AlgHMACSHA256:
		if len(sigBytes) != sha256.Size {
			return ErrInvalidSignature
		}
		mac := hmac.New(sha256.New, key.HMACSecret)
		_, _ = mac.Write(payload)
		if !hmac.Equal(sigBytes, mac.Sum(nil)) {
			return ErrInvalidSignature
		}
	case AlgEd25519:
		if len(sigBytes) != ed25519.SignatureSize {
			return ErrInvalidSignature
		}
		if !ed25519.Verify(key.Ed25519Public, payload, sigBytes) {
			return ErrInvalidSignature
		}
	default:
		return ErrUnsupportedAlg
	}

	// 5. Commit monotonic anti-replay nonce ONLY after cryptographic verification succeeded.
	return v.advanceNonce(cert.TenantID, cert.KeyID, cert.Nonce, cert.ExpiresAtMs, nowMs)
}

func (v *Verifier) advanceNonce(tenantID, keyID string, nonce, expiresAtMs, nowMs int64) error {
	if v.replayStore != nil {
		return v.replayStore.AdvanceNonce(tenantID, keyID, nonce, expiresAtMs, nowMs)
	}

	principal := tenantID + "\x00" + keyID
	h := fnv.New32a()
	_, _ = h.Write([]byte(principal))
	shard := v.replayShards[h.Sum32()&v.shardMask]

	shard.mu.Lock()
	defer shard.mu.Unlock()

	if entry, exists := shard.entries[principal]; exists {
		if nonce <= entry.highWater {
			return ErrNonceReplayed
		}
		if expiresAtMs > entry.maxExpiresAtMs {
			entry.maxExpiresAtMs = expiresAtMs
		}
		entry.highWater = nonce
		shard.entries[principal] = entry
		return nil
	}
	if len(shard.entries) >= shard.maxKeys {
		// Reclaim principals whose previously accepted certificates have ALL expired
		// (so step 2 rejects any replay of them unconditionally), preventing permanent
		// shard exhaustion DoS while staying fail-closed when active principals fill the shard.
		for k, e := range shard.entries {
			if nowMs >= e.maxExpiresAtMs {
				delete(shard.entries, k)
			}
		}
		if len(shard.entries) >= shard.maxKeys {
			return ErrReplayCapacity
		}
	}
	shard.entries[principal] = replayEntry{
		highWater:      nonce,
		maxExpiresAtMs: expiresAtMs,
	}
	return nil
}

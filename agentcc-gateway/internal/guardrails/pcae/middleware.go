package pcae

import (
	"encoding/json"
	"net/http"
	"strings"
)

const (
	// HeaderCertificate carries the base64url (or raw JSON) omega.pcae.v1 certificate.
	HeaderCertificate = "X-Omega-PCAE-Certificate"
	// HeaderCertificateAlt is the gateway-namespaced alias for HeaderCertificate.
	HeaderCertificateAlt = "X-AgentCC-PCAE-Certificate"

	// HeaderEffectClass declares the algebraic effect class of the tool/connector call.
	HeaderEffectClass = "X-Omega-Effect-Class"
	// HeaderEffectTypeAlt is an alias accepted for interoperability.
	HeaderEffectTypeAlt = "X-Omega-Effect-Type"
	// HeaderEffectAgentCC is the gateway-namespaced alias.
	HeaderEffectAgentCC = "X-AgentCC-Effect-Type"

	// HeaderStateRoot optionally carries the caller's expected pre-commit state root hash.
	HeaderStateRoot = "X-Omega-State-Root"
	// HeaderTenantID carries the tenant identifier when not injected by upstream auth middleware.
	HeaderTenantID = "X-Omega-Tenant-ID"
	// HeaderTenantIDAlt is the gateway-namespaced tenant header alias.
	HeaderTenantIDAlt = "X-AgentCC-Tenant-ID"

	// HeaderVerified is emitted on responses whose irreversible call passed PCAE verification.
	HeaderVerified = "X-Omega-PCAE-Verified"
)

// Gate wraps a Verifier with fail-closed policy enforcement for irreversible
// tool and connector calls.
type Gate struct {
	Verifier            *Verifier
	RequiredInvariants  []string
	FailClosedOnUnknown bool
	RequireStateRoot    bool
}

// NewGate creates a fail-closed PCAE Gate.
func NewGate(verifier *Verifier, requiredInvariants ...string) *Gate {
	cp := make([]string, len(requiredInvariants))
	copy(cp, requiredInvariants)
	return &Gate{
		Verifier:           verifier,
		RequiredInvariants: cp,
	}
}

// EnforceCall enforces PCAE fail-closed for any irreversible call (and for
// unknown/unclassified/invalid effect classes when FailClosedOnUnknown is true).
func (g *Gate) EnforceCall(ctx ActionContext, cert *ProofCertificate) error {
	needsProof := ctx.EffectClass == EffectIrreversible ||
		(!ctx.EffectClass.Valid() && g != nil && g.FailClosedOnUnknown)
	if !needsProof {
		return nil
	}
	if g == nil || g.Verifier == nil {
		return ErrIrreversibleBlocked
	}
	if cert == nil {
		return ErrCertificateNil
	}
	if !ctx.EffectClass.Valid() {
		// Unknown or malformed effect class fails closed as irreversible so a
		// certificate signed for a lower effect class can never authorize it.
		ctx.EffectClass = EffectIrreversible
	}
	if g.RequireStateRoot && strings.TrimSpace(ctx.StateRootHash) == "" {
		return ErrContextMismatch
	}
	if len(ctx.RequiredInvariants) == 0 && len(g.RequiredInvariants) > 0 {
		ctx.RequiredInvariants = g.RequiredInvariants
	}
	return g.Verifier.VerifyCertificate(cert, ctx)
}

// singleHeaderValue extracts a single unambiguous header across primary/alias
// names. It returns ErrMalformedField if any header appears more than once or
// if two aliases supply differing non-empty values.
func singleHeaderValue(h http.Header, names ...string) (string, error) {
	if h == nil {
		return "", nil
	}
	var chosen string
	for _, name := range names {
		vals := h.Values(name)
		if len(vals) > 1 {
			return "", ErrMalformedField
		}
		if len(vals) == 1 {
			v := strings.TrimSpace(vals[0])
			if v == "" {
				continue
			}
			if chosen != "" && chosen != v {
				return "", ErrMalformedField
			}
			chosen = v
		}
	}
	return chosen, nil
}

// ExtractCertificateFromRequest reads and decodes a PCAE certificate from HTTP headers,
// rejecting duplicate or conflicting primary/alias certificate headers.
func ExtractCertificateFromRequest(r *http.Request) (*ProofCertificate, error) {
	if r == nil {
		return nil, ErrCertificateNil
	}
	raw, err := singleHeaderValue(r.Header, HeaderCertificate, HeaderCertificateAlt)
	if err != nil {
		return nil, err
	}
	if raw == "" {
		return nil, ErrCertificateNil
	}
	return DecodeCertificateHeader(raw)
}

// ExtractEffectClassStrict reads an optional effect class from HTTP headers and
// rejects duplicate or conflicting effect-class headers.
func ExtractEffectClassStrict(r *http.Request) (EffectClass, error) {
	if r == nil {
		return "", nil
	}
	raw, err := singleHeaderValue(r.Header, HeaderEffectClass, HeaderEffectTypeAlt, HeaderEffectAgentCC)
	if err != nil {
		return "", err
	}
	return EffectClass(strings.ToLower(raw)), nil
}

// ExtractEffectClass reads an optional effect class from HTTP headers.
// Duplicate or conflicting headers return "".
func ExtractEffectClass(r *http.Request) EffectClass {
	eff, err := ExtractEffectClassStrict(r)
	if err != nil {
		return ""
	}
	return eff
}

// ExtractTenantIDStrict reads an explicit tenant header if present and rejects
// duplicate or conflicting tenant headers.
func ExtractTenantIDStrict(r *http.Request) (string, error) {
	if r == nil {
		return "", nil
	}
	return singleHeaderValue(r.Header, HeaderTenantID, HeaderTenantIDAlt)
}

// ExtractTenantID reads an explicit tenant header if present.
// Duplicate or conflicting headers return "".
func ExtractTenantID(r *http.Request) string {
	v, err := ExtractTenantIDStrict(r)
	if err != nil {
		return ""
	}
	return v
}

// ExtractStateRootStrict reads an optional state-root header and rejects
// duplicate header values.
func ExtractStateRootStrict(r *http.Request) (string, error) {
	if r == nil {
		return "", nil
	}
	return singleHeaderValue(r.Header, HeaderStateRoot)
}

// ActionExtractor maps an incoming HTTP request to its PCAE ActionContext.
type ActionExtractor func(r *http.Request) (ActionContext, error)

// HTTPMiddleware wraps an http.Handler with fail-closed PCAE verification for
// irreversible calls. Any uncertified, replayed, expired, or tampered
// irreversible call is rejected with HTTP 403 before next is ever invoked.
func HTTPMiddleware(gate *Gate, extract ActionExtractor, next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if extract == nil {
			writePCAEError(w, http.StatusForbidden, "pcae_extractor_unconfigured")
			return
		}
		actx, err := extract(r)
		if err != nil {
			writePCAEError(w, http.StatusForbidden, "pcae_context_invalid")
			return
		}
		headerEffect, headerErr := ExtractEffectClassStrict(r)
		if headerErr != nil {
			writePCAEError(w, http.StatusForbidden, "pcae_header_invalid")
			return
		}
		// Client effect-class headers may only escalate to irreversible, never
		// downgrade a server-extracted effect class or bypass FailClosedOnUnknown.
		if headerEffect == EffectIrreversible {
			actx.EffectClass = EffectIrreversible
		}
		needsProof := actx.EffectClass == EffectIrreversible ||
			(!actx.EffectClass.Valid() && gate != nil && gate.FailClosedOnUnknown)
		if needsProof {
			cert, certErr := ExtractCertificateFromRequest(r)
			if certErr != nil {
				writePCAEError(w, http.StatusForbidden, ErrorCode(certErr))
				return
			}
			if err := gate.EnforceCall(actx, cert); err != nil {
				writePCAEError(w, http.StatusForbidden, ErrorCode(err))
				return
			}
			w.Header().Set(HeaderVerified, "true")
		}
		next.ServeHTTP(w, r)
	})
}

// ErrorCode maps a PCAE verification error to a stable machine-readable code.
func ErrorCode(err error) string {
	switch err {
	case nil:
		return ""
	case ErrCertificateNil:
		return "pcae_certificate_required"
	case ErrCertificateExpired:
		return "pcae_certificate_expired"
	case ErrCertificateNotYet, ErrCertificateTTL:
		return "pcae_certificate_window_invalid"
	case ErrNonceReplayed, ErrNonceInvalid:
		return "pcae_nonce_replayed"
	case ErrInvalidSignature, ErrUnknownKey, ErrUnsupportedAlg:
		return "pcae_signature_invalid"
	case ErrContextMismatch:
		return "pcae_context_mismatch"
	case ErrMissingInvariant:
		return "pcae_invariant_missing"
	default:
		return "pcae_verification_failed"
	}
}

func writePCAEError(w http.ResponseWriter, status int, code string) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(map[string]any{"error": map[string]string{"code": code}})
}

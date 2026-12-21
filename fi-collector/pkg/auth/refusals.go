package auth

import (
	"sync/atomic"
	"time"

	"google.golang.org/grpc/metadata"
)

// refusalTransport is the transport an auth refusal is counted under.
type refusalTransport int

const (
	transportHTTP refusalTransport = iota
	transportGRPC
	numRefusalTransports
)

var refusalTransportNames = [numRefusalTransports]string{"http", "grpc"}

// refusalReason is why the HTTP middleware or the gRPC interceptor refused a
// request. Infrastructure failures (503 / UNAVAILABLE) are not refusals.
type refusalReason int

const (
	refusedInvalidKey refusalReason = iota
	refusedExpiredKey
	refusedMissingCredentials
	numRefusalReasons
)

var refusalReasonNames = [numRefusalReasons]string{"invalid_key", "expired_key", "missing_credentials"}

// authRefusals counts auth refusals by transport and reason, and samples the
// refusal log lines per transport and reason. The zero value is ready to use.
type authRefusals struct {
	n         [numRefusalTransports][numRefusalReasons]atomic.Int64
	logSample [numRefusalTransports][numRefusalReasons]refusalSample
}

// RefusalCounts is the number of refusals of one transport by reason since
// the process started.
type RefusalCounts struct {
	InvalidKey         int64
	ExpiredKey         int64
	MissingCredentials int64
}

// AuthSnapshot is the auth refusal counters since the process started.
// Enabled is false when auth is disabled; the counts are then 0.
type AuthSnapshot struct {
	Enabled bool
	HTTP    RefusalCounts
	GRPC    RefusalCounts
}

// AuthSnapshot returns the auth refusal counters. It is safe on a nil
// Authenticator (auth disabled).
func (a *Authenticator) AuthSnapshot() AuthSnapshot {
	if a == nil {
		return AuthSnapshot{}
	}
	return AuthSnapshot{
		Enabled: true,
		HTTP:    a.refusals.counts(transportHTTP),
		GRPC:    a.refusals.counts(transportGRPC),
	}
}

func (r *authRefusals) counts(t refusalTransport) RefusalCounts {
	n := &r.n[t]
	return RefusalCounts{
		InvalidKey:         n[refusedInvalidKey].Load(),
		ExpiredKey:         n[refusedExpiredKey].Load(),
		MissingCredentials: n[refusedMissingCredentials].Load(),
	}
}

// CountMissingGRPCCredentials counts a gRPC call refused for a missing API key
// or secret before it reached AuthenticateGRPC (the server's tap handle, which
// logs the refusal itself). It is safe on a nil Authenticator.
func (a *Authenticator) CountMissingGRPCCredentials() {
	if a != nil {
		a.refusals.n[transportGRPC][refusedMissingCredentials].Add(1)
	}
}

// MissingGRPCCredentialsHint returns slog fields for a gRPC call refused for a
// missing API key or secret: whether a project header was sent and the API key
// fingerprint if a key was presented.
func MissingGRPCCredentialsHint(md metadata.MD) []any {
	return refusalHint(firstMD(md, "x-api-key"), ProjectNameMetadataValues(md).Present())
}

// refuseKey counts a request refused for a key the lookup did not accept
// (invalid or expired) and logs at most one line per second per transport and
// reason with the key fingerprint and suppressed count. The API key, the
// secret and the project header value are never logged.
func (a *Authenticator) refuseKey(t refusalTransport, reason refusalReason, err error, apiKey string, hasProject bool) {
	a.refusals.n[t][reason].Add(1)
	ok, held := a.refusals.logSample[t][reason].allow(a.now())
	if !ok {
		return
	}
	attrs := append([]any{"err", err, "transport", refusalTransportNames[t], "reason", refusalReasonNames[reason]},
		refusalHint(apiKey, hasProject)...)
	attrs = append(attrs, "suppressed", held)
	a.logger().Warn(refusalTransportNames[t]+" auth failed", attrs...)
}

// refuseMissing counts a request refused for a missing API key or secret. It
// logs at most one line per second and transport, with the number of lines
// held back since the last one: the HTTP middleware wraps every path, so a
// scanner without credentials would otherwise add a line per request.
func (a *Authenticator) refuseMissing(t refusalTransport, apiKey string, hasProject bool) {
	a.refusals.n[t][refusedMissingCredentials].Add(1)
	ok, held := a.refusals.logSample[t][refusedMissingCredentials].allow(a.now())
	if !ok {
		return
	}
	attrs := append([]any{"transport", refusalTransportNames[t], "reason", refusalReasonNames[refusedMissingCredentials]},
		refusalHint(apiKey, hasProject)...)
	attrs = append(attrs, "suppressed", held)
	a.logger().Warn(refusalTransportNames[t]+" auth failed", attrs...)
}

// firstNonEmpty returns the first non-empty value across repeated header or
// metadata slots so an empty leading slot does not hide a presented key.
func firstNonEmpty(vals []string) string {
	for _, v := range vals {
		if v != "" {
			return v
		}
	}
	return ""
}

// refusalHint never logs raw request header values. It omits key_fp when no
// API key was sent.
func refusalHint(apiKey string, hasProject bool) []any {
	var attrs []any
	if fp := KeyFingerprint(apiKey); fp != "" {
		attrs = append(attrs, "key_fp", fp)
	}
	return append(attrs, "has_project_header", hasProject)
}

// refusalSample lets one log line through per second and counts the others,
// as the server samples its refusal lines.
type refusalSample struct {
	next       atomic.Int64 // unix nanoseconds before which lines are held back
	suppressed atomic.Int64
}

// allow reports whether to log now, and how many lines were held back since
// the last one that was logged.
func (l *refusalSample) allow(now time.Time) (bool, int64) {
	t := now.UnixNano()
	next := l.next.Load()
	if t < next || !l.next.CompareAndSwap(next, t+int64(time.Second)) {
		l.suppressed.Add(1)
		return false, 0
	}
	return true, l.suppressed.Swap(0)
}

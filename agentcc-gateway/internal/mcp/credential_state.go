package mcp

import (
	"errors"
	"net/http"
	"slices"

	"github.com/futureagi/agentcc-gateway/internal/mcp/upstream/wire"
)

// Why the credential that an admin stored for a server cannot be used. Nobody
// has an account to connect there, so these say who can put it right.
const (
	storedRemedy    = " An Owner or Admin can replace it in Connectors & MCP > Security & approvals > Credentials."
	storedRefused   = "This server refused its stored credential." + storedRemedy
	storedForbidden = "The gateway could not connect to this server with its stored credential." + storedRemedy
	storedExpired   = "The stored credential of this server has expired." + storedRemedy
	storedChanged   = "The stored credential of this server was changed or removed." + storedRemedy
	storedMissing   = "This server has no stored credential. An Owner or Admin can add one in Connectors & MCP > Security & approvals > Credentials."

	// These two say nothing of the credential, as it may be right.
	storedNotConnected = "The gateway has no connection to this server. The server may be down."
	serverOff          = "This server was switched off or removed."
)

const credentialRequiredMessage = "Connect your account for this server to use its tools."

// CredentialRequired is the existing MC.3 in-band authentication refusal.
// It carries identifiers and lifecycle reasons only, never a credential value.
func CredentialRequired(serverID, reason string) *Denial {
	// MC.3 deliberately has a bounded set of remediation reasons. Revoked,
	// disabled, superseded and unknown states all require reauthentication.
	message := credentialRequiredMessage
	switch reason {
	case "expired", "no_token", "no_user_identity", "account_ambiguous":
	case ServerOff:
		reason, message = "needs_reauth", serverOff
	default:
		reason = "needs_reauth"
	}
	return &Denial{
		Type: "auth_required", Code: "auth_required",
		Message:  message,
		Metadata: map[string]any{"server_id": serverID, "reason": reason},
	}
}

// ServerOff is the reason that no credential can change: the server itself was
// switched off or removed.
const ServerOff = "server_off"

// The reasons of StoredCredentialRequired that CredentialRequired does not have.
const (
	StoredRefused      = "refused"       // the server answered 401
	StoredForbidden    = "forbidden"     // it answered 403
	StoredNotConnected = "not_connected" // no connection to it, for another cause
	StoredMissing      = "missing"       // none is stored
)

// StoredCredentialRequired is CredentialRequired for a server that is reached
// with a credential of the organization, stored for it by an admin.
func StoredCredentialRequired(serverID, reason string) *Denial {
	d := CredentialRequired(serverID, reason)
	switch reason {
	case ServerOff:
	case StoredRefused:
		d.Message = storedRefused
	case StoredForbidden:
		d.Message = storedForbidden
	case StoredMissing:
		d.Message = storedMissing
	case StoredNotConnected:
		d.Message = storedNotConnected
	case "expired":
		d.Message = storedExpired
	default:
		d.Message = storedChanged
	}
	return d
}

// credentialSentence is the message of an auth_required for last_error: the
// words of a stored credential, else the one sentence for all others.
func credentialSentence(d *Denial) string {
	known := []string{storedRefused, storedForbidden, storedExpired, storedChanged, storedMissing, storedNotConnected, serverOff}
	if slices.Contains(known, d.Message) {
		return d.Message
	}
	return credentialRequiredMessage
}

// StoredFailure is the reason of StoredCredentialRequired for a connection that
// failed with err. Only the server's own 401 or 403 points at the credential.
func StoredFailure(err error) string {
	var code int
	var status *HTTPStatusError
	var stream *wire.StatusError
	if errors.As(err, &status) {
		code = status.Status
	} else if errors.As(err, &stream) {
		code = stream.Status
	}
	switch code {
	case http.StatusUnauthorized:
		return StoredRefused
	case http.StatusForbidden:
		return StoredForbidden
	}
	return StoredNotConnected
}

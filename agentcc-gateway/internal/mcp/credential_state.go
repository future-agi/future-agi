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
	storedRemedy       = " An Owner or Admin can replace it in Connectors & MCP > Security & approvals > Credentials."
	storedRefused      = "This server refused its stored credential." + storedRemedy
	storedExpired      = "The stored credential of this server has expired." + storedRemedy
	storedChanged      = "The stored credential of this server was changed or removed." + storedRemedy
	storedNotConnected = "The gateway could not connect to this server with its stored credential." + storedRemedy
)

const credentialRequiredMessage = "Connect your account for this server to use its tools."

// CredentialRequired is the existing MC.3 in-band authentication refusal.
// It carries identifiers and lifecycle reasons only, never a credential value.
func CredentialRequired(serverID, reason string) *Denial {
	// MC.3 deliberately has a bounded set of remediation reasons. Revoked,
	// disabled, superseded and unknown states all require reauthentication.
	switch reason {
	case "expired", "no_token", "no_user_identity", "account_ambiguous":
	default:
		reason = "needs_reauth"
	}
	return &Denial{
		Type: "auth_required", Code: "auth_required",
		Message:  credentialRequiredMessage,
		Metadata: map[string]any{"server_id": serverID, "reason": reason},
	}
}

// The reasons of StoredCredentialRequired that CredentialRequired does not have.
const (
	StoredRefused      = "refused"       // the server answered 401
	StoredNotConnected = "not_connected" // no connection with it, for another cause
)

// StoredCredentialRequired is CredentialRequired for a server that is reached
// with a credential of the organization, stored for it by an admin.
func StoredCredentialRequired(serverID, reason string) *Denial {
	d := CredentialRequired(serverID, reason)
	switch reason {
	case StoredRefused:
		d.Message = storedRefused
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
	if slices.Contains([]string{storedRefused, storedExpired, storedChanged, storedNotConnected}, d.Message) {
		return d.Message
	}
	return credentialRequiredMessage
}

// CredentialRefused reports whether a server answered err's request with 401.
func CredentialRefused(err error) bool {
	var status *HTTPStatusError
	var stream *wire.StatusError
	return errors.As(err, &status) && status.Status == http.StatusUnauthorized ||
		errors.As(err, &stream) && stream.Status == http.StatusUnauthorized
}

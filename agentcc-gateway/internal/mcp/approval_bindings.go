package mcp

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp/vserver"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const approvalMetaKey = "io.futureagi/approval_id"

type approvalRetryKey struct{}
type approvalRetry struct {
	ID      string
	Invalid bool
}

// Capture before stripInbound: the token stays in gateway-only context, never
// in the forwarded message, headers, evidence or the parked-request path.
func captureApprovalRetry(cc *CallContext) {
	if cc.Message() == nil {
		return
	}
	raw, present := paramsMeta(cc.Message().Params)[approvalMetaKey]
	if !present {
		return
	}
	var retry approvalRetry
	retry.Invalid = json.Unmarshal(raw, &retry.ID) != nil || retry.ID == "" || len(retry.ID) > 4096
	cc.ctx = context.WithValue(cc.Context(), approvalRetryKey{}, retry)
}

// CanonicalApprovalArgs sorts nested object keys without ever rounding JSON
// numbers through float64: each number is respelled only to the console's
// spelling of exactly the same value (canonicalNumber), and a number that
// has no such spelling keeps its own (a safe refusal, never an authorization
// of a different value). It is the SHA-256 of CanonicalApprovalBytes.
func CanonicalApprovalArgs(raw json.RawMessage) (string, error) {
	canonical, err := CanonicalApprovalBytes(raw)
	if err != nil {
		return "", err
	}
	return approvalHash(canonical), nil
}

// CanonicalApprovalBytes is the canonical serialization of the arguments
// (Go's json.Marshal of the decoded object: keys sorted, no whitespace, each
// number in canonicalNumber's spelling of its exact value). An approval binds its hash, and an approval-gated call
// is sent with exactly these bytes as its arguments, never the caller's own
// spelling of them. Arguments that name a member twice in any object, at any
// depth, are ErrApprovalDuplicateKey: decoding keeps only one copy, and a
// display or an upstream could read the other.
func CanonicalApprovalBytes(raw json.RawMessage) (json.RawMessage, error) {
	if len(bytes.TrimSpace(raw)) == 0 {
		raw = json.RawMessage(`{}`)
	}
	if namesAMemberTwice(raw) {
		return nil, ErrApprovalDuplicateKey
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	var obj map[string]any
	if err := dec.Decode(&obj); err != nil || obj == nil {
		return nil, errors.New("approval arguments must be an object")
	}
	var extra any
	if err := dec.Decode(&extra); err != io.EOF {
		return nil, errors.New("trailing approval arguments")
	}
	canonical, err := json.Marshal(canonicalNumbers(obj))
	if err != nil {
		return nil, err
	}
	return canonical, nil
}

// canonicalNumbers respells, in place, every number in v with
// canonicalNumber.
func canonicalNumbers(v any) any {
	switch t := v.(type) {
	case json.Number:
		return json.Number(canonicalNumber(string(t)))
	case []any:
		for i := range t {
			t[i] = canonicalNumbers(t[i])
		}
	case map[string]any:
		for k, e := range t {
			t[k] = canonicalNumbers(e)
		}
	}
	return v
}

// canonicalNumber is the JSON number tok spelled as the console reads it
// back, when that spelling has exactly tok's value; otherwise tok as
// written, which the console then reads as another value, so its approval
// never matches the stored call and can only be denied.
//
// The console (futureagi agentcc/services/mcp_approval_summary.py) reads a
// call's arguments from the stored tool-call row: Python's json parses the
// gateway's record (an integer as an int, any other number as a float),
// Django writes it to a Postgres jsonb column with json.dumps, Postgres keeps
// it as numeric (no negative zero, never an exponent when written out) and
// Python's json parses that again before the console hashes and shows it
// with json.dumps. So 10.50 reads back as 10.5, 1e2 as 100.0, -0 as 0, -0.0
// as 0.0, 1e16 as 10000000000000000 and 1e-5 as 1e-05, while 1.0 stays 1.0.
// An integer is never parsed into a float64 here: only -0 is respelled. A
// number with a fraction or an exponent goes through float64 only to find
// Python's shortest spelling, which is kept only when its decimal value is
// exactly tok's (sameDecimal); 0.10000000000000000001, 9007199254740993.0
// and 1e400 keep their own spelling. The call is then sent with these
// canonical bytes, so the upstream gets the very value the console showed.
// The cross-language cases are api_contracts/gateway/mcp-approval-number-cases.json.
func canonicalNumber(tok string) string {
	if !strings.ContainsAny(tok, ".eE") {
		if tok == "-0" {
			return "0"
		}
		return tok
	}
	f, err := strconv.ParseFloat(tok, 64)
	if err != nil || math.IsInf(f, 0) || math.IsNaN(f) {
		return tok
	}
	out := consoleFloat(f)
	if !sameDecimal(tok, out) {
		return tok
	}
	return out
}

// consoleFloat is f as the console reads it back: Python's repr of the float
// (shortest round-trip digits; an exponent below 1e-4 or from 1e16, written
// e-05 or e+16), except that zero is 0.0 (jsonb has no negative zero) and a
// value from 1e16 is the integer Postgres writes out for the exponent form.
func consoleFloat(f float64) string {
	if f == 0 {
		return "0.0"
	}
	s := strconv.FormatFloat(f, 'e', -1, 64)
	sign := ""
	if s[0] == '-' {
		sign, s = "-", s[1:]
	}
	mant, expText, _ := strings.Cut(s, "e")
	exp, _ := strconv.Atoi(expText)
	digits := strings.Replace(mant, ".", "", 1)
	switch {
	case exp >= 16:
		return sign + digits + strings.Repeat("0", exp+1-len(digits))
	case exp < -4:
		return sign + mant + "e-" + fmt.Sprintf("%02d", -exp)
	case exp < 0:
		return sign + "0." + strings.Repeat("0", -exp-1) + digits
	case len(digits) <= exp+1:
		return sign + digits + strings.Repeat("0", exp+1-len(digits)) + ".0"
	default:
		return sign + digits[:exp+1] + "." + digits[exp+1:]
	}
}

// sameDecimal reports whether the JSON numbers a and b have exactly the same
// decimal value (any zero equals any zero), comparing their digits as text.
func sameDecimal(a, b string) bool {
	da, ka, za, oka := decimalOf(a)
	db, kb, zb, okb := decimalOf(b)
	if !oka || !okb {
		return false
	}
	if za || zb {
		return za && zb
	}
	return a[0] == '-' == (b[0] == '-') && da == db && ka == kb
}

// decimalOf is the JSON number s as digits d times ten to the power k, d
// with no leading or trailing zeros; zero is true for a zero value. ok is
// false for an exponent too large to read.
func decimalOf(s string) (d string, k int64, zero, ok bool) {
	s = strings.TrimPrefix(s, "-")
	mant, expText := s, ""
	if i := strings.IndexAny(s, "eE"); i >= 0 {
		mant, expText = s[:i], s[i+1:]
	}
	var exp int64
	if expText != "" {
		var err error
		if exp, err = strconv.ParseInt(expText, 10, 32); err != nil {
			return "", 0, false, false
		}
	}
	whole, frac, _ := strings.Cut(mant, ".")
	d = strings.TrimLeft(whole+frac, "0")
	k = exp - int64(len(frac))
	trimmed := strings.TrimRight(d, "0")
	k += int64(len(d) - len(trimmed))
	if trimmed == "" {
		return "", 0, true, true
	}
	return trimmed, k, false, true
}

// ErrApprovalDuplicateKey is arguments that name a member twice.
var ErrApprovalDuplicateKey = errors.New("approval arguments name a member twice")

// namesAMemberTwice reports whether any object in the JSON value raw names a
// member twice, comparing names as decoded (so an escaped spelling of a name
// is the same name). It reads the value iteratively; malformed JSON is left
// for the decoder to refuse.
func namesAMemberTwice(raw []byte) bool {
	type frame struct {
		keys    map[string]struct{} // nil for an array
		wantKey bool
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	var stack []*frame
	for {
		tok, err := dec.Token()
		if err != nil {
			return false
		}
		if d, ok := tok.(json.Delim); ok && (d == '}' || d == ']') {
			if len(stack) == 0 {
				return false
			}
			stack = stack[:len(stack)-1]
			if len(stack) == 0 {
				return false
			}
			continue
		}
		if n := len(stack); n > 0 && stack[n-1].keys != nil {
			top := stack[n-1]
			if top.wantKey {
				key, _ := tok.(string)
				if _, seen := top.keys[key]; seen {
					return true
				}
				top.keys[key] = struct{}{}
				top.wantKey = false
				continue
			}
			top.wantKey = true // after this member's value, a name or the end
		}
		if d, ok := tok.(json.Delim); ok {
			f := &frame{}
			if d == '{' {
				f.keys, f.wantKey = map[string]struct{}{}, true
			}
			stack = append(stack, f)
			continue
		}
		if len(stack) == 0 {
			return false
		}
	}
}
func approvalHash(b []byte) string { h := sha256.Sum256(b); return hex.EncodeToString(h[:]) }

// ApprovalPrincipal is the public contract's identity, not a credential.
type ApprovalPrincipal struct {
	Kind     PrincipalKind `json:"kind"`
	KeyID    string        `json:"key_id,omitempty"`
	UserID   string        `json:"user_id,omitempty"`
	ClientID string        `json:"client_id,omitempty"`
}

func approvalPrincipal(p Principal) ApprovalPrincipal {
	return ApprovalPrincipal{p.Kind, p.KeyID, p.UserID, p.ClientID}
}
func validApprovalPrincipal(p Principal) bool {
	if p.OrgID == "" || len(p.OrgID) > 256 || strings.ContainsAny(p.OrgID, "{}") {
		return false
	}
	switch p.Kind {
	case PrincipalKey:
		return p.KeyID != ""
	case PrincipalOAuth:
		return p.UserID != "" && p.ClientID != ""
	case PrincipalRuntime, PrincipalCallback:
		return p.TokenID != ""
	case PrincipalAdmin:
		return p.UserID != "" || p.KeyID != ""
	default:
		return false
	}
}
func approvalOwner(p Principal) string {
	// Bind runtime/callback token identity as well as its public subject.
	token := ""
	if p.Kind == PrincipalRuntime || p.Kind == PrincipalCallback {
		token = p.TokenID
	}
	raw, _ := json.Marshal(struct {
		Org       string
		Principal ApprovalPrincipal
		Token     string
	}{p.OrgID, approvalPrincipal(p), token})
	return approvalHash(raw)
}

// approvalBinding is what an approval is for. It binds the end user the call
// acts for (X-Agentcc-End-User, as sent: Check admits it before binding), so
// an approval for one end user's call is not the approval of the identical
// call for another end user or for none. A call for no end user binds what
// it bound before the end user was bound.
func approvalBinding(cc *CallContext, argsHash string) string {
	run := "run:" + cc.Agent.RunID
	if cc.Agent.RunID == "" {
		run = "principal:" + approvalOwner(cc.Principal)
	}
	raw, _ := json.Marshal(struct {
		Org, VS, Server, Tool, Account, Revision, Args, Run, Owner string
		EndUser                                                    string `json:",omitempty"`
	}{
		cc.Principal.OrgID, cc.VirtualServer, cc.Upstream.ServerID, cc.Tool.UpstreamName, approvalCredentialRef(cc), cc.Tool.Revision, argsHash, run, approvalOwner(cc.Principal),
		cc.EndUserHeader,
	})
	return approvalHash(raw)
}

func approvalPolicy(cc *CallContext) (tenant.MCPApprovalSettings, bool, error) {
	var policy tenant.MCPApprovalSettings
	if v := callViewOf(cc); v != nil {
		policy = v.vs.Approval
	} else if vs, ok := cc.OrgConfig.MCPVirtualServer(cc.VirtualServer); ok {
		policy = vs.Approval
	}
	if policy.Require == "" || policy.Require == "none" {
		if cc.PolicyApproval == "" {
			return policy, false, nil
		}
		if policy.Validity == "" {
			policy.Validity = "once"
		}
		if policy.TTLSeconds <= 0 {
			policy.TTLSeconds = 900
		}
		return policy, true, nil
	}
	if policy.Validity != "once" && policy.Validity != "ttl" {
		return policy, false, errors.New("unsupported approval validity")
	}
	if policy.TTLSeconds <= 0 || int64(policy.TTLSeconds) > int64((time.Duration(1<<63-1)-approvalRetention)/time.Second) {
		return policy, false, errors.New("invalid approval TTL")
	}
	if cc.PolicyApproval != "" {
		return policy, true, nil
	}
	// "write" and "destructive" go by what a tool says about itself, so they have a
	// list of their own for tools that wait beside it. A Tools list there has never
	// counted, and one that is stored does not begin to.
	named := policy.AlsoTools
	if policy.Require == "listed" {
		named = policy.Tools
	}
	names := []string{cc.Tool.ExposedName, cc.Upstream.ServerID + "/" + cc.Tool.UpstreamName, cc.Upstream.ServerID + "__" + cc.Tool.UpstreamName}
	if view := callViewOf(cc); view != nil && view.tools != nil {
		if entry, ok := view.tools.Lookup(cc.Tool.ExposedName); ok {
			names = view.names(entry).all
		}
	}
	listed := vserver.Any(named, names...)
	switch policy.Require {
	case "listed":
		return policy, listed, nil
	case "write":
		if listed {
			return policy, true, nil
		}
		// Every write / mutating tool requires approval, not destructive-only (OME-1466).
		// Only tools explicitly annotated readOnlyHint=true (and not destructive) on a
		// trusted-annotations server bypass approval.
		a := cc.Tool.Annotations
		if a != nil && a.DestructiveHint != nil && *a.DestructiveHint {
			return policy, true, nil
		}
		srv, _ := cc.OrgConfig.MCPServer(cc.Upstream.ServerID)
		trusted := srv.TrustedAnnotations
		if pool := TenantPoolOf(cc); pool != nil {
			resolved, ok := pool.Server(cc.Upstream.ServerID)
			if !ok {
				return policy, false, errors.New("approval upstream unavailable")
			}
			trusted = resolved.TrustedAnnotations
		}
		if !trusted {
			return policy, true, nil
		}
		if a != nil && a.ReadOnlyHint != nil && *a.ReadOnlyHint {
			return policy, false, nil
		}
		// Any non-read-only tool (including harmless writes with destructiveHint=false
		// or missing readOnlyHint) requires approval.
		return policy, true, nil
	case "destructive":
		if listed {
			return policy, true, nil
		}
		a := cc.Tool.Annotations
		if a != nil && a.DestructiveHint != nil && *a.DestructiveHint {
			return policy, true, nil
		}
		srv, _ := cc.OrgConfig.MCPServer(cc.Upstream.ServerID)
		trusted := srv.TrustedAnnotations
		if pool := TenantPoolOf(cc); pool != nil {
			resolved, ok := pool.Server(cc.Upstream.ServerID)
			if !ok {
				return policy, false, errors.New("approval upstream unavailable")
			}
			trusted = resolved.TrustedAnnotations
		}
		if !trusted {
			return policy, true, nil
		}
		if a != nil && a.ReadOnlyHint != nil && *a.ReadOnlyHint {
			return policy, false, nil
		}
		// The MCP default is destructive unless explicitly declared otherwise.
		return policy, a == nil || a.DestructiveHint == nil || *a.DestructiveHint, nil
	default:
		return policy, false, errors.New("unsupported approval policy")
	}
}

// maxConstShown bounds the const value a constInputRefusal repeats.
const maxConstShown = 256

// constInputRefusal refuses approval-gated arguments that leave out a
// top-level input the tool's inputSchema fixes with a const, or give it as
// null when the const is not null. A REST connector sends such an input
// with its const anyway, so the approval would bind arguments without the
// value the vendor gets. The refusal names the input and the value it must
// have (the tool's own, never the caller's). It is nil when the schema
// declares no such input or cannot be read.
func constInputRefusal(schema, canonical json.RawMessage) *Denial {
	if len(bytes.TrimSpace(schema)) == 0 {
		return nil
	}
	var s struct {
		Properties map[string]map[string]json.RawMessage `json:"properties"`
	}
	if json.Unmarshal(schema, &s) != nil || len(s.Properties) == 0 {
		return nil
	}
	var args map[string]json.RawMessage
	if json.Unmarshal(canonical, &args) != nil {
		return nil
	}
	names := make([]string, 0, len(s.Properties))
	for name := range s.Properties {
		names = append(names, name)
	}
	sort.Strings(names)
	for _, name := range names {
		c, ok := s.Properties[name]["const"]
		if !ok {
			continue
		}
		v, given := args[name]
		if given && (!isJSONNull(v) || isJSONNull(c)) {
			continue
		}
		var compact bytes.Buffer
		value := "the value its input schema fixes"
		if json.Compact(&compact, c) == nil && compact.Len() <= maxConstShown {
			value = compact.String()
		}
		quoted, _ := json.Marshal(name)
		if len(quoted) > maxConstShown {
			quoted = []byte("an input")
		}
		return rpcDenial(ErrCodeInvalidParams, "invalid_arguments",
			"The arguments leave out "+string(quoted)+", which this tool always sends as "+value+
				"; the call was not made. Send "+string(quoted)+" with that value so the approval shows it.")
	}
	return nil
}

func approvalCredentialRef(cc *CallContext) string {
	if cc == nil {
		return ""
	}
	if cc.preCredRefSet {
		return cc.preCredRef
	}
	return cc.Credential.Ref
}

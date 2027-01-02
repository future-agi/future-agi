package mcp

import (
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"unicode/utf8"

	"github.com/futureagi/agentcc-gateway/internal/privacy"
)

// hookCheckApproval is step 10 of the tools/call chain (chain.go).
const hookCheckApproval = "checkApproval"

const maxElicitationArgsPreviewBytes = 1024

// InteractiveApprovalTranslator is an optional Translator extension for
// explicitly opted-in interactive MCP 2025 tool-approval elicitation.
// By default (AllowsInteractiveApproval() == false), all approvals must go
// through ApprovalManager so clients can never self-approve held tool calls.
type InteractiveApprovalTranslator interface {
	AllowsInteractiveApproval() bool
	ElicitApproval(cc *CallContext, params json.RawMessage) (resp json.RawMessage, delivered bool, err error)
}

// checkApproval delegates to the shared approval provider, or—only when
// interactive elicitation is explicitly enabled—translates the approval prompt
// into an in-band MCP 2025 elicitation/create request for elicitation-capable
// clients. Approval retries use the ordinary chain: an approval never overrides
// visibility, ACLs or quarantine.
//
// The admin's Try a tool (principal admin, AdminTestTool) never asks for an
// approval: it has no key or user an approval could be bound to, and its
// call carries no approval id to claim one with. A tool its virtual server
// holds for an approval is refused with approval_required, and nothing runs
// or is created. A policy that cannot be read stays the provider's answer.
func checkApproval(s *Server, cc *CallContext) *Denial {
	observeHook(cc, hookCheckApproval)
	if !cc.preCredRefSet {
		cc.preCredRef = cc.Credential.Ref
		cc.preCredRefSet = true
	}
	if cc.Principal.Kind == PrincipalAdmin {
		if _, required, err := approvalPolicy(cc); err == nil && required {
			return adminApprovalRequired()
		}
	}
	return s.checkApprovalWithElicitation(cc)
}

// checkApprovalWithElicitation enforces ApprovalManager by default. Only when
// the wired Translator explicitly opts in via InteractiveApprovalTranslator,
// the call carries no async approval retry ID, and the client declares
// capabilities.elicitation, it validates canonical arguments first and attempts
// interactive elicitation. Explicit user decline/cancel denies immediately;
// unavailable delivery falls back to ApprovalManager.
func (s *Server) checkApprovalWithElicitation(cc *CallContext) *Denial {
	retry, _ := cc.Context().Value(approvalRetryKey{}).(approvalRetry)
	if retry.ID == "" && !retry.Invalid && cc.Principal.Kind != PrincipalAdmin {
		if _, required, err := approvalPolicy(cc); err == nil && required && cc.ClientSupportsElicitation() {
			if tr, ok := s.Deps().Translator.(InteractiveApprovalTranslator); ok && tr.AllowsInteractiveApproval() {
				if handled, d := s.elicitToolApproval(cc, tr); handled {
					return d
				}
			}
		}
	}
	d := s.Deps().Approvals.Check(cc)
	if d == nil && retry.ID != "" {
		cc.ApprovalGranted = true
		cc.ApprovedArgsHash = cc.ArgsHash
	}
	return d
}

// elicitToolApproval validates canonical arguments and sends an MCP 2025
// elicitation/create request displaying tool + redacted arguments.
// Returns (true, nil) when approved (after persisting audit record if
// ApprovalManager is wired), (true, denial) on validation error or explicit
// user rejection/decline/cancel, and (false, nil) only when interactive
// delivery is unavailable so the caller falls back to ApprovalManager.
type elicitedApprovalRecorder interface {
	RecordElicitedApproval(cc *CallContext, canonical []byte, argsHash, ruleLabel, note string) (ApprovalRecord, error)
}

func resolveElicitedRecorder(p Approvals) (elicitedApprovalRecorder, bool) {
	if p == nil {
		return nil, false
	}
	if am, ok := p.(*ApprovalManager); ok && am == nil {
		return nil, false
	}
	rec, ok := p.(elicitedApprovalRecorder)
	return rec, ok && rec != nil
}

func (s *Server) elicitToolApproval(cc *CallContext, tr InteractiveApprovalTranslator) (bool, *Denial) {
	// P2-10: Opted-in interactive elicitation must NEVER proceed unless an audit
	// ApprovalRecord can be persisted (fail closed when Approvals is missing or
	// does not support recording elicited approvals).
	recorder, canRecord := resolveElicitedRecorder(s.Deps().Approvals)
	if !canRecord {
		return true, approvalUnavailable()
	}
	if !validApprovalPrincipal(cc.Principal) || cc.VirtualServer == "" {
		logUnchecked(cc, "approval", missingIdentity(cc))
		return true, approvalUnavailable()
	}
	if d := admitEndUserHeader(cc); d != nil {
		return true, d
	}
	canonical, err := CanonicalApprovalBytes(cc.Args)
	if errors.Is(err, ErrApprovalDuplicateKey) {
		return true, rpcDenial(ErrCodeInvalidParams, "invalid_arguments",
			"The arguments name a member twice; the call was not made. Send each member once.")
	}
	if err != nil {
		return true, approvalMismatch("", "Approval arguments are not a valid object.")
	}
	if cc.legacy.tool != nil {
		if d := constInputRefusal(cc.legacy.tool.Tool.InputSchema, canonical); d != nil {
			return true, d
		}
	}
	argsHash := approvalHash(canonical)
	cc.ArgsHash = argsHash
	if err := cc.SetArgs(canonical); err != nil {
		return true, approvalMismatch("", "Approval arguments are not a valid object.")
	}

	ruleLabel := cc.PolicyApproval
	if ruleLabel == "" {
		ruleLabel = "virtual_server_approval"
	}
	argsPreview := redactAndBoundPreview(string(canonical), maxElicitationArgsPreviewBytes)
	msg := fmt.Sprintf("Approve execution of MCP tool %q on server %q (policy: %s, args_hash: %s)?\nArguments: %s",
		cc.Tool.ExposedName, cc.Upstream.ServerID, ruleLabel, argsHash, argsPreview)
	params, err := json.Marshal(map[string]any{
		"message": msg,
		"requestedSchema": map[string]any{
			"type": "object",
			"properties": map[string]any{
				"approved": map[string]any{
					"type":        "boolean",
					"title":       "Approve tool call",
					"description": "Set true to execute this tool call, or false to reject it.",
					"default":     false,
				},
				"note": map[string]any{
					"type":  "string",
					"title": "Optional decision note",
				},
			},
			"required": []string{"approved"},
		},
	})
	if err != nil {
		return false, nil
	}
	rawResp, delivered, err := tr.ElicitApproval(cc, params)
	if err != nil || !delivered {
		// Interactive delivery unavailable (e.g. no open SSE stream or timeout):
		// fall back to ApprovalManager.
		return false, nil
	}
	var resp struct {
		Action  string `json:"action"`
		Content struct {
			Approved *bool  `json:"approved"`
			Note     string `json:"note"`
		} `json:"content"`
	}
	if json.Unmarshal(rawResp, &resp) != nil {
		return true, approvalRefusal("approval_denied", "Malformed elicitation approval response; the call was not made.")
	}
	switch strings.ToLower(strings.TrimSpace(resp.Action)) {
	case "accept":
		if resp.Content.Approved != nil && *resp.Content.Approved {
			rec, err := recorder.RecordElicitedApproval(cc, canonical, argsHash, ruleLabel, resp.Content.Note)
			if err != nil {
				return true, approvalUnavailable()
			}
			approvalID := rec.ID
			cc.ApprovalGranted = true
			cc.ApprovedArgsHash = argsHash
			meta := map[string]any{
				"approved":  true,
				"rule":      ruleLabel,
				"args_hash": argsHash,
			}
			if approvalID != "" {
				meta["approval_id"] = approvalID
			}
			cc.SetResponseMeta("io.futureagi/elicitation_approval", meta)
			return true, nil
		}
		return true, approvalRefusal("approval_denied", "Tool execution was rejected via user elicitation.")
	case "decline":
		return true, approvalRefusal("approval_denied", "Tool execution was declined via user elicitation.")
	case "cancel":
		return true, approvalRefusal("approval_denied", "Tool execution was cancelled via user elicitation.")
	default:
		return true, approvalRefusal("approval_denied", "Unrecognized elicitation approval action; the call was not made.")
	}
}

func redactAndBoundPreview(s string, maxBytes int) string {
	clean := privacy.RedactCredentials(s, scrubMarker)
	if maxBytes <= 0 || len(clean) <= maxBytes {
		return clean
	}
	cut := maxBytes
	for cut > 0 && !utf8.RuneStart(clean[cut]) {
		cut--
	}
	return clean[:cut] + "...(truncated)"
}

// adminApprovalRequired is the admin's Try a tool answer for a tool that needs
// an approval before it runs.
func adminApprovalRequired() *Denial {
	return approvalRefusal("approval_required", "This tool needs an approval before it runs, so Try a tool cannot run it. Agents' calls to it wait for an approval.")
}

// The default preserves unconfigured behavior, but cannot silently allow a
// configured approval policy when executable wiring is absent.
type noApprovals struct{}

func (noApprovals) Check(cc *CallContext) *Denial {
	_, required, err := approvalPolicy(cc)
	retry, _ := cc.Context().Value(approvalRetryKey{}).(approvalRetry)
	if required || err != nil || retry.ID != "" || retry.Invalid {
		return approvalUnavailable()
	}
	return nil
}

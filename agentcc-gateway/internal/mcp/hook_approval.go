package mcp

import (
	"encoding/json"
	"fmt"
	"strings"
)

// hookCheckApproval is step 10 of the tools/call chain (chain.go).
const hookCheckApproval = "checkApproval"

// checkApproval delegates to the shared approval provider, or translates the
// approval prompt into an in-band MCP 2025 elicitation/create request when the
// client advertises elicitation capability and a Translator is installed.
// Approval retries use the ordinary chain: an approval never overrides
// visibility, ACLs or quarantine.
//
// The admin's Try a tool (principal admin, AdminTestTool) never asks for an
// approval: it has no key or user an approval could be bound to, and its
// call carries no approval id to claim one with. A tool its virtual server
// holds for an approval is refused with approval_required, and nothing runs
// or is created. A policy that cannot be read stays the provider's answer.
func checkApproval(s *Server, cc *CallContext) *Denial {
	observeHook(cc, hookCheckApproval)
	if cc.Principal.Kind == PrincipalAdmin {
		if _, required, err := approvalPolicy(cc); err == nil && required {
			return adminApprovalRequired()
		}
	}
	return s.checkApprovalWithElicitation(cc)
}

// checkApprovalWithElicitation attempts interactive MCP 2025 elicitation when
// the call requires approval, carries no async approval retry ID, the client
// advertises elicitation capability, and a non-default Translator is wired.
// If the client declines elicitation or elicitation cannot be delivered, it
// falls back seamlessly to the async ApprovalManager (approval_required).
func (s *Server) checkApprovalWithElicitation(cc *CallContext) *Denial {
	retry, _ := cc.Context().Value(approvalRetryKey{}).(approvalRetry)
	if retry.ID == "" && !retry.Invalid && cc.Principal.Kind != PrincipalAdmin {
		if _, required, err := approvalPolicy(cc); err == nil && required && cc.ClientSupportsElicitation() {
			tr := s.Deps().Translator
			if _, isDefault := tr.(declineElicitation); !isDefault && tr != nil {
				if handled, d := elicitToolApproval(cc, tr); handled {
					if d == nil {
						cc.ApprovalGranted = true
					}
					return d
				}
			}
		}
	}
	d := s.Deps().Approvals.Check(cc)
	if d == nil && retry.ID != "" {
		cc.ApprovalGranted = true
	}
	return d
}

// elicitToolApproval sends an MCP 2025 elicitation/create request to the
// client asking the user to approve or reject the tool call.
// Returns (true, nil) when approved, (true, denial) when explicitly rejected or
// cancelled, and (false, nil) when declined or unavailable so the caller falls
// back to the async approval workflow.
func elicitToolApproval(cc *CallContext, tr Translator) (bool, *Denial) {
	ruleLabel := cc.PolicyApproval
	if ruleLabel == "" {
		ruleLabel = "virtual_server_approval"
	}
	msg := fmt.Sprintf("Approve execution of MCP tool %q on server %q (policy: %s)?",
		cc.Tool.ExposedName, cc.Upstream.ServerID, ruleLabel)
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
	rawResp, err := tr.ServerRequest(cc, "elicitation/create", params)
	if err != nil || len(rawResp) == 0 {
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
		return false, nil
	}
	switch strings.ToLower(strings.TrimSpace(resp.Action)) {
	case "accept":
		if resp.Content.Approved != nil && *resp.Content.Approved {
			cc.SetResponseMeta("io.futureagi/elicitation_approval", map[string]any{
				"approved": true,
				"rule":     ruleLabel,
			})
			return true, nil
		}
		return true, approvalRefusal("approval_denied", "Tool execution was rejected via user elicitation.")
	case "cancel":
		return true, approvalRefusal("approval_denied", "Tool execution was cancelled via user elicitation.")
	default:
		// "decline" or unknown -> fall back to existing async approval workflow.
		return false, nil
	}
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

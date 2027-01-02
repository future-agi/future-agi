package server

import (
	"bytes"
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"net/url"
	"sort"
	"strconv"
	"strings"
	"unicode"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/mcp/contentbounds"
	"github.com/futureagi/agentcc-gateway/internal/mcp/contentpolicy"
	"github.com/futureagi/agentcc-gateway/internal/mcp/vserver"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/futureagi/agentcc-gateway/internal/toolrouter"
)

// registerToolsRoutes registers the Gateway Virtual MCP / Enterprise Tool
// discovery, BM25-IDF dynamic search, and validated execution endpoints.
func (s *Server) registerToolsRoutes(router *Router) {
	router.Handle("GET", "/v1/tools", s.handleListTools)
	router.Handle("POST", "/v1/tools/search", s.handleSearchTools)
	router.Handle("POST", "/v1/tools/execute", s.handleExecuteTool)
}

// ownTools are the tools that r's caller can call on the MCP endpoint, and whether
// they could be read. A gateway without MCP has none.
func (s *Server) ownTools(r *http.Request) (own []toolrouter.OwnTool, known bool) {
	if s.mcp == nil || s.mcp.Registry() == nil {
		return nil, true
	}
	offered, err := s.mcp.OfferedTools(r)
	if err != nil {
		slog.Warn("tool catalog: the caller's own tools could not be read", "error", err)
		return nil, false
	}
	own = make([]toolrouter.OwnTool, 0, len(offered))
	for _, t := range offered {
		spec := toolrouter.ToolSpec{Name: t.Name, Title: t.Title, Description: t.Description}
		_ = json.Unmarshal(t.InputSchema, &spec.InputSchema)
		if a := t.Annotations; a != nil {
			on := func(hint *bool) bool { return hint != nil && *hint }
			spec.Annotations = toolrouter.ToolAnnotations{ReadOnlyHint: on(a.ReadOnlyHint), DestructiveHint: on(a.DestructiveHint), IdempotentHint: on(a.IdempotentHint), OpenWorldHint: on(a.OpenWorldHint)}
		}
		own = append(own, toolrouter.OwnTool{Name: t.Name, Server: t.ServerID, Spec: spec})
	}
	return own, true
}

func (s *Server) handleListTools(w http.ResponseWriter, r *http.Request) {
	cat, err := toolrouter.Default()
	if err != nil {
		models.WriteError(w, models.ErrInternal("tool catalog unavailable"))
		return
	}
	q := r.URL.Query()
	connector := strings.TrimSpace(q.Get("connector"))
	vertical := strings.TrimSpace(q.Get("vertical"))
	authScheme := strings.TrimSpace(q.Get("auth_scheme"))
	searchQuery := strings.TrimSpace(q.Get("q"))
	readOnly := q.Get("read_only") == "true"
	limit, _ := strconv.Atoi(q.Get("limit"))
	offset, _ := strconv.Atoi(q.Get("offset"))
	connLimit, _ := strconv.Atoi(q.Get("connectors_limit"))
	connOffset, _ := strconv.Atoi(q.Get("connectors_offset"))

	own, known := s.ownTools(r)
	items, total := cat.ListWithOwn(own, connector, vertical, readOnly, offset, limit)
	connectors, totalConnectorsMatched := cat.ListConnectors(vertical, authScheme, searchQuery, connOffset, connLimit)
	resp := map[string]interface{}{
		"object":                       "list",
		"version":                      cat.Bundle.Version,
		"connector_count":              cat.Bundle.ConnectorCount,
		"totalConnectors":              cat.Bundle.ConnectorCount,
		"verified_connector_count":     cat.VerifiedConnectorCount,
		"listed_connector_count":       cat.ListedConnectorCount,
		"unserved_rest_excluded_count": cat.UnservedRestExcludedCount,
		"native_api_connector_count":   cat.Bundle.NativeApiConnectorCount,
		"official_mcp_backed_count":    cat.Bundle.OfficialMcpBackedCount,
		"tool_count":                   cat.Bundle.ToolCount,
		"totalTools":                   cat.Bundle.ToolCount,
		"vertical_counts":              cat.Bundle.VerticalCounts,
		"verticalCounts":               cat.Bundle.VerticalCounts,
		"total_matched":                total,
		"total_connectors_matched":     totalConnectorsMatched,
		"own_tool_count":               len(own),
		"offset":                       offset,
		"data":                         items,
		"connectors":                   connectors,
	}
	if !known {
		resp["own_tools_unknown"] = true
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(resp)
}

func (s *Server) handleSearchTools(w http.ResponseWriter, r *http.Request) {
	cat, err := toolrouter.Default()
	if err != nil {
		models.WriteError(w, models.ErrInternal("tool catalog unavailable"))
		return
	}
	var req toolrouter.SearchRequest
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 1<<20)).Decode(&req); err != nil {
		models.WriteError(w, bodyReadRefusal(err, "invalid_json", "request body must be valid JSON"))
		return
	}
	if strings.TrimSpace(req.Query) == "" {
		models.WriteError(w, models.ErrBadRequest("missing_query", "field 'query' is required"))
		return
	}
	own, known := s.ownTools(r)
	resp := cat.SearchWithOwn(req, own)
	resp.OwnToolsUnknown = !known
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(resp)
}

type toolsExecuteRequest struct {
	Tool          string
	Arguments     map[string]interface{}
	RawArguments  json.RawMessage
	Approved      bool
	DryRun        *bool
	GetSchema     bool
	VirtualServer string
	ApprovalID    string
	RawApprovalID json.RawMessage
	ApprovalIDSet bool
}

var executeCanonicalTopKeys = []string{
	"tool", "arguments", "approved", "dry_run", "get_schema",
	"virtual_server", "approval_id", "_meta",
}

func canonicalFoldKey(s string) string {
	var b strings.Builder
	b.Grow(len(s))
	for _, r := range s {
		minR := r
		for next := unicode.SimpleFold(r); next != r; next = unicode.SimpleFold(next) {
			if next < minR {
				minR = next
			}
		}
		b.WriteRune(minR)
	}
	return b.String()
}

// checkAmbiguousTopKeys rejects top-level case-variant or Unicode-folded aliases
// of execute request fields so Go's case-insensitive struct unmarshaler can never
// silently read a different member than the validated one.
func checkAmbiguousTopKeys(fields map[string]json.RawMessage) bool {
	seen := make(map[string]struct{}, len(fields))
	for k := range fields {
		folded := canonicalFoldKey(k)
		if _, dup := seen[folded]; dup {
			return true
		}
		seen[folded] = struct{}{}
		for _, target := range executeCanonicalTopKeys {
			if k != target && strings.EqualFold(k, target) {
				return true
			}
		}
	}
	return false
}

func (s *Server) defaultAppConnectURL(targetID string) string {
	if s == nil || s.cfg == nil || strings.TrimSpace(targetID) == "" {
		return ""
	}
	base := strings.TrimRight(strings.TrimSpace(s.cfg.MCP.Django.BaseURL), "/")
	if base == "" {
		return ""
	}
	return base + "/agentcc/mcp/connect/" + url.PathEscape(strings.TrimSpace(targetID)) + "/start/"
}

// denialObjectMeta materializes d.Object().Metadata as a plain map so typed
// metadata (e.g. models.PaymentMeta) and RetryAfterSec (retry_after_s) survive
// intact on REST responses.
func denialObjectMeta(d *mcp.Denial) (metaMap map[string]any, rawMeta any) {
	if d == nil {
		return nil, nil
	}
	obj := d.Object()
	rawMeta = obj.Metadata
	if rawMeta == nil {
		return nil, nil
	}
	if m, ok := rawMeta.(map[string]any); ok {
		return m, rawMeta
	}
	encoded, err := json.Marshal(rawMeta)
	if err != nil {
		return nil, rawMeta
	}
	var m map[string]any
	if err := json.Unmarshal(encoded, &m); err != nil {
		return nil, rawMeta
	}
	return m, m
}

func (s *Server) writeMCPExecuteDenial(w http.ResponseWriter, tool string, dryRun bool, res mcp.ExecuteToolResult) {
	d := res.Denial
	if d == nil {
		models.WriteError(w, models.ErrInternal("tool execution failed"))
		return
	}
	for k, vals := range d.Header {
		for _, v := range vals {
			w.Header().Add(k, v)
		}
	}
	if d.RetryAfterSec > 0 && w.Header().Get("Retry-After") == "" {
		w.Header().Set("Retry-After", strconv.Itoa(d.RetryAfterSec))
	}

	metaMap, objMeta := denialObjectMeta(d)

	if d.Code == mcp.CodeAuthRequired {
		serverID := res.ServerID
		if sid, _ := metaMap["server_id"].(string); sid != "" {
			serverID = sid
		}
		appID := res.AppID
		if appID == "" {
			appID = serverID
		}
		if appID == "" {
			if prefix, _, ok := strings.Cut(tool, "__"); ok {
				appID = strings.TrimSpace(prefix)
			}
		}
		reason, _ := metaMap["reason"].(string)
		connectURL, _ := metaMap["connect_url"].(string)
		if connectURL == "" && reason != mcp.AuthReasonNoUserIdentity {
			if cr, _ := metaMap["connect_required"].(string); cr != "end_user" {
				connectTarget := serverID
				if connectTarget == "" {
					connectTarget = appID
				}
				connectURL = s.defaultAppConnectURL(connectTarget)
			}
		}
		status := http.StatusUnauthorized
		if reason == mcp.AuthReasonNoUserIdentity {
			status = http.StatusForbidden
		} else if cr, _ := metaMap["connect_required"].(string); cr == "end_user" {
			status = http.StatusForbidden
		}
		payload := map[string]any{
			"ok":          false,
			"tool":        tool,
			"dry_run":     dryRun,
			"code":        mcp.CodeAuthRequired,
			"error":       d.Message,
			"app_id":      appID,
			"connector":   appID,
			"server_id":   serverID,
			"reason":      reason,
			"connect_url": connectURL,
		}
		if cr, _ := metaMap["connect_required"].(string); cr != "" {
			payload["connect_required"] = cr
		} else if appID != "" {
			payload["next_command"] = "fagi link " + appID
		}
		if objMeta != nil {
			payload["metadata"] = objMeta
		}
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Cache-Control", "no-store")
		w.WriteHeader(status)
		_ = json.NewEncoder(w).Encode(payload)
		return
	}

	status := d.HTTPStatus
	if status == 0 {
		switch d.Code {
		case mcp.AuthMissingCredentials, mcp.AuthInvalidAPIKey, mcp.AuthInvalidToken:
			status = http.StatusUnauthorized
		case mcp.AuthIPNotAllowed, mcp.AuthInsufficientScope,
			"tool_denied", "tool_quarantined", "tool_call_blocked", "tool_result_blocked",
			"guardrail_blocked", "blocked", "policy_denied", "approval_denied", "approval_required",
			"approval_pending", "approval_mismatch", "flow_blocked", "bundle_wallet_fallback_disabled",
			mcp.CodeEndUserIdentityRequired, "end_user_conflict":
			status = http.StatusForbidden
		case "input_required":
			status = http.StatusAccepted
		case "tool_not_found", "unknown_tool", "virtual_server_not_found", "resource_not_found", "prompt_not_found":
			status = http.StatusNotFound
		case "invalid_arguments", "invalid_params", "duplicate_json_key", "tool_call_depth_exceeded", "request_state_invalid":
			status = http.StatusBadRequest
		case "rate_limited", "tool_rate_limited", "budget_exceeded", "run_limit_exceeded", "run_stopped", "agent_run_stopped":
			status = http.StatusTooManyRequests
		case "insufficient_credits", "managed_credits_exhausted", "managed_spend_paused", mcp.CodeRunPaused, mcp.CodeEnvelopeExceeded:
			status = http.StatusPaymentRequired
		case mcp.AuthStoreUnavailable, mcp.CodePolicyUnavailable, "managed_billing_unavailable", "managed_price_missing", "managed_billing_settlement_pending":
			status = http.StatusServiceUnavailable
		default:
			switch d.Type {
			case models.ErrTypeAuthentication:
				status = http.StatusUnauthorized
			case models.ErrTypePermission:
				status = http.StatusForbidden
			case models.ErrTypePaymentRequired:
				status = http.StatusPaymentRequired
			case models.ErrTypeNotFound:
				status = http.StatusNotFound
			case models.ErrTypeRateLimit:
				status = http.StatusTooManyRequests
			case models.ErrTypeInvalidRequest:
				status = http.StatusBadRequest
			case models.ErrTypeServer:
				status = http.StatusServiceUnavailable
			default:
				status = http.StatusBadGateway
			}
		}
	}
	payload := map[string]any{
		"ok":      false,
		"tool":    tool,
		"dry_run": dryRun,
		"code":    d.Code,
		"error":   d.Message,
	}
	if res.ServerID != "" {
		payload["server_id"] = res.ServerID
	}
	if res.AppID != "" {
		payload["connector"] = res.AppID
		payload["app_id"] = res.AppID
	}
	if d.Code == "approval_required" || d.Code == "approval_pending" {
		if aid, _ := metaMap["approval_id"].(string); aid != "" {
			payload["approval_id"] = aid
		}
		if pollURL, _ := metaMap["poll_url"].(string); pollURL != "" {
			payload["poll_url"] = pollURL
		}
		if approveURL, _ := metaMap["approve_url"].(string); approveURL != "" {
			payload["approve_url"] = approveURL
		}
		if expAt, ok := metaMap["expires_at"]; ok && expAt != nil {
			payload["expires_at"] = expAt
		}
	}
	if len(metaMap) > 0 || (objMeta != nil && d.Metadata != nil) {
		payload["metadata"] = objMeta
	}
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(payload)
}

// orgServersForCatalogApp returns the enabled MCP server IDs configured on orgCfg
// matching appID (either by server ID or catalog_ref app prefix), along with the
// caller-usable virtual servers that expose at least one of those servers.
func orgServersForCatalogApp(orgCfg *tenant.OrgConfig, appID string, principal vserver.Principal) (matchingServers []string, usableVS []string) {
	if orgCfg == nil || orgCfg.MCP == nil || !orgCfg.MCP.Enabled || strings.TrimSpace(appID) == "" {
		return nil, nil
	}
	matched := map[string]bool{}
	for srvID := range orgCfg.MCP.Servers {
		srvCfg, ok := orgCfg.MCPServer(srvID)
		if !ok || !srvCfg.Enabled {
			continue
		}
		if strings.EqualFold(srvID, appID) || strings.EqualFold(catalogAppIDFromRef(srvCfg.CatalogRef, srvID), appID) {
			matched[srvID] = true
			matchingServers = append(matchingServers, srvID)
		}
	}
	if len(matchingServers) == 0 {
		return nil, nil
	}
	sort.Strings(matchingServers)

	slugs := make([]string, 0, len(orgCfg.MCP.VirtualServers))
	for slug, rawVS := range orgCfg.MCP.VirtualServers {
		if rawVS != nil {
			slugs = append(slugs, slug)
		}
	}
	sort.Strings(slugs)
	for _, slug := range slugs {
		vs, ok := orgCfg.MCPVirtualServer(slug)
		if !ok || !vserver.Usable(vs.Access, principal) {
			continue
		}
		exposes := false
		for _, member := range vs.Members {
			m := strings.TrimSpace(member)
			if m == "*" {
				exposes = true
				break
			}
			if srvName, _, hasAcct := strings.Cut(m, "@"); hasAcct {
				m = strings.TrimSpace(srvName)
			}
			if matched[m] {
				exposes = true
				break
			}
		}
		if exposes {
			label := vs.Slug
			if label == "" {
				label = vs.ID
			}
			if label != "" {
				usableVS = append(usableVS, label)
			}
		}
	}
	return matchingServers, usableVS
}

func (s *Server) handleExecuteTool(w http.ResponseWriter, r *http.Request) {
	cat, err := toolrouter.Default()
	if err != nil {
		models.WriteError(w, models.ErrInternal("tool catalog unavailable"))
		return
	}
	// Reject duplicate JSON keys, excessive depth/nodes, and oversized bodies
	// using the exact contentpolicy guard used on POST /mcp so duplicate keys
	// like {"q":"<blocked>","q":"safe"} can never bypass guardrails or schema checks.
	bodyBytes, err := contentpolicy.ReadObject(r.Body, 1<<20)
	if err != nil {
		var bound *contentbounds.Error
		if errors.As(err, &bound) {
			switch bound.Code() {
			case contentbounds.CodeReadBytes:
				models.WriteError(w, &models.APIError{
					Status:  http.StatusRequestEntityTooLarge,
					Type:    models.ErrTypeInvalidRequest,
					Code:    "request_too_large",
					Message: "request body exceeds maximum allowed size",
				})
				return
			case contentbounds.CodeDuplicateKey:
				models.WriteError(w, models.ErrBadRequest("duplicate_json_key", "request body must not contain duplicate JSON keys"))
				return
			}
		}
		models.WriteError(w, bodyReadRefusal(err, "invalid_json", "request body must be a valid JSON object"))
		return
	}

	var topFields map[string]json.RawMessage
	if err := json.Unmarshal(bodyBytes, &topFields); err != nil {
		models.WriteError(w, models.ErrBadRequest("invalid_json", "request body must be a valid JSON object"))
		return
	}
	if checkAmbiguousTopKeys(topFields) {
		models.WriteError(w, models.ErrBadRequest("duplicate_json_key", "request body contains ambiguous or case-variant field names"))
		return
	}

	var rawBody struct {
		Tool          string                     `json:"tool"`
		Arguments     json.RawMessage            `json:"arguments,omitempty"`
		Approved      bool                       `json:"approved,omitempty"`
		DryRun        *bool                      `json:"dry_run,omitempty"`
		GetSchema     bool                       `json:"get_schema,omitempty"`
		VirtualServer string                     `json:"virtual_server,omitempty"`
		ApprovalID    json.RawMessage            `json:"approval_id,omitempty"`
		Meta          map[string]json.RawMessage `json:"_meta,omitempty"`
	}
	if err := json.Unmarshal(bodyBytes, &rawBody); err != nil {
		models.WriteError(w, models.ErrBadRequest("invalid_json", "request body must be valid JSON"))
		return
	}
	toolName := strings.TrimSpace(rawBody.Tool)
	if toolName == "" {
		models.WriteError(w, models.ErrBadRequest("missing_tool", "field 'tool' is required"))
		return
	}
	var argsMap map[string]interface{}
	if trimmedArgs := bytes.TrimSpace(rawBody.Arguments); len(trimmedArgs) > 0 && !bytes.Equal(trimmedArgs, []byte("null")) {
		if err := json.Unmarshal(trimmedArgs, &argsMap); err != nil {
			models.WriteError(w, models.ErrBadRequest("invalid_arguments", "field 'arguments' must be a JSON object"))
			return
		}
	}

	// Accept approval retry ID from either top-level "approval_id" or
	// "_meta": {"io.futureagi/approval_id": "..."}. If both are sent with
	// different values, fail closed 400.
	topApprovalRaw, hasTopApproval := topFields["approval_id"]
	if hasTopApproval && bytes.Equal(bytes.TrimSpace(topApprovalRaw), []byte("null")) {
		hasTopApproval = false
	}
	metaApprovalRaw, hasMetaApproval := rawBody.Meta["io.futureagi/approval_id"]
	if hasMetaApproval && bytes.Equal(bytes.TrimSpace(metaApprovalRaw), []byte("null")) {
		hasMetaApproval = false
	}
	var (
		approvalIDSet bool
		rawApprovalID json.RawMessage
		approvalIDStr string
	)
	if hasTopApproval && hasMetaApproval {
		var topStr, metaStr string
		if json.Unmarshal(topApprovalRaw, &topStr) != nil || json.Unmarshal(metaApprovalRaw, &metaStr) != nil || topStr != metaStr {
			models.WriteError(w, models.ErrBadRequest("invalid_request", "conflicting approval_id in request body and _meta"))
			return
		}
		approvalIDSet = true
		rawApprovalID = topApprovalRaw
		approvalIDStr = topStr
	} else if hasTopApproval {
		approvalIDSet = true
		rawApprovalID = topApprovalRaw
		_ = json.Unmarshal(topApprovalRaw, &approvalIDStr)
	} else if hasMetaApproval {
		approvalIDSet = true
		rawApprovalID = metaApprovalRaw
		_ = json.Unmarshal(metaApprovalRaw, &approvalIDStr)
	}

	req := toolsExecuteRequest{
		Tool:          toolName,
		Arguments:     argsMap,
		RawArguments:  rawBody.Arguments,
		Approved:      rawBody.Approved,
		DryRun:        rawBody.DryRun,
		GetSchema:     rawBody.GetSchema,
		VirtualServer: strings.TrimSpace(rawBody.VirtualServer),
		ApprovalID:    approvalIDStr,
		RawApprovalID: rawApprovalID,
		ApprovalIDSet: approvalIDSet,
	}
	// Safe default: omitted dry_run performs a dry run (matching toolrouter and
	// futureagi-cli). Live upstream execution occurs only when "dry_run": false
	// is explicitly supplied.
	dryRun := true
	if req.DryRun != nil {
		dryRun = *req.DryRun
	}

	// 1. Route through the live MCP server first whenever MCP is initialized.
	if s.mcp != nil && s.mcp.Registry() != nil {
		mcpEp := "/mcp"
		if s.cfg != nil {
			mcpEp = mcpEndpoint(s.cfg)
		}
		mcpRes, mcpErr := s.mcp.ExecuteToolHTTP(r, mcp.ExecuteToolRequest{
			Tool:          req.Tool,
			Arguments:     req.Arguments,
			RawArguments:  req.RawArguments,
			DryRun:        dryRun,
			GetSchema:     req.GetSchema,
			VirtualServer: req.VirtualServer,
			ApprovalID:    req.ApprovalID,
			RawApprovalID: req.RawApprovalID,
			ApprovalIDSet: req.ApprovalIDSet,
			MCPEndpoint:   mcpEp,
		})
		if mcpErr == nil {
			if mcpRes.OK {
				payload := map[string]any{
					"ok":        true,
					"tool":      mcpRes.Tool,
					"server_id": mcpRes.ServerID,
					"connector": mcpRes.AppID,
					"source":    "mcp",
					"dry_run":   mcpRes.DryRun,
				}
				if req.GetSchema {
					payload["description"] = mcpRes.Description
					if mcpRes.Title != "" {
						payload["title"] = mcpRes.Title
					}
					if len(mcpRes.InputSchema) > 0 {
						payload["input_schema"] = mcpRes.InputSchema
					}
					if mcpRes.Annotations != nil {
						payload["annotations"] = mcpRes.Annotations
					}
				} else if mcpRes.DryRun {
					payload["validated"] = mcpRes.Validated
					if mcpRes.Description != "" && mcpRes.ServerID == "" {
						payload["description"] = mcpRes.Description
					}
					if mcpRes.RequiresApproval {
						payload["requires_approval"] = true
						payload["approval_rule"] = mcpRes.ApprovalRule
					}
					if len(mcpRes.InputSchema) > 0 {
						payload["input_schema"] = mcpRes.InputSchema
					}
				} else {
					payload["is_error"] = mcpRes.IsError
					payload["result"] = mcpRes.Result
					if len(mcpRes.Meta) > 0 {
						payload["meta"] = mcpRes.Meta
					}
				}
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set("Cache-Control", "no-store")
				w.WriteHeader(http.StatusOK)
				_ = json.NewEncoder(w).Encode(payload)
				return
			}
			if mcpRes.Denial != nil {
				// Fall through to catalog ONLY when the tool was not found on MCP and
				// the caller did not pin an explicit virtual server.
				isNotFound := mcpRes.Denial.Code == "tool_not_found" || mcpRes.Denial.Code == "unknown_tool"
				if !isNotFound || req.VirtualServer != "" {
					s.writeMCPExecuteDenial(w, req.Tool, dryRun, mcpRes)
					return
				}
				// Explicit live call (dry_run=false) by an authenticated org caller for
				// a catalog tool: check whether the org ALREADY has an enabled server
				// for that app before returning 403 auth_required.
				if !req.GetSchema && !dryRun && mcpRes.Authenticated {
					if it, ok := cat.GetTool(req.Tool); ok {
						appID := it.Connector
						var orgCfg *tenant.OrgConfig
						if s.TenantStore != nil && mcpRes.OrgID != "" {
							orgCfg = s.TenantStore.Get(mcpRes.OrgID)
						}
						matchingServers, usableVS := orgServersForCatalogApp(orgCfg, appID, vserver.Principal{
							KeyID:  mcpRes.KeyID,
							UserID: mcpRes.UserID,
							Groups: mcpRes.Groups,
						})
						if len(matchingServers) > 0 {
							msg := "Tool " + req.Tool + " is not exposed on the default MCP endpoint for this organization."
							if len(usableVS) > 0 {
								msg = "Tool " + req.Tool + " is not on the default endpoint; app " + appID + " is configured in virtual server(s): " + strings.Join(usableVS, ", ") + ". Pass virtual_server to invoke it."
							}
							respPayload := map[string]any{
								"ok":        false,
								"tool":      req.Tool,
								"connector": appID,
								"app_id":    appID,
								"dry_run":   false,
								"code":      "tool_not_found",
								"error":     msg,
							}
							if len(usableVS) > 0 {
								respPayload["virtual_servers"] = usableVS
							}
							w.Header().Set("Content-Type", "application/json")
							w.Header().Set("Cache-Control", "no-store")
							w.WriteHeader(http.StatusNotFound)
							_ = json.NewEncoder(w).Encode(respPayload)
							return
						}
						w.Header().Set("Content-Type", "application/json")
						w.Header().Set("Cache-Control", "no-store")
						w.WriteHeader(http.StatusForbidden)
						_ = json.NewEncoder(w).Encode(map[string]any{
							"ok":           false,
							"tool":         it.FullName,
							"connector":    appID,
							"app_id":       appID,
							"dry_run":      false,
							"code":         mcp.CodeAuthRequired,
							"reason":       mcp.AuthReasonNoToken,
							"error":        "App " + appID + " is not connected for this organization yet. Connect it first.",
							"connect_url":  s.defaultAppConnectURL(appID),
							"next_command": "fagi link " + appID,
						})
						return
					}
				}
			}
		} else if !errors.Is(mcpErr, mcp.ErrExecuteUnavailable) {
			models.WriteError(w, models.ErrInternal("tool execution failed"))
			return
		}
	}

	// 2. Catalog schema inspection fallback.
	if req.GetSchema {
		it, ok := cat.GetTool(req.Tool)
		if !ok {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusNotFound)
			_ = json.NewEncoder(w).Encode(toolrouter.ExecuteResponse{
				OK:    false,
				Tool:  req.Tool,
				Code:  "tool_not_found",
				Error: "tool not found",
			})
			return
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_ = json.NewEncoder(w).Encode(map[string]any{
			"ok":           true,
			"tool":         it.FullName,
			"connector":    it.Connector,
			"posture":      it.Tool.Posture,
			"source":       "catalog",
			"description":  it.Tool.Description,
			"input_schema": it.Tool.InputSchema,
		})
		return
	}

	// 3. Catalog dry-run compilation / unserved tool fallback.
	resp := cat.ExecuteTool(toolrouter.ExecuteRequest{
		Tool:      req.Tool,
		Arguments: req.Arguments,
		Approved:  req.Approved,
		DryRun:    req.DryRun,
	})
	status := http.StatusOK
	if !resp.OK {
		switch resp.Code {
		case "execution_not_supported":
			status = http.StatusNotImplemented
			if s.mcp != nil {
				resp.Error += ", or invoke tools via " + mcpEndpoint(s.cfg)
			}
		case "tool_not_found":
			status = http.StatusNotFound
		case "approval_denied":
			status = http.StatusForbidden
		default:
			status = http.StatusBadRequest
		}
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	json.NewEncoder(w).Encode(resp)
}

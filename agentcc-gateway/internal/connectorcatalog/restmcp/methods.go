package restmcp

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp/protocol"
)

// Methods the runtime serves.
const (
	methodInitialize = "initialize"
	methodPing       = "ping"
	methodDiscover   = "server/discover"
	methodToolsList  = "tools/list"
	methodToolsCall  = "tools/call"
)

// callLog is what one request's log line says. It never holds a credential,
// an argument, a vendor URL or vendor text.
type callLog struct {
	tool         string
	outcome      string
	vendorStatus int
	attempts     int
}

// dispatch answers one JSON-RPC request and logs it.
func (s *Server) dispatch(w http.ResponseWriter, r *http.Request, app *App, msg *message, era protocol.Era,
	cred *credential, start time.Time, shared bool) {
	lg := callLog{outcome: outcomeOK}
	status := http.StatusOK
	switch msg.Method {
	case methodInitialize:
		s.initialize(w, msg)
	case methodPing:
		s.writeResult(w, era, msg, json.RawMessage(`{}`))
	case methodDiscover:
		if !era.Stateless {
			lg.outcome = "method_not_found"
			writeError(w, http.StatusOK, msg.ID, codeMethodNotFound, "server/discover is a "+protocol.Version2026+" method", nil)
			break
		}
		s.discover(w, era, msg)
	case methodToolsList:
		lg.outcome = s.listTools(w, app, era, msg, cred, shared)
	case methodToolsCall:
		lg = s.callTool(r.Context(), w, app, era, msg, cred)
	default:
		lg.outcome = "method_not_found"
		writeError(w, http.StatusOK, msg.ID, codeMethodNotFound, "unknown method: "+truncate(msg.Method, 64), nil)
	}
	attrs := []any{"app", app.ID, "method", loggedMethod(msg.Method), "era", era.Served(), "status", status,
		"outcome", lg.outcome, "duration_ms", time.Since(start).Milliseconds()}
	if lg.tool != "" {
		attrs = append(attrs, "tool", lg.tool)
	}
	if lg.vendorStatus != 0 {
		attrs = append(attrs, "vendor_status", lg.vendorStatus)
	}
	if lg.attempts > 1 {
		attrs = append(attrs, "attempts", lg.attempts)
	}
	s.log.Info("connectors request", attrs...)
}

// loggedMethod is the method as the log line names it: a served method by
// name, anything else as "other", so text a client chose never reaches the
// log through the method field.
func loggedMethod(m string) string {
	switch m {
	case methodInitialize, methodPing, methodDiscover, methodToolsList, methodToolsCall:
		return m
	}
	return "other"
}

// writeResult writes a result; on the stateless era it carries the 2026
// envelope: resultType, serverInfo in _meta, and on a list or discover the
// caching fields (public: the runtime's answers to these do not depend on
// the caller's credential).
func (s *Server) writeResult(w http.ResponseWriter, era protocol.Era, msg *message, result json.RawMessage) {
	s.writeResultScoped(w, era, msg, result, protocol.CacheScopePublic)
}

func (s *Server) writeResultScoped(w http.ResponseWriter, era protocol.Era, msg *message, result json.RawMessage, scope string) {
	if era.Stateless {
		env := protocol.Envelope{ServerInfo: s.info, Cacheable: protocol.Cacheable(msg.Method), TTL: listTTL,
			CacheScope: scope}
		result = env.Decorate(result)
	}
	writeResult(w, msg.ID, result)
}

// capabilities: tools only. listChanged is not declared: the tool list is
// fixed for the life of the process.
var capabilities = json.RawMessage(`{"tools":{}}`)

// initialize negotiates a legacy revision: the client's when the runtime
// serves it, else the newest it serves. It opens no session (no
// Mcp-Session-Id): every request carries its own credential, so any replica
// answers any request.
func (s *Server) initialize(w http.ResponseWriter, msg *message) {
	var p struct {
		ProtocolVersion string `json:"protocolVersion"`
	}
	_ = json.Unmarshal(msg.Params, &p)
	version := legacyVersions[0]
	if contains(legacyVersions, p.ProtocolVersion) {
		version = p.ProtocolVersion
	}
	result, _ := json.Marshal(map[string]any{
		"protocolVersion": version,
		"capabilities":    capabilities,
		"serverInfo":      json.RawMessage(s.info),
	})
	writeResult(w, msg.ID, result)
}

// discover answers server/discover (2026-07-28).
func (s *Server) discover(w http.ResponseWriter, era protocol.Era, msg *message) {
	result, _ := json.Marshal(map[string]any{
		"supportedVersions": ServedVersions,
		"capabilities":      capabilities,
	})
	s.writeResult(w, era, msg, result)
}

// listTools serves one page of the app's tools. The cursor is the offset of
// the next page bound to this tool list, so a cursor from another app or an
// older build is refused rather than read as a position in this one.
//
// shared says the path answers more than one tool list, by credential, so the
// answer is cached for this caller only.
func (s *Server) listTools(w http.ResponseWriter, app *App, era protocol.Era, msg *message, cred *credential, shared bool) string {
	listed, hash := app.listedFor(cred)
	var p struct {
		Cursor string `json:"cursor"`
	}
	_ = json.Unmarshal(msg.Params, &p)
	offset := 0
	if p.Cursor != "" {
		var ok bool
		if offset, ok = openCursorFor(p.Cursor, hash, len(listed)); !ok {
			writeError(w, http.StatusOK, msg.ID, codeInvalidParams, "invalid cursor", nil)
			return "invalid_cursor"
		}
	}
	end, more := protocol.Page(len(listed), offset, s.pageSize)
	tools := listed[offset:end]
	if tools == nil {
		tools = []json.RawMessage{}
	}
	page := map[string]any{"tools": tools}
	if more {
		page["nextCursor"] = cursorFor(hash, end)
	}
	result, err := json.Marshal(page)
	if err != nil {
		writeError(w, http.StatusOK, msg.ID, codeInternal, "the tool list could not be encoded", nil)
		return "internal_error"
	}
	scope := protocol.CacheScopePublic
	if shared {
		scope = protocol.CacheScopePrivate
	}
	s.writeResultScoped(w, era, msg, result, scope)
	return outcomeOK
}

// cursor encodes the offset of a page of this app's list.
func (a *App) cursor(offset int) string {
	return cursorFor(a.hash, offset)
}

func cursorFor(hash string, offset int) string {
	return base64.RawURLEncoding.EncodeToString([]byte("v1:" + hash + ":" + strconv.Itoa(offset)))
}

// openCursor reads a cursor of this app's list.
func (a *App) openCursor(c string) (int, bool) {
	return openCursorFor(c, a.hash, len(a.listed))
}

func openCursorFor(c, hash string, total int) (int, bool) {
	raw, err := base64.RawURLEncoding.DecodeString(c)
	if err != nil {
		return 0, false
	}
	parts := strings.Split(string(raw), ":")
	if len(parts) != 3 || parts[0] != "v1" || parts[1] != hash {
		return 0, false
	}
	n, err := strconv.Atoi(parts[2])
	if err != nil || n <= 0 || n >= total {
		return 0, false
	}
	return n, true
}

// callTool runs one tool: place the arguments, call the vendor, shape the
// answer. An unknown tool or malformed params is a JSON-RPC error; arguments
// the tool cannot send, a refused or failed vendor call and a vendor error
// are isError results the model can read.
func (s *Server) callTool(ctx context.Context, w http.ResponseWriter, app *App, era protocol.Era, msg *message,
	cred *credential) callLog {
	var p struct {
		Name      string          `json:"name"`
		Arguments json.RawMessage `json:"arguments"`
	}
	var args map[string]json.RawMessage
	err := json.Unmarshal(msg.Params, &p)
	if err == nil && len(p.Arguments) > 0 {
		err = json.Unmarshal(p.Arguments, &args)
	}
	if err != nil || p.Name == "" {
		writeError(w, http.StatusOK, msg.ID, codeInvalidParams, "tools/call needs params.name and an arguments object", nil)
		return callLog{outcome: "invalid_params"}
	}
	if args == nil {
		args = map[string]json.RawMessage{}
	}
	if app.ID == "quickbooks" && args["realmId"] == nil && cred != nil {
		if realm := cred.header.Get("X-Agentcc-QuickBooks-RealmId"); realm != "" {
			args["realmId"] = json.RawMessage(strconv.Quote(realm))
		}
	}
	t := app.toolFor(p.Name, cred)
	if t == nil {
		writeError(w, http.StatusOK, msg.ID, codeInvalidParams, "unknown tool: "+truncate(p.Name, 128), nil)
		return callLog{outcome: "unknown_tool"}
	}
	lg := callLog{tool: t.Name, outcome: outcomeOK}
	var res *toolResult
	var req *request
	if duplicateMember(p.Arguments) {
		// A map keeps one of two same-named arguments; which one the
		// caller meant is not known, so neither is sent.
		err = schemaError(kwDuplicateKey, "")
	} else {
		req, err = t.buildRequest(args)
	}
	if err != nil {
		lg.outcome = outcomeArguments
		res = errorResult(fmt.Sprintf("%s was not called: %s", t.Name, err.Error()))
		var ae *argError
		if errors.As(err, &ae) && ae.keyword != "" {
			meta, _ := json.Marshal(argumentErrorMeta{Code: codeInvalidArguments, Keyword: ae.keyword, Path: ae.pointer})
			res.Meta = map[string]json.RawMessage{MetaArgumentError: meta}
		}
	} else {
		v := s.vendor.call(ctx, t, req, cred)
		lg.attempts, lg.vendorStatus = v.attempts, v.status
		switch {
		case v.outcome != "":
			// No usable answer (refused, unreachable, too large): still
			// attributed to the vendor and host the call was for.
			lg.outcome = v.outcome
			res = errorResult(cred.scrub(v.failure))
			res.Meta = map[string]json.RawMessage{}
			res.Meta[MetaVendor], _ = json.Marshal(attribution{Name: app.VendorName, Host: t.host, Status: v.status})
		default:
			res = app.vendorResult(t, v.status, v.header, v.body, cred)
			if res.IsError {
				lg.outcome = outcomeVendorError
			}
		}
	}
	result, encErr := json.Marshal(res)
	if encErr != nil {
		writeError(w, http.StatusOK, msg.ID, codeInternal, "the result could not be encoded", nil)
		lg.outcome = "internal_error"
		return lg
	}
	s.writeResult(w, era, msg, result)
	return lg
}

// duplicateMember reports an arguments object that names a member twice. Only
// the top level is read here; buildRequest's validator reads every deeper
// level.
func duplicateMember(raw json.RawMessage) bool {
	dec := json.NewDecoder(bytes.NewReader(raw))
	if tok, err := dec.Token(); err != nil || tok != json.Delim('{') {
		return false
	}
	seen := map[string]bool{}
	for dec.More() {
		tok, err := dec.Token()
		if err != nil {
			return false
		}
		name, _ := tok.(string)
		if seen[name] {
			return true
		}
		seen[name] = true
		var skip json.RawMessage
		if err := dec.Decode(&skip); err != nil {
			return false
		}
	}
	return false
}

package mcp

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"net/url"
	"regexp"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/mcp/contentpolicy"
	"github.com/futureagi/agentcc-gateway/internal/mcp/protocol"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
)

// writeJSONRPCResult writes a success response. On a 2026-07-28 request the
// result gets the gateway's envelope first (resultType, the gateway's
// serverInfo in _meta, and on lists, reads and discover ttlMs and
// cacheScope; protocol.Envelope).
func writeJSONRPCResult(w http.ResponseWriter, id json.RawMessage, result interface{}) {
	raw, err := toJSON(result)
	if err != nil || contentpolicy.Result(raw, 0) != nil {
		writeJSONRPCError(w, id, ErrCodeInternal, "content bounds refused result")
		return
	}
	if pw := asProtocolWriter(w); pw != nil {
		decorated, err := pw.decorate(result)
		if err != nil {
			writeJSONRPCError(w, id, ErrCodeInternal, "failed to marshal result")
			return
		}
		result = decorated
	}
	resp, err := NewResponse(id, result)
	if err != nil {
		writeJSONRPCError(w, id, ErrCodeInternal, "failed to marshal result")
		return
	}
	raw, err = json.Marshal(resp)
	if err != nil {
		writeJSONRPCError(w, id, ErrCodeInternal, "failed to marshal result")
		return
	}
	raw = append(raw, '\n')
	if contentpolicy.Envelope(raw, 0) != nil {
		writeJSONRPCError(w, id, ErrCodeInternal, "content bounds refused result")
		return
	}
	w.Header().Set("Content-Type", "application/json")
	_, _ = w.Write(raw)
}

// writeJSONRPCError writes an error response. An unknown method answers HTTP
// 404 on a 2026-07-28 request and 200 on a legacy one, where a 404 would read
// as a terminated session. The 404 is the 2026-07-28 transport's
// answer to an RPC method the server does not implement, which only
// writeMethodNotFound writes with -32601 here; a chain denial that reuses
// -32601 (an unknown tool, resource or prompt, until the virtual servers' -32602) is not
// one, and writeRPCDenial writes it with its own status.
func writeJSONRPCError(w http.ResponseWriter, id json.RawMessage, code int, message string) {
	resp := NewErrorResponse(id, code, message)
	w.Header().Set("Content-Type", "application/json")
	if pw := asProtocolWriter(w); pw != nil && pw.pr.era.Stateless && code == ErrCodeMethodNotFound {
		w.WriteHeader(http.StatusNotFound)
	}
	json.NewEncoder(w).Encode(resp)
}

// --- Chain answers ---

// writeToolCall answers a tools/call: its denial, or its result with the
// deprecation note today's tools carry and the call's response meta. The
// result is cc.Result, the one source every hook reads and rewrites (the
// upstream client fills it; a scanner's rewrite is what the client gets), passed through raw
// so structuredContent, resource links, embedded resources, annotations,
// _meta and unknown fields survive. The upstream's
// io.futureagi/* _meta keys are dropped (the namespace is the gateway's), and
// with a guard set the bytes about to be sent are what the guard passed
// (guardSentResult).
func (s *Server) writeToolCall(w http.ResponseWriter, cc *CallContext) {
	if d := cc.Decision; d != nil {
		writeToolCallDenial(w, cc, d)
		return
	}
	var typed any
	if cc.legacy.toolResult != nil {
		typed = cc.legacy.toolResult
	}
	result, err := upstreamResult(cc.Result, typed)
	if err != nil {
		writeJSONRPCError(w, cc.msg.ID, ErrCodeInternal, "failed to marshal result")
		return
	}
	if len(result) == 0 {
		writeJSONRPCError(w, cc.msg.ID, ErrCodeInternal, "tool call produced no result")
		return
	}
	result = redactErrorText(result, cc.IsError)
	if d := s.guardSentResult(cc, result); d != nil {
		cc.Decision = d // the call's record sees the block (its finalizer runs after this)
		writeToolCallDenial(w, cc, d)
		return
	}
	if note := s.deprecationNote(cc.Tool.ExposedName); note != "" {
		result = protocol.AppendTextContent(result, note)
	}

	slog.Info("mcp tool call",
		"tool", cc.Tool.ExposedName,
		"server", cc.Upstream.ServerID,
		"duration", cc.Timings.UpstreamEnded.Sub(cc.Timings.UpstreamStarted),
		"is_error", cc.IsError,
	)

	writeResultWithMeta(w, cc.msg.ID, result, cc.ResponseMeta)
}

// upstreamResult is the upstream's result as the client may see it: raw, or
// typed marshalled when a hook kept no bytes (typed nil: none), with every
// io.futureagi/* key of its _meta dropped (protocol.StripGatewayMeta). It is
// empty when there is neither.
func upstreamResult(raw json.RawMessage, typed any) (json.RawMessage, error) {
	if len(raw) == 0 && typed != nil {
		out, err := json.Marshal(typed)
		if err != nil {
			return nil, err
		}
		raw = out
	}
	if len(raw) == 0 {
		return nil, nil
	}
	if err := contentpolicy.Result(raw, 0); err != nil {
		return nil, err
	}
	return protocol.StripGatewayMeta(raw), nil
}

// redactErrorText scrubs credentials from a failed tool call's result
// (privacy.RedactCredentials, as an upstream JSON-RPC error's message is): an
// upstream reports its failure there, and that text often echoes the URL it
// called, a query key or userinfo credential included, in a content block's
// text or anywhere else (structuredContent, a resource link's uri, an
// embedded resource's uri or text, its own _meta, a case-variant key). Only a
// result with isError true (in its bytes, or as the typed decode read it) is
// touched, and in it every JSON string, member names included, is redacted as
// decoded text and spliced in place, except within the values of the
// gateway's own io.futureagi/* members of the result's _meta; every other
// byte stays as it is. A successful result is the tool's own output and is
// returned unchanged, as is anything that is not a JSON object.
func redactErrorText(result json.RawMessage, isError bool) json.RawMessage {
	var obj map[string]json.RawMessage
	if json.Unmarshal(result, &obj) != nil || obj == nil {
		return result
	}
	if !isError {
		if json.Unmarshal(obj["isError"], &isError) != nil || !isError {
			return result
		}
	}
	keep, ok := gatewayMetaSpans(result)
	if !ok {
		return result
	}
	return redactJSONStrings(result, keep)
}

// gatewayMetaSpans returns the byte ranges in the JSON object raw of the
// values of the io.futureagi/* members of its top-level _meta object (every
// duplicate of either). ok is false when raw does not decode as an object.
func gatewayMetaSpans(raw json.RawMessage) (spans [][2]int, ok bool) {
	dec := json.NewDecoder(bytes.NewReader(raw))
	if tok, err := dec.Token(); err != nil || tok != json.Delim('{') {
		return nil, false
	}
	for dec.More() {
		tok, err := dec.Token()
		if err != nil {
			return nil, false
		}
		var v json.RawMessage
		if err := dec.Decode(&v); err != nil {
			return nil, false
		}
		if name, _ := tok.(string); name != "_meta" {
			continue
		}
		base := int(dec.InputOffset()) - len(v)
		mdec := json.NewDecoder(bytes.NewReader(v))
		if t, err := mdec.Token(); err != nil || t != json.Delim('{') {
			continue
		}
		for mdec.More() {
			mt, err := mdec.Token()
			if err != nil {
				return nil, false
			}
			var mv json.RawMessage
			if err := mdec.Decode(&mv); err != nil {
				return nil, false
			}
			if name, _ := mt.(string); strings.HasPrefix(name, protocol.GatewayMetaPrefix) {
				end := base + int(mdec.InputOffset())
				spans = append(spans, [2]int{end - len(mv), end})
			}
		}
	}
	return spans, true
}

// redactJSONStrings returns the valid JSON raw with each string literal
// (member names included) that starts outside every keep range replaced by
// its redactErrorString redaction when that differs; every other byte stays
// as it is.
func redactJSONStrings(raw json.RawMessage, keep [][2]int) json.RawMessage {
	var out []byte
	last := 0
	for i := 0; i < len(raw); i++ {
		if raw[i] != '"' {
			continue
		}
		start, end := i, i+1
		for end < len(raw) && raw[end] != '"' {
			if raw[end] == '\\' {
				end++
			}
			end++
		}
		if end >= len(raw) {
			return raw
		}
		i = end
		if inSpans(start, keep) {
			continue
		}
		var text string
		if json.Unmarshal(raw[start:end+1], &text) != nil {
			continue
		}
		clean := redactErrorString(text)
		if clean == text {
			continue
		}
		enc, err := json.Marshal(clean)
		if err != nil {
			continue
		}
		out = append(append(out, raw[last:start]...), enc...)
		last = end + 1
	}
	if out == nil {
		return raw
	}
	return append(out, raw[last:]...)
}

// redactErrorString is one string of a failed tool call's result with its
// credentials removed. It is privacy.RedactCredentials, the shared rule,
// failing closed on what that rule does not read as a URL credential: a
// scheme-relative URL ("//user:pass@host/..."), a URL parameter (query,
// fragment or ";" matrix, also after a JSON-escaped "&") whose name says it
// holds a credential though the rule does not list it, and any of these, or
// anything the rule redacts, written %-encoded (once or more). A %-encoded
// run is decoded, redacted and encoded back when encoding gives its own bytes
// back, and replaced whole otherwise. Text that holds none of these is
// returned as is.
func redactErrorString(text string) string {
	return redactEncodedRuns(redactErrorBase(text))
}

// redactErrorBase is redactErrorString without the %-decoding.
func redactErrorBase(s string) string {
	s = privacy.RedactCredentials(s, scrubMarker)
	s = redactSchemeRelative(s)
	return redactSensitiveParams(s)
}

// errorRedacted replaces a credential redactErrorString finds, as the shared
// URL rule does.
const errorRedacted = "REDACTED"

// sensitiveParam is a URL parameter whose name says it holds a credential:
// its delimiter and name (group 1), and value (group 2), which runs to the
// next parameter, a quote, whitespace or a JSON escape other than "\/".
var sensitiveParam = regexp.MustCompile(`(?i)((?:[?&;#]|\\u0026)[A-Za-z0-9_.~-]*?(?:key|token|secret|passw|pwd|auth|sess|cred|jwt|cookie|signature)[A-Za-z0-9_.~-]*=)((?:[^&;#\s"'<>\\]|\\/|\\[^\\"u\s/])+)`)

// redactSensitiveParams replaces the value of every sensitiveParam in s that
// is not already a redaction.
func redactSensitiveParams(s string) string {
	idx := sensitiveParam.FindAllStringSubmatchIndex(s, -1)
	if idx == nil {
		return s
	}
	var out strings.Builder
	last := 0
	for _, m := range idx {
		value := s[m[4]:m[5]]
		if value == errorRedacted || value == scrubMarker("") {
			continue
		}
		out.WriteString(s[last:m[4]])
		out.WriteString(errorRedacted)
		last = m[5]
	}
	if last == 0 {
		return s
	}
	out.WriteString(s[last:])
	return out.String()
}

// relativeScheme is put before a scheme-relative URL so the shared rule reads
// it as a URL; maxRelativeURL bounds how much of it is read.
const (
	relativeScheme = "gwrel:"
	maxRelativeURL = 1024
)

// redactSchemeRelative redacts every scheme-relative URL in s ("//", either
// slash possibly JSON-escaped, not after a ":", a slash or a backslash) as the
// shared rule redacts the same URL with a scheme.
func redactSchemeRelative(s string) string {
	if !strings.Contains(s, "/") && !strings.Contains(s, `\u`) && !strings.Contains(s, `\U`) {
		return s
	}
	for i := 0; i < len(s); i++ {
		n := slashPairLen(s, i)
		if n == 0 {
			continue
		}
		if i > 0 && (s[i-1] == ':' || s[i-1] == '/' || s[i-1] == '\\') {
			i += n - 1
			continue
		}
		end := i + n
		for end < len(s) && end-i < maxRelativeURL && !isRelativeURLEnd(s[end]) {
			end++
		}
		seg := relativeScheme + s[i:end]
		if r := privacy.RedactCredentials(seg, scrubMarker); r != seg {
			if strings.HasPrefix(r, relativeScheme) {
				r = r[len(relativeScheme):]
			} else {
				r = errorRedacted
			}
			s = s[:i] + r + s[end:]
			n = min(n, len(r))
		}
		i += n - 1
	}
	return s
}

// slashPairLen is the length of the two slashes at s[i:] (each "/", or
// JSON-escaped as "\/" or "/" behind any number of backslashes), or 0.
func slashPairLen(s string, i int) int {
	a := slashLen(s, i)
	if a == 0 {
		return 0
	}
	b := slashLen(s, i+a)
	if b == 0 {
		return 0
	}
	return a + b
}

// slashLen is the length of the one slash at s[i:] (as slashPairLen reads
// one), or 0.
func slashLen(s string, i int) int {
	j := i
	for j < len(s) && s[j] == '\\' {
		j++
	}
	if j < len(s) && s[j] == '/' {
		return j + 1 - i
	}
	if j > i && j+5 <= len(s) && strings.EqualFold(s[j:j+5], "u002f") {
		return j + 5 - i
	}
	return 0
}

// isRelativeURLEnd reports whether b ends a scheme-relative URL.
func isRelativeURLEnd(b byte) bool {
	return b <= ' ' || b == '"' || b == '\'' || b == '<' || b == '>' || b == '`'
}

// maxPercentDepth bounds how many times a %-encoded run is decoded.
const maxPercentDepth = 4

// redactEncodedRuns redacts every run of s holding a "%" whose decoding, at
// some depth, redactErrorBase changes (redactEncodedRun): first the runs of
// bytes url.QueryEscape writes, so such a run is encoded back in place, then
// the wider runs up to whitespace, a quote or a backslash, so one only
// partly encoded fails closed.
func redactEncodedRuns(s string) string {
	if !strings.Contains(s, "%") {
		return s
	}
	return redactRuns(redactRuns(s, isNotQueryEscaped), isRunEnd)
}

// redactRuns is redactEncodedRuns over the runs of s that end at a byte
// isEnd reports.
func redactRuns(s string, isEnd func(byte) bool) string {
	var out strings.Builder
	last := 0
	for i := 0; i < len(s); {
		if isEnd(s[i]) {
			i++
			continue
		}
		j := i
		for j < len(s) && !isEnd(s[j]) {
			j++
		}
		run := s[i:j]
		if strings.Contains(run, "%") {
			if r := redactEncodedRun(run); r != run {
				out.WriteString(s[last:i])
				out.WriteString(r)
				last = j
			}
		}
		i = j
	}
	if last == 0 {
		return s
	}
	out.WriteString(s[last:])
	return out.String()
}

// isRunEnd reports whether b ends a %-encoded run.
func isRunEnd(b byte) bool { return isRelativeURLEnd(b) || b == '\\' }

// isNotQueryEscaped reports whether url.QueryEscape never writes b.
func isNotQueryEscaped(b byte) bool {
	return !('0' <= b && b <= '9' || 'a' <= b && b <= 'z' || 'A' <= b && b <= 'Z' ||
		b == '-' || b == '_' || b == '.' || b == '~' || b == '%' || b == '+')
}

// redactEncodedRun is run with its %-encoded credentials removed: encoded
// back (url.QueryEscape) from the redaction of the deepest decoding that
// carries one when encoding that decoding gives the run's own bytes back and
// the result carries none at any depth, else replaced whole.
func redactEncodedRun(run string) string {
	levels := percentLevels(run)
	j := leakLevel(levels)
	if j < 0 {
		return run
	}
	check, enc := levels[j], redactErrorBase(levels[j])
	for k := 0; k < j; k++ {
		check, enc = url.QueryEscape(check), url.QueryEscape(enc)
	}
	if check == run && leakLevel(percentLevels(enc)) < 0 {
		return enc
	}
	return errorRedacted
}

// percentLevels is run followed by its successive %-decodings
// (percentDecode), while they change it, at most maxPercentDepth of them.
func percentLevels(run string) []string {
	levels := []string{run}
	for d := run; len(levels) <= maxPercentDepth; {
		n := percentDecode(d)
		if n == d {
			break
		}
		levels = append(levels, n)
		d = n
	}
	return levels
}

// leakLevel is the index of the deepest decoding in levels (past the run
// itself) that redactErrorBase changes, or -1.
func leakLevel(levels []string) int {
	for j := len(levels) - 1; j >= 1; j-- {
		if redactErrorBase(levels[j]) != levels[j] {
			return j
		}
	}
	return -1
}

// percentDecode decodes every valid %XX escape of s and keeps every other
// byte ("+" and a bad escape included) as it is.
func percentDecode(s string) string {
	if !strings.Contains(s, "%") {
		return s
	}
	var b strings.Builder
	for i := 0; i < len(s); i++ {
		if s[i] == '%' && i+2 < len(s) && isHex(s[i+1]) && isHex(s[i+2]) {
			b.WriteByte(unhex(s[i+1])<<4 | unhex(s[i+2]))
			i += 2
			continue
		}
		b.WriteByte(s[i])
	}
	return b.String()
}

func isHex(c byte) bool {
	return '0' <= c && c <= '9' || 'a' <= c && c <= 'f' || 'A' <= c && c <= 'F'
}

func unhex(c byte) byte {
	switch {
	case c <= '9':
		return c - '0'
	case c <= 'F':
		return c - 'A' + 10
	}
	return c - 'a' + 10
}

// inSpans reports whether offset at lies in one of spans.
func inSpans(at int, spans [][2]int) bool {
	for _, s := range spans {
		if at >= s[0] && at < s[1] {
			return true
		}
	}
	return false
}

// guardSentResult runs the server's guard (SetGuard) over the bytes the
// client is about to receive: every string in them, member names and every
// duplicate included, each as one text part (protocol.Strings). The default
// scanner (hook_scan_args.go) checks only the typed decode's text
// parts, so without this the client could get text the guard never saw: in
// structuredContent, an embedded resource, a resource link, or a key whose
// case-variant duplicate the typed decode kept instead. It repeats the
// guard's pure post-check and is redundant once the scanner reads cc.Result
// itself. Bytes that are not JSON are refused.
//
// Billing: a block here is not a step-18 block. It runs in the writer, after
// the whole chain, so step 19 (settleCredits, settleBudget) has already
// settled the call as a success, and the call is charged. A step-18 denial
// (scanResult) skips settlement, which is not an always step, and the
// reserve finalizer voids the hold. The settle hooks are no-ops at this PIN,
// so nobody is charged today; this guard must land before MCP billing and the
// tool budgets fill settlement, or settlement must not run on a result this guard refuses.
func (s *Server) guardSentResult(cc *CallContext, result json.RawMessage) *Denial {
	if !s.guardsResults(cc) {
		return nil
	}
	strs, err := protocol.Strings(result)
	reason := "the result is not JSON"
	if err == nil {
		view := &ToolCallResult{Content: make([]ContentPart, len(strs)), IsError: cc.IsError, Raw: result}
		for i, str := range strs {
			view.Content[i] = ContentPart{Type: "text", Text: str}
		}
		if d := s.checkOrgGuardPost(cc, view); d != nil {
			d.Layer = denialLayerPolicy
			return d
		}
		if s.guard == nil {
			return nil
		}
		if reason = cc.guardPost(s.guard, view); reason == "" {
			return nil
		}
	} else {
		cc.Guardrail.add(GuardVerdict{Checked: []string{CheckValidateOutputs}, Blocked: CheckValidateOutputs})
	}
	slog.Warn("mcp tool call blocked (post, sent result)",
		"tool", cc.Tool.ExposedName,
		"server", cc.Upstream.ServerID,
		"reason", reason,
	)
	d := rpcDenial(ErrCodeInvalidRequest, "tool_result_blocked", "guardrail: "+reason)
	d.Layer = denialLayerPolicy // the chain's layer attribution has already run
	return d
}

// guardsResults reports whether the server's guard, or the one of cc's organization,
// reads the results of tools.
func (s *Server) guardsResults(cc *CallContext) bool {
	og := orgGuardrails(cc)
	return s.guard != nil || (og != nil && og.ValidateOutputs && s.orgGuardFactory != nil)
}

// deprecationNote is the text a deprecated tool's result carries, or "".
func (s *Server) deprecationNote(tool string) string {
	vi, ok := s.registry.GetToolVersion(tool)
	if !ok || !vi.Deprecated {
		return ""
	}
	warning := fmt.Sprintf("DEPRECATED: tool %q is deprecated", tool)
	if vi.DeprecationMessage != "" {
		warning = fmt.Sprintf("DEPRECATED: %s", vi.DeprecationMessage)
	}
	if vi.ReplacedBy != "" {
		warning += fmt.Sprintf(". Use %q instead", vi.ReplacedBy)
	}
	return warning
}

// writeToolCallDenial answers a refused tools/call: in band as an isError
// result, or as the protocol-level error the denial names.
func writeToolCallDenial(w http.ResponseWriter, cc *CallContext, d *Denial) {
	if !d.InBand() {
		writeRPCDenial(w, cc.msg.ID, d)
		return
	}
	res, err := inBandDenialResult(d, cc.ResponseMeta)
	if err != nil {
		writeJSONRPCError(w, cc.msg.ID, ErrCodeInternal, "failed to marshal denial")
		return
	}
	writeJSONRPCResult(w, cc.msg.ID, res)
}

// writeDenialRPC answers a refused list or read: always a JSON-RPC error. A
// denial without a JSON-RPC code is -32600, with its error object as data.
func writeDenialRPC(w http.ResponseWriter, cc *CallContext) {
	d := *cc.Decision
	if d.RPCCode == 0 {
		obj, err := json.Marshal(d.Object())
		if err != nil {
			writeJSONRPCError(w, cc.msg.ID, ErrCodeInternal, "failed to marshal denial")
			return
		}
		d.RPCCode, d.Message, d.Data = ErrCodeInvalidRequest, d.Error(), obj
	}
	writeRPCDenial(w, cc.msg.ID, &d)
}

// writeRPCDenial writes a protocol-level denial: its JSON-RPC error, with the
// status, headers and data it sets (none: today's plain error, HTTP 200). It
// never takes writeJSONRPCError's unknown-method 404: the method was served,
// and the chain refused the call.
func writeRPCDenial(w http.ResponseWriter, id json.RawMessage, d *Denial) {
	for k, vs := range d.Header {
		for _, v := range vs {
			w.Header().Add(k, v)
		}
	}
	resp := NewErrorResponse(id, d.RPCCode, d.Message)
	resp.Error.Data = d.Data
	w.Header().Set("Content-Type", "application/json")
	if d.HTTPStatus != 0 {
		w.WriteHeader(d.HTTPStatus)
	}
	json.NewEncoder(w).Encode(resp)
}

// writeResultWithMeta writes result with meta merged into its _meta object.
// With no meta it is exactly writeJSONRPCResult.
func writeResultWithMeta(w http.ResponseWriter, id json.RawMessage, result any, meta map[string]json.RawMessage) {
	if len(meta) == 0 {
		writeJSONRPCResult(w, id, result)
		return
	}
	merged, err := mergeMeta(result, meta)
	if err != nil {
		writeJSONRPCError(w, id, ErrCodeInternal, "failed to marshal result")
		return
	}
	writeJSONRPCResult(w, id, merged)
}

// mergeMeta returns result as a JSON object whose _meta holds its own entries
// and meta's; meta wins on a shared key.
func mergeMeta(result any, meta map[string]json.RawMessage) (json.RawMessage, error) {
	raw, err := toJSON(result)
	if err != nil {
		return nil, err
	}
	if err := contentpolicy.Result(raw, 0); err != nil {
		return nil, err
	}
	var obj map[string]json.RawMessage
	if err := json.Unmarshal(raw, &obj); err != nil {
		return nil, err
	}
	if obj == nil {
		obj = map[string]json.RawMessage{}
	}
	existing := map[string]json.RawMessage{}
	if m, ok := obj["_meta"]; ok {
		if err := json.Unmarshal(m, &existing); err != nil || existing == nil {
			existing = map[string]json.RawMessage{}
		}
	}
	for k, v := range meta {
		existing[k] = v
	}
	m, err := json.Marshal(existing)
	if err != nil {
		return nil, err
	}
	obj["_meta"] = m
	return json.Marshal(obj)
}

// toJSON returns v as raw JSON: a json.RawMessage as it is, anything else
// marshalled.
func toJSON(v any) (json.RawMessage, error) {
	if raw, ok := v.(json.RawMessage); ok {
		return raw, nil
	}
	return json.Marshal(v)
}

// --- Lists: raw definitions, sealed cursors, cache scope ---

func (s *Server) writeToolsList(w http.ResponseWriter, cc *CallContext) {
	page, next, ok := listPage(s, w, cc, cc.ToolList, func(t Tool) string { return t.Name })
	if !ok {
		return
	}
	items := make([]json.RawMessage, len(page))
	for i, t := range page {
		items[i] = definition(t.Raw, t, t.Name, t.GatewayMeta)
	}
	writeResultWithMeta(w, cc.msg.ID, listResult("tools", items, next), cc.ResponseMeta)
}

func (s *Server) writeResourcesList(w http.ResponseWriter, cc *CallContext) {
	page, next, ok := listPage(s, w, cc, cc.ResourceList, func(r Resource) string { return r.URI })
	if !ok {
		return
	}
	items := make([]json.RawMessage, len(page))
	for i, r := range page {
		items[i] = definition(r.Raw, r, "", r.GatewayMeta)
	}
	writeResultWithMeta(w, cc.msg.ID, listResult("resources", items, next), cc.ResponseMeta)
}

func (s *Server) writePromptsList(w http.ResponseWriter, cc *CallContext) {
	page, next, ok := listPage(s, w, cc, cc.PromptList, func(p Prompt) string { return p.Name })
	if !ok {
		return
	}
	items := make([]json.RawMessage, len(page))
	for i, p := range page {
		items[i] = definition(p.Raw, p, p.Name, p.GatewayMeta)
	}
	writeResultWithMeta(w, cc.msg.ID, listResult("prompts", items, next), cc.ResponseMeta)
}

// definition is one list item: the upstream's raw definition, or the typed
// value when no raw bytes were kept, with only the gateway-owned fields
// edited (protocol.EditDefinition): the exposed name, and _meta's
// io.futureagi/* keys, which are the gateway's own (gateway) and never the
// upstream's.
func definition(raw json.RawMessage, typed any, name string, gateway map[string]json.RawMessage) json.RawMessage {
	if len(raw) == 0 {
		out, err := json.Marshal(typed)
		if err != nil {
			return json.RawMessage("null")
		}
		raw = out
	}
	// Keep refused bytes intact so the final writer refuses instead of
	// authorizing a decoder-collapsed replacement. No bytes are written here.
	if contentpolicy.Object(raw, 0) != nil {
		return raw
	}
	return protocol.EditDefinition(raw, name, gateway)
}

// listResult is a list answer: the items under key, and nextCursor when the
// merged list goes on.
func listResult(key string, items []json.RawMessage, next string) map[string]any {
	res := map[string]any{key: items}
	if next != "" {
		res["nextCursor"] = next
	}
	return res
}

// listPage returns the page of a merged list a list request asks for, and
// the sealed cursor of the next page. A list longer than one
// page is ordered by key, so its pages hold together; a single page keeps the
// order the list hooks gave it. A cursor that does not open (altered,
// expired, or sealed for another caller or method) is -32602; ok is false
// once that answer is written. It also fixes the answer's cache scope.
func listPage[T any](s *Server, w http.ResponseWriter, cc *CallContext, items []T, key func(T) string) (page []T, next string, ok bool) {
	setCacheScope(w, s.cacheScope(cc))
	set := s.protocolSettings()
	binding := cursorBinding(cc)
	offset := 0
	if token := requestCursor(cc.msg); token != "" {
		if set.Cursors == nil {
			writeJSONRPCError(w, cc.msg.ID, ErrCodeInvalidParams, "invalid cursor")
			return nil, "", false
		}
		c, err := protocol.OpenCursor(set.Cursors, token, cc.Method, binding)
		if err != nil {
			writeJSONRPCError(w, cc.msg.ID, ErrCodeInvalidParams, "invalid cursor")
			return nil, "", false
		}
		offset = c.Offset
	}
	size := set.PageSize
	if set.Cursors == nil {
		size = 0 // no codec, no cursors: one page
	}
	if offset > 0 || (size > 0 && len(items) > size) {
		items = append([]T(nil), items...)
		sort.SliceStable(items, func(i, j int) bool { return key(items[i]) < key(items[j]) })
	}
	offset = min(offset, len(items))
	end, more := protocol.Page(len(items), offset, size)
	if more {
		token, err := protocol.SealCursor(set.Cursors, protocol.Cursor{Method: cc.Method, Offset: end, Binding: binding})
		if err != nil {
			writeJSONRPCError(w, cc.msg.ID, ErrCodeInternal, "failed to seal cursor")
			return nil, "", false
		}
		next = token
	}
	return items[offset:end], next, true
}

// requestCursor is a list request's params.cursor, or "".
func requestCursor(msg *Message) string {
	var p struct {
		Cursor string `json:"cursor"`
	}
	if msg == nil || len(msg.Params) == 0 || json.Unmarshal(msg.Params, &p) != nil {
		return ""
	}
	return p.Cursor
}

// cursorBinding names who may continue a listing: the principal and the
// virtual server, hashed.
func cursorBinding(cc *CallContext) string {
	p := cc.Principal
	return protocol.Binding(string(p.Kind), p.KeyID, p.OrgID, p.UserID, p.ClientID, cc.VirtualServer)
}

// cacheScope is a list or read answer's cache scope: public only on a gateway
// without per-key auth, for a request with no principal, tenant, virtual
// server or key tool list, where nothing can vary by caller; private
// whenever an access rule may filter.
func (s *Server) cacheScope(cc *CallContext) string {
	p := cc.Principal
	ctx := cc.Context()
	filtered := s.keyAuth != nil || p.Kind != "" || p.KeyID != "" || p.OrgID != "" || p.UserID != "" ||
		cc.OrgConfig != nil || cc.VirtualServer != "" ||
		ctx.Value(ctxKeyAllowedTools) != nil || ctx.Value(ctxKeyDeniedTools) != nil
	if filtered {
		return protocol.CacheScopePrivate
	}
	return protocol.CacheScopePublic
}

// --- Reads ---

// writeReadResource and writeGetPrompt pass the upstream's result through raw
// (cc.Result), as tools/call does; the typed result answers only for a hook
// that kept no bytes.
func (s *Server) writeReadResource(w http.ResponseWriter, cc *CallContext) {
	setCacheScope(w, s.cacheScope(cc))
	var typed any
	if cc.legacy.readResult != nil {
		typed = cc.legacy.readResult
	}
	writeRawResult(w, cc, typed)
}

func (s *Server) writeGetPrompt(w http.ResponseWriter, cc *CallContext) {
	var typed any
	if cc.legacy.promptResult != nil {
		typed = cc.legacy.promptResult
	}
	writeRawResult(w, cc, typed)
}

// writeRawResult passes an upstream result through (upstreamResult), with
// the call's response meta merged into its _meta.
func writeRawResult(w http.ResponseWriter, cc *CallContext, typed any) {
	result, err := upstreamResult(cc.Result, typed)
	if err != nil {
		writeJSONRPCError(w, cc.msg.ID, ErrCodeInternal, "failed to marshal result")
		return
	}
	if len(result) == 0 {
		writeJSONRPCError(w, cc.msg.ID, ErrCodeInternal, cc.Method+" produced no result")
		return
	}
	writeResultWithMeta(w, cc.msg.ID, result, cc.ResponseMeta)
}

// --- The response writer of one POST ---

// GatewayServerName is the serverInfo name the gateway answers 2026-07-28
// results and server/discover with.
const GatewayServerName = "Future AGI gateway"

// streamableMethods are the methods whose answer may arrive as an SSE stream:
// the ones that call an upstream and can run long or report progress.
var streamableMethods = map[string]bool{
	MethodToolsCall:     true,
	MethodResourcesRead: true,
	MethodPromptsGet:    true,
}

// protocolWriter is the http.ResponseWriter the method handlers of one POST
// write through (HandlePost). It applies the request's era to what they
// write (the 2026 envelope, the unknown-method status), and when the client
// accepts SSE it turns a call that runs past StreamAfter, or that has a
// notification to relay, into a per-request SSE stream: the writer with
// keep-alives, the call's own answer as the last event, and a client that
// goes away cancels the call.
type protocolWriter struct {
	w          http.ResponseWriter
	r          *http.Request
	pr         *postRequest
	serverInfo json.RawMessage
	cancel     context.CancelFunc

	// hdr is the header the handlers set; it reaches w when they write, so
	// the stream switch never races a handler on w's header map.
	hdr http.Header
	// cacheScope is the answer's cache scope, set by the list and read
	// writers, which see the call (setCacheScope).
	cacheScope string

	mu                sync.Mutex
	wroteHeader       bool
	mayStream         bool
	sse               *SSEWriter // non-nil once the response is a stream
	pending           []byte     // the handler's answer, written after streaming began
	timer             *time.Timer
	origWriteDeadline time.Time
	noWriteTimeout    bool
	writeDeadline     time.Time
	deadlineModified  bool
}

// mcpWriteGrace is how long after a call's upstream deadline a plain-JSON MCP
// POST response still has to flush its answer to the client. Var so unit tests
// can shorten it deterministically.
var mcpWriteGrace = 15 * time.Second

// extendWriteDeadline pushes the connection's HTTP write deadline past
// deadline + mcpWriteGrace while the response is still plain JSON. SSE
// responses refresh their own write deadline on every event and keep-alive.
func serverWriteTimeout(r *http.Request) (time.Duration, bool) {
	if r == nil {
		return 0, false
	}
	srv, ok := r.Context().Value(http.ServerContextKey).(*http.Server)
	if !ok || srv == nil {
		return 0, false
	}
	return srv.WriteTimeout, true
}

func (pw *protocolWriter) extendWriteDeadline(deadline time.Time) {
	pw.mu.Lock()
	defer pw.mu.Unlock()
	if pw.sse != nil || pw.wroteHeader || pw.noWriteTimeout {
		return
	}
	target := deadline.Add(mcpWriteGrace)
	if !target.After(pw.writeDeadline) {
		return
	}
	pw.writeDeadline = target
	pw.deadlineModified = true
	_ = http.NewResponseController(pw.w).SetWriteDeadline(target)
}

// extendPostWriteDeadline advances the POST response's HTTP write deadline
// past deadline + mcpWriteGrace for plain-JSON callers.
func extendPostWriteDeadline(ctx context.Context, deadline time.Time) {
	if pr := postRequestOf(ctx); pr != nil && pr.writer != nil {
		pr.writer.extendWriteDeadline(deadline)
	}
}

func newProtocolWriter(w http.ResponseWriter, r *http.Request, pr *postRequest, info Implementation, cancel context.CancelFunc) *protocolWriter {
	pw := &protocolWriter{w: w, r: r, pr: pr, cancel: cancel, hdr: http.Header{}}
	if d, known := serverWriteTimeout(r); known {
		if d <= 0 {
			pw.noWriteTimeout = true
		} else {
			pw.origWriteDeadline = time.Now().Add(d)
			pw.writeDeadline = pw.origWriteDeadline
		}
	}
	pw.serverInfo, _ = json.Marshal(Implementation{Name: GatewayServerName, Version: info.Version})
	pw.mayStream = protocol.AcceptsSSE(r.Header) && streamableMethods[pr.method]
	pr.writer = pw
	if pw.mayStream {
		pw.timer = time.AfterFunc(pr.settings.StreamAfter, pw.startStream)
	}
	return pw
}

// asProtocolWriter returns w as the POST's protocol writer, or nil.
func asProtocolWriter(w http.ResponseWriter) *protocolWriter {
	if held, ok := w.(*heldReply); ok {
		w = held.ResponseWriter
	}
	pw, _ := w.(*protocolWriter)
	return pw
}

// heldReply keeps the status and the body of a handler that writes its reply once. It has
// no Flush: a handler that streams must not run in it.
type heldReply struct {
	http.ResponseWriter
	status int
	body   bytes.Buffer
}

func (h *heldReply) WriteHeader(code int) {
	if h.status == 0 {
		h.status = code
	}
}

func (h *heldReply) Write(b []byte) (int, error) { return h.body.Write(b) }

// replyInTurn runs write, which makes the reply to cc from size bytes of an answer, in
// the turn of the request. The client gets the reply after the turn.
func replyInTurn(w http.ResponseWriter, cc *CallContext, size int, write func(http.ResponseWriter)) {
	held := &heldReply{ResponseWriter: w}
	answer.InTurn(cc.Context(), size, func() { write(held) })
	answer.Sent(cc.Context())
	if held.status != 0 {
		w.WriteHeader(held.status)
	}
	if held.body.Len() > 0 {
		_, _ = w.Write(held.body.Bytes())
	}
}

// setCacheScope fixes the cache scope of the answer w is about to write.
func setCacheScope(w http.ResponseWriter, scope string) {
	if pw := asProtocolWriter(w); pw != nil {
		pw.cacheScope = scope
	}
}

// decorate applies the 2026-07-28 envelope to a result. A legacy result is
// returned unchanged, except that one passed through raw from an upstream
// loses a 2026-07-28 upstream's envelope (protocol.StripEnvelope): the gateway's own legacy results carry none.
func (pw *protocolWriter) decorate(result any) (any, error) {
	if !pw.pr.era.Stateless {
		if raw, ok := result.(json.RawMessage); ok {
			return protocol.StripEnvelope(raw), nil
		}
		return result, nil
	}
	raw, err := toJSON(result)
	if err != nil {
		return nil, err
	}
	env := protocol.Envelope{
		ServerInfo:  pw.serverInfo,
		Cacheable:   protocol.Cacheable(pw.pr.method),
		TTL:         pw.pr.settings.ListTTL,
		UpstreamTTL: pw.pr.method == MethodResourcesRead,
		CacheScope:  pw.cacheScope,
	}
	return env.Decorate(raw), nil
}

func (pw *protocolWriter) Header() http.Header { return pw.hdr }

func (pw *protocolWriter) WriteHeader(code int) {
	pw.mu.Lock()
	defer pw.mu.Unlock()
	if pw.sse != nil || pw.wroteHeader {
		return
	}
	pw.writeHeaderLocked(code)
}

func (pw *protocolWriter) Write(b []byte) (int, error) {
	pw.mu.Lock()
	defer pw.mu.Unlock()
	if pw.sse != nil {
		pw.pending = append(pw.pending, b...)
		return len(b), nil
	}
	if !pw.wroteHeader {
		pw.writeHeaderLocked(http.StatusOK)
	}
	return pw.w.Write(b)
}

// Flush sends what was written so far (http.Flusher), so a handler can
// stream through the writer itself.
func (pw *protocolWriter) Flush() {
	pw.mu.Lock()
	defer pw.mu.Unlock()
	if pw.sse != nil {
		return
	}
	if !pw.wroteHeader {
		pw.writeHeaderLocked(http.StatusOK)
	}
	_ = http.NewResponseController(pw.w).Flush()
}

// Unwrap gives http.ResponseController the underlying writer.
func (pw *protocolWriter) Unwrap() http.ResponseWriter { return pw.w }

// writeHeaderLocked sends the handlers' header and the status: from here on
// the answer is plain JSON. The caller holds mu.
func (pw *protocolWriter) writeHeaderLocked(code int) {
	pw.stopTimerLocked()
	pw.mayStream = false
	if pw.deadlineModified {
		// Upstream work is done; tighten to a bounded grace window without
		// shrinking below any remaining original server.write_timeout.
		target := time.Now().Add(mcpWriteGrace)
		if pw.origWriteDeadline.After(target) {
			target = pw.origWriteDeadline
		}
		_ = http.NewResponseController(pw.w).SetWriteDeadline(target)
	}
	dst := pw.w.Header()
	for k, vs := range pw.hdr {
		dst[k] = vs
	}
	pw.w.WriteHeader(code)
	pw.wroteHeader = true
}

func (pw *protocolWriter) stopTimerLocked() {
	if pw.timer != nil {
		pw.timer.Stop()
	}
}

// startStream turns the answer into an SSE stream, unless something was
// written already or the call cannot stream.
func (pw *protocolWriter) startStream() {
	pw.mu.Lock()
	defer pw.mu.Unlock()
	pw.startStreamLocked()
}

// startStreamLocked reports whether the answer is now a stream. The caller
// holds mu.
func (pw *protocolWriter) startStreamLocked() bool {
	if pw.sse != nil {
		return true
	}
	if pw.wroteHeader || !pw.mayStream {
		return false
	}
	sse, err := NewSSEWriter(pw.w, pw.r, pw.pr.settings.KeepAlive)
	if err != nil {
		pw.mayStream = false
		return false
	}
	pw.sse, pw.wroteHeader = sse, true
	// Closing the stream cancels the call (2026-07-28 transport: a closed
	// response stream is a cancellation).
	go func() {
		<-sse.Done()
		pw.cancel()
	}()
	return true
}

// relay sends one notification on the call's stream, starting the stream
// first. It reports whether the notification went out.
func (pw *protocolWriter) canStream() bool {
	pw.mu.Lock()
	defer pw.mu.Unlock()
	return pw.sse != nil || (pw.mayStream && !pw.wroteHeader)
}

func canRelayNotification(ctx context.Context) bool {
	pr := postRequestOf(ctx)
	return pr != nil && pr.writer != nil && pr.writer.canStream()
}

func (pw *protocolWriter) relay(n json.RawMessage) bool {
	pw.mu.Lock()
	if !pw.startStreamLocked() {
		pw.mu.Unlock()
		return false
	}
	sse := pw.sse
	pw.mu.Unlock()
	return sse.Event("", "", n) == nil
}

// finish ends the answer once the handler returned: a stream gets the
// handler's answer as its last event and is closed; an answer nothing was
// written for gets the handlers' header with 200, as net/http would.
func (pw *protocolWriter) finish() {
	pw.mu.Lock()
	pw.stopTimerLocked()
	pw.mayStream = false
	sse, pending, deadlineModified := pw.sse, pw.pending, pw.deadlineModified
	if sse == nil && !pw.wroteHeader {
		pw.writeHeaderLocked(http.StatusOK)
	}
	pw.mu.Unlock()
	if sse == nil {
		if deadlineModified {
			rc := http.NewResponseController(pw.w)
			_ = rc.Flush()
			_ = rc.SetWriteDeadline(time.Time{})
		}
		return
	}
	if len(pending) > 0 {
		var event string
		answer.InTurn(pw.r.Context(), len(pending), func() { event = eventText("", "", bytes.TrimRight(pending, "\n")) })
		_ = sse.write(event)
	}
	sse.Close()
}

// relayNotification sends an upstream notification that belongs to one call
// (progress, a log message) to that call's client, on the call's response
// stream, when the client accepts SSE. ctx is the call's context
// (CallContext.Context). A log message on a 2026-07-28 request goes out only
// when the request's _meta named a logLevel, and only at or above it; on a
// legacy request log messages follow logging/setLevel, which the gateway does
// not serve, so they stay dropped. It reports whether the notification went
// out. The upstream client calls it.
func relayNotification(ctx context.Context, n *Message) bool {
	pr := postRequestOf(ctx)
	if pr == nil || pr.writer == nil || n == nil {
		return false
	}
	raw, err := json.Marshal(n)
	if err != nil {
		return false
	}
	if n.Method == MethodLogMessage && (!pr.era.Stateless || !protocol.RelayLog(pr.era.Meta.LogLevel, raw)) {
		return false
	}
	return pr.writer.relay(raw)
}

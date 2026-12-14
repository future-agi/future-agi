package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"strings"
	"strconv"

	"github.com/futureagi/agentcc-gateway/internal/genaifmt"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

// How a GenAI stream (streamGenerateContent, native or translated) that
// stopped before its upstream finished it ends. By then the stream has
// answered 200 and its status cannot change, so an error chunk is the only
// signal the client gets: the Google GenAI SDK raises on a chunk that is an
// error object (genaifmt.StreamErrorEvent). Without one, a stream cut at its
// deadline, or by its upstream, ends like a finished one, only shorter.

// genaiStreamEndError is the error a GenAI stream that stopped early for the
// reason err gives is reported and recorded with. callCtx is the context its
// upstream call ran on: a deadline that ended it is the gateway timeout's
// (streamCutError). It is nil when the client left: nobody is reading, and
// the request is the client's cancellation, not a failure.
func genaiStreamEndError(ctx, callCtx context.Context, rc *models.RequestContext, err error) *models.APIError {
	if errors.Is(ctx.Err(), context.Canceled) {
		return nil
	}
	if cut := streamCutError(callCtx, rc); cut != nil {
		return cut
	}
	if ctx.Err() != nil {
		return models.ErrGatewayTimeout("request timed out before the stream finished")
	}
	var apiErr *models.APIError
	if errors.As(err, &apiErr) {
		return apiErr
	}
	if err == nil {
		err = io.ErrUnexpectedEOF
	}
	return common.ReadError(err, 0, "stream read")
}

// genaiClosedStreamError says whether a translated GenAI stream whose
// channels have all closed really finished. When it did not, apiErr is what
// to report (nil when the client is the one that left).
//
// A closed channel alone cannot tell. A provider that failed sends its error
// and closes errs before it closes chunks, so the error is already waiting;
// but once ctx is done a provider (and the translator) sends nothing, so the
// context is the only evidence of a deadline. A select that reads them all
// would otherwise end a failed or timed-out stream as a finished one
// whenever a closed channel won.
func genaiClosedStreamError(ctx, callCtx context.Context, rc *models.RequestContext, errCh <-chan error) (apiErr *models.APIError, finished bool) {
	if pending := genaiPendingStreamError(errCh); pending != nil {
		return genaiStreamEndError(ctx, callCtx, rc, pending), false
	}
	if ctx.Err() != nil || streamCutError(callCtx, rc) != nil {
		return genaiStreamEndError(ctx, callCtx, rc, ctx.Err()), false
	}
	return nil, true
}

// genaiPendingStreamError is the error waiting on a provider's error
// channel, or nil when there is none. It never blocks.
func genaiPendingStreamError(errCh <-chan error) error {
	select {
	case err, ok := <-errCh:
		if !ok {
			return nil
		}
		return err
	default:
		return nil
	}
}

// genaiUpstreamStreamError is the failure a GenAI stream event reports, or
// nil. A GenAI stream has no error event: a failing upstream, or the
// translator, sends an error object in place of a chunk. The client gets the
// chunk as it was sent; this is what records the request as the failure it
// was rather than as a success. The error's message has secrets, the
// request's own provider credentials, removed exactly before the credential
// patterns run: a held stream's settling can send this error to the client.
func genaiUpstreamStreamError(raw []byte, secrets ...string) *models.APIError {
	if !bytes.Contains(raw, []byte(`"error"`)) {
		return nil
	}
	ev, _ := streaming.NewEventReader(bytes.NewReader(raw)).Next()
	data := bytes.TrimSpace(ev.Data())
	if !bytes.HasPrefix(data, []byte(`{"error"`)) {
		return nil
	}
	var payload struct {
		Error struct {
			Code    int    `json:"code"`
			Status  string `json:"status"`
			Message string `json:"message"`
		} `json:"error"`
	}
	_ = json.Unmarshal(data, &payload)
	authStatus := 0
	switch {
	case payload.Error.Code == http.StatusUnauthorized || strings.EqualFold(payload.Error.Status, "UNAUTHENTICATED"):
		authStatus = http.StatusUnauthorized
	case payload.Error.Code == http.StatusForbidden || strings.EqualFold(payload.Error.Status, "PERMISSION_DENIED"):
		authStatus = http.StatusForbidden
	}
	if authStatus != 0 {
		err := models.ErrUpstreamProvider(0, "upstream reported an error in the stream")
		err.UpstreamStatus = authStatus
		return err
	}
	if payload.Error.Message != "" {
		message := models.RemoveNamedSecrets(payload.Error.Message, secrets...)
		return models.ErrUpstreamProvider(0, privacy.RedactCredentials(message, common.ProviderRedacted))
	}
	return models.ErrUpstreamProvider(0, "upstream reported an error in the stream")
}

// redactGenAIRelayedEvent is ev, a GenAI stream event genaiUpstreamStreamError
// did not find to be an error chunk, as the client gets it. What is the
// model's output is decided by where a string sits, not by whether the chunk
// looks like an error: in a chunk whose data is one line of JSON with no
// error object in it, the strings under a candidate's content (its parts'
// text, function call arguments, inline data) keep every byte; every other
// string of the data, and every other line of the event (comments, id:,
// retry:, a raw JSON error body or plain text in the stream), has its
// credentials removed (redactEventOutsideOutput). An event with no data whose
// text carries an error object is redacted whole as an error chunk is: it
// loses secrets, the request's own provider credentials, every registered
// value and the shared credential patterns (streaming.RedactErrorEvent). Any
// other event that is not one line of JSON (no data at all, data that is not
// JSON) is upstream or proxy text and has its URL credentials removed
// (streaming.RedactEvent). An event with no credential comes back unchanged.
func redactGenAIRelayedEvent(ev streaming.Event, secrets ...string) streaming.Event {
	data := bytes.TrimSpace(ev.Data())
	if len(data) == 0 {
		if genaiCarriesError(bytes.TrimSpace(ev.Raw)) {
			return streaming.RedactErrorEvent(ev, secrets...)
		}
		return streaming.RedactEvent(ev)
	}
	if !json.Valid(data) {
		return streaming.RedactEvent(ev)
	}
	if genaiCarriesError(data) {
		return streaming.RedactErrorEvent(ev, secrets...)
	}
	return redactEventOutsideOutput(ev, genaiChunkOutput)
}

// genaiChunkOutput reports whether the string at path in a GenAI chunk (or
// an element of an array of chunks) is the model's output: under
// candidates[].content.
func genaiChunkOutput(path []string) bool {
	if len(path) > 0 && path[0] == "[]" {
		path = path[1:]
	}
	return len(path) >= 4 && path[0] == "candidates" && path[1] == "[]" && path[2] == "content"
}

// genaiCarriesError reports whether data, valid JSON, is an object with an
// error object, or an array holding one.
func genaiCarriesError(data []byte) bool {
	if !bytes.Contains(data, []byte(`"error"`)) {
		return false
	}
	hasError := func(object map[string]json.RawMessage) bool {
		e, ok := object["error"]
		return ok && string(bytes.TrimSpace(e)) != "null"
	}
	var object map[string]json.RawMessage
	if json.Unmarshal(data, &object) == nil {
		return hasError(object)
	}
	var array []json.RawMessage
	if json.Unmarshal(data, &array) != nil {
		return false
	}
	for _, item := range array {
		var element map[string]json.RawMessage
		if json.Unmarshal(item, &element) == nil && hasError(element) {
			return true
		}
	}
	return false
}

// genaiStreamMetadata is what x-agentcc-include-metadata adds to the last
// chunk of a GenAI stream: the cost and latency a response header cannot
// carry, because the headers went out before either was known, as a chat
// stream's final chunk carries them (buildStreamingMetadataChunk). Nil when
// the caller did not ask.
func genaiStreamMetadata(rc *models.RequestContext) *models.AgentccStreamMetadata {
	if !wantsStreamMetadata(rc) {
		return nil
	}
	var cost float64
	if rawCost, ok := rc.Metadata["cost"]; ok {
		if parsed, err := strconv.ParseFloat(rawCost, 64); err == nil {
			cost = parsed
		}
	}
	return &models.AgentccStreamMetadata{
		Cost:      cost,
		LatencyMs: rc.Elapsed().Milliseconds(),
	}
}

// genaiWithStreamMetadata returns a stream chunk with agentcc_metadata added
// to its JSON payload, and the chunk as it arrived when meta is nil or the
// payload is not a JSON object. The SDKs keep a field they do not know.
func genaiWithStreamMetadata(ev streaming.Event, meta *models.AgentccStreamMetadata) []byte {
	if meta == nil {
		return ev.Raw
	}
	var data bytes.Buffer
	if json.Compact(&data, ev.Data()) != nil || data.Len() < 2 || data.Bytes()[0] != '{' {
		return ev.Raw
	}
	metaJSON, err := json.Marshal(meta)
	if err != nil {
		return ev.Raw
	}
	// Splice the field in before the closing brace rather than re-encode, so
	// the payload keeps its bytes.
	payload := data.Bytes()[:data.Len()-1]
	sep := ","
	if len(payload) == 1 {
		sep = ""
	}
	out := fmt.Appendf(nil, "data: %s%s\"agentcc_metadata\":%s}\n\n", payload, sep, metaJSON)
	if ev.Name != "" {
		out = append(fmt.Appendf(nil, "event: %s\n", ev.Name), out...)
	}
	return out
}

// genaiLastEventHolder holds back a GenAI stream's latest data event, so the
// cost can be added to it when the stream ends: a GenAI stream has no
// terminal event of its own, and its last chunk is known only once the
// stream has ended. Events without data, such as comments, queue behind the
// held one in order. Used only when the caller asked for metadata: without
// x-agentcc-include-metadata nothing is held and the stream goes out as it
// came. Its methods are safe on nil (no holder).
type genaiLastEventHolder struct {
	held  *streaming.Event
	after []byte
}

// push takes the next event and returns the bytes now safe to send.
func (h *genaiLastEventHolder) push(ev streaming.Event) []byte {
	if h == nil {
		return ev.Raw
	}
	if len(bytes.TrimSpace(ev.Data())) == 0 {
		if h.held == nil {
			return ev.Raw
		}
		h.after = append(h.after, ev.Raw...)
		return nil
	}
	var out []byte
	if h.held != nil {
		out = append(append(out, h.held.Raw...), h.after...)
	}
	h.held, h.after = &ev, nil
	return out
}

// flush returns the held event, with meta added when it is not nil, and what
// queued behind it, and empties the holder.
func (h *genaiLastEventHolder) flush(meta *models.AgentccStreamMetadata) []byte {
	if h == nil {
		return nil
	}
	out := h.after
	if h.held != nil {
		out = append(genaiWithStreamMetadata(*h.held, meta), h.after...)
	}
	h.held, h.after = nil, nil
	return out
}

// genaiWriteAndFlush sends bytes a stream has already committed to, if there
// are any. A failed write needs no handling here: the client is gone, and the
// caller is ending the stream either way.
func genaiWriteAndFlush(w io.Writer, flusher http.Flusher, out []byte) {
	if len(out) == 0 {
		return
	}
	if _, err := w.Write(out); err == nil {
		flusher.Flush()
	}
}

// endGenAIStream ends a GenAI stream that ended at its upstream's close, once
// its post-plugins have run: as endStream does, with the holder's last chunk,
// carrying the metadata when it was asked for, after the answer. A held
// stream an output check withheld sends only the guardrail's error. sent is
// the error chunk the stream already carried (the upstream's, relayed as it
// came, and recorded on rc), or nil: it is not sent a second time as if an
// output check had withheld the answer.
func endGenAIStream(w http.ResponseWriter, flusher http.Flusher, held *heldStream, rc *models.RequestContext, holder *genaiLastEventHolder, sent *models.APIError) {
	if held != nil {
		if settleHeldStream(held, rc, genaifmt.StreamErrorEvent) {
			return
		}
		genaiWriteAndFlush(held.w, held.flusher, holder.flush(genaiStreamMetadata(rc)))
		return
	}
	genaiWriteAndFlush(w, flusher, holder.flush(genaiStreamMetadata(rc)))
	if sent != nil && withheldAnswerError(rc) == sent {
		return
	}
	endWithheldStream(w, flusher, rc, genaifmt.StreamErrorEvent)
}

// endFailedGenAIStream ends a GenAI stream that failed with apiErr (recorded
// on rc before its post-plugins ran), once they have run: a held stream an
// output check withheld sends only the guardrail's error; any other sends
// what it holds back, as it came, then apiErr's error chunk. With apiErr nil
// (the client left) nothing follows the answer.
func endFailedGenAIStream(w http.ResponseWriter, flusher http.Flusher, held *heldStream, rc *models.RequestContext, holder *genaiLastEventHolder, apiErr *models.APIError) {
	if settleHeldStream(held, rc, genaifmt.StreamErrorEvent) {
		return
	}
	if held != nil {
		// Released: what follows goes out after the answer on the client's
		// writer.
		w, flusher = held.w, held.flusher
	}
	genaiWriteAndFlush(w, flusher, holder.flush(nil))
	if apiErr == nil {
		return
	}
	if _, err := w.Write(genaifmt.StreamErrorEvent(apiErr)); err != nil {
		slog.Warn("error writing the genai stream's error event", "request_id", rc.RequestID, "error", err)
		return
	}
	flusher.Flush()
}

package models

import (
	"context"
	"errors"
	"net/http"
	"strconv"
	"sync/atomic"
)

// StatusClientClosedRequest is the status a request its client ended is
// recorded with (nginx's 499), so aborts never read as gateway failures.
const StatusClientClosedRequest = 499

// answerProbe reports an answer held outside rc (a capability call keeps its
// response on its own call record). Set once by the package that holds it.
var answerProbe atomic.Pointer[func(*RequestContext) bool]

// RegisterAnswerProbe tells AnswerStatus how to find an answer held outside
// rc. The capability core registers it at init.
func RegisterAnswerProbe(probe func(*RequestContext) bool) {
	if probe != nil {
		answerProbe.Store(&probe)
	}
}

// AnswerStatus is the status rc's answer implies, before any failure is
// considered: 200 when the handler built an answer, the status a
// pass-through handler recorded, and 0 when rc holds no answer.
func AnswerStatus(rc *RequestContext) int {
	if rc.Response != nil {
		return http.StatusOK
	}
	switch rc.EndpointType {
	case "embedding":
		if rc.EmbeddingResponse != nil {
			return http.StatusOK
		}
	case "image":
		if rc.ImageResponse != nil {
			return http.StatusOK
		}
	case "speech_relay", "transcription_relay":
		// The session ran; a failed dial or upgrade records its error.
		return http.StatusOK
	case "speech", "speech_stream":
		if rc.Metadata["response_content_type"] != "" {
			return http.StatusOK
		}
	case "transcription":
		if rc.TranscriptionResp != nil {
			return http.StatusOK
		}
	case "translation":
		if rc.TranslationResp != nil {
			return http.StatusOK
		}
	case "rerank":
		if rc.RerankResponse != nil {
			return http.StatusOK
		}
	case "search":
		if rc.SearchResponse != nil {
			return http.StatusOK
		}
	case "ocr":
		if rc.OCRResponse != nil {
			return http.StatusOK
		}
	case "decision":
		if rc.DecisionResponse != nil {
			return http.StatusOK
		}
	case "anthropic_count_tokens", "genai_count_tokens", "genai_embed", "assistants", "vector_stores", "files":
		// The handler passes the provider's answer through as it is (or,
		// for the Files API, serves it from the gateway's file store), so
		// rc holds no answer: it records the status it answered with, the
		// provider's own when the provider refused the call.
		if status, err := strconv.Atoi(rc.Metadata[ResponseStatusMetadataKey]); err == nil && status > 0 {
			return status
		}
	}
	if probe := answerProbe.Load(); probe != nil && (*probe)(rc) {
		return http.StatusOK
	}
	return 0
}

// ClientCancelled reports whether the caller ended the request: a sent call
// its client abandoned (call_end), a stream the client closed
// (stream_outcome), or a last error that is a cancelled context.
func ClientCancelled(rc *RequestContext) bool {
	if rc.Metadata["call_end"] == "client_cancelled" || rc.Metadata["stream_outcome"] == "cancelled" {
		return true
	}
	return len(rc.Errors) > 0 && errors.Is(rc.Errors[len(rc.Errors)-1], context.Canceled)
}

// ShutdownCut reports whether the gateway's shutdown ended a call that was sent
// (call_end). A stream whose write to a blocked client then failed has no error
// on Errors: the run budgets and the account pools would read one as a failed
// call and drop what the stream used.
func ShutdownCut(rc *RequestContext) bool {
	return rc.Metadata["call_end"] == "server_shutdown"
}

// ResponseStatus is the HTTP status the gateway answered rc with: the one
// the request log records and the one the request's SERVER span exports, so
// the two never disagree. It is 0 only when rc holds no answer and nothing
// failed.
//
//   - The last error's status when the request failed (an APIError's own,
//     500 for any other error on a request with no answer).
//   - 408 for a request that timed out with no other status (a timeout
//     before the provider call returns before any error is recorded on rc).
//   - 499 when the client ended the request, in place of the gateway's
//     account of the broken call (a 408, 500, 502 or 504) or of an answer the
//     client never read.
//   - 503 for a stream that the gateway's shutdown cut, in place of its 200.
func ResponseStatus(rc *RequestContext) int {
	status := AnswerStatus(rc)
	if n := len(rc.Errors); n > 0 {
		lastErr := rc.Errors[n-1]
		var apiErr *APIError
		switch {
		case errors.As(lastErr, &apiErr):
			status = apiErr.Status
			// The client went away during the call: the gateway's account of
			// the broken call is not what happened to the request.
			if rc.Metadata["call_end"] == "client_cancelled" || errors.Is(lastErr, context.Canceled) {
				status = StatusClientClosedRequest
			}
		case errors.Is(lastErr, context.Canceled):
			status = StatusClientClosedRequest
		case status == 0:
			status = http.StatusInternalServerError
		}
	}
	if rc.Flags.Timeout && status == 0 {
		status = http.StatusRequestTimeout
	}
	if ShutdownCut(rc) && (status == 0 || status == http.StatusOK) {
		status = http.StatusServiceUnavailable
	}
	if ClientCancelled(rc) {
		switch status {
		case 0, http.StatusOK, http.StatusRequestTimeout, http.StatusInternalServerError, http.StatusBadGateway, http.StatusGatewayTimeout:
			status = StatusClientClosedRequest
		}
	}
	return status
}

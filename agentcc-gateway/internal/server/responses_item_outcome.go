package server

// Which events of a native /v1/responses stream the gateway ends it on, though
// the upstream did not say the response failed.

import (
	"bytes"
	"encoding/json"
	"net/http"
	"unicode/utf8"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

// responsesFatalEvent is the error to end a Responses stream with in place of
// ev, or nil when ev is to be relayed. It is fatal when ev reports a failed
// output item that is no MCP call or tool listing, when it is named as an
// output event but its data is no UTF-8 JSON, or when it is an error event with
// nothing in it. An item's error field alone is not fatal, and a failure the
// upstream reports with data (an error event, response.failed) is relayed as it
// is.
func responsesFatalEvent(ev streaming.Event) *models.APIError {
	data := bytes.TrimSpace(ev.Data())
	switch {
	case ev.Name == "error" && len(data) == 0:
		return responsesFatalError("upstream reported an error in the stream")
	case ev.Name == "error" || ev.Name == "response.failed":
		return nil
	case keepsAlive(ev) || len(data) == 0 || string(data) == "[DONE]":
		return nil
	case responsesOutputEventTypes[ev.Name] && (!utf8.Valid(data) || !json.Valid(data)):
		// Only under a Responses event's name: other unreadable bytes are
		// the upstream's error text, relayed with its credentials removed.
		return responsesFatalError("upstream sent a stream event that could not be read")
	case responsesHasFailedItem(data):
		return responsesFatalError("upstream reported a failed output item")
	}
	return nil
}

// responsesHasFailedItem reports whether data, one event's JSON, carries a
// fatally failed output item: as the event's own item, or in the output of the
// response it holds.
func responsesHasFailedItem(data []byte) bool {
	if !bytes.Contains(data, []byte(`"failed"`)) {
		return false // most events: deltas
	}
	var payload struct {
		Type     string          `json:"type"`
		Item     json.RawMessage `json:"item"`
		Response struct {
			Output []json.RawMessage `json:"output"`
		} `json:"response"`
	}
	// A field of an unexpected shape leaves the others read.
	_ = json.Unmarshal(data, &payload)
	if payload.Type == "response.failed" {
		return false // the upstream's own failure, for a data-only stream
	}
	for _, raw := range append(payload.Response.Output, payload.Item) {
		var item struct {
			Type   string `json:"type"`
			Status string `json:"status"`
		}
		_ = json.Unmarshal(raw, &item)
		if item.Status == "failed" && item.Type != "mcp_call" && item.Type != "mcp_list_tools" {
			return true
		}
	}
	return false
}

func responsesFatalError(message string) *models.APIError {
	return &models.APIError{
		Status:  http.StatusBadGateway,
		Type:    models.ErrTypeUpstream,
		Code:    "upstream_error",
		Message: message,
	}
}

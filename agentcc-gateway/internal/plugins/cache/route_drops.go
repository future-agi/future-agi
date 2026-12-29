package cache

import (
	"encoding/json"
	"slices"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// carriageField is a cache-only route marker. Keep the historical JSON true
// for Responses entries; the other routes use their name. An answer that was
// given to a form of the request without an added part (models/added_parts.go) has
// an object, which an older gateway does not read. Only what the producing attempt
// did is persisted, not caller-dependent warnings.
const carriageField = "x_agentcc_responses_carriage"

type carriage struct {
	Route   models.ChatRoute `json:"route,omitempty"`
	Before  bool             `json:"before,omitempty"`
	LeftOut []string         `json:"left_out,omitempty"`

	// One part as before, and not all of them.
	Schema   bool         `json:"schema_before,omitempty"`
	Tools    bool         `json:"tools_before,omitempty"`
	Messages bool         `json:"messages_before,omitempty"`
	Settings models.Added `json:"settings_before,omitempty"`

	// models.ChatCompletionResponse.CallsWhole, of an answer that ended at its limit.
	CallsWhole bool `json:"calls_whole,omitempty"`

	// CachedDrops persists attempt-level translation drops (such as
	// thinking_unsupported after a fallback to a model that drops thinking)
	// so subsequent cache hits emit the same x-agentcc-translation-drops header.
	CachedDrops []string `json:"cached_drops,omitempty"`
}

// withCarriage returns the copy of resp to store, marked when the attempt
// used a translation route, left out a part, or recorded attempt-level
// translation drops. The field is always rewritten here, so an upstream body
// that happens to carry the same key is never taken for the gateway's mark.
// resp itself is not modified.
func withCarriage(resp *models.ChatCompletionResponse, route models.ChatRoute, sent *models.SentForm, cachedDrops ...[]string) *models.ChatCompletionResponse {
	if resp == nil {
		return nil
	}
	stored := *resp
	extra := make(map[string]json.RawMessage, len(resp.Extra)+1)
	for k, v := range resp.Extra {
		if k != carriageField {
			extra[k] = v
		}
	}
	mark := carriage{Route: route}
	if sent != nil {
		mark.LeftOut = sent.LeftOut
	}
	if len(cachedDrops) > 0 && len(cachedDrops[0]) > 0 {
		for _, d := range cachedDrops[0] {
			// Only persist fallback-derived thinking_unsupported; caller-dependent
			// inbound drops (e.g. top_k_unsupported) are recomputed per request.
			if d == "thinking_unsupported" && !slices.Contains(mark.CachedDrops, d) {
				mark.CachedDrops = append(mark.CachedDrops, d)
			}
		}
	}
	if sent != nil && sent.Request != nil {
		mark.Schema, mark.Tools, mark.Messages, mark.Settings = sent.Request.SchemaAsBefore, sent.Request.ToolsAsBefore, sent.Request.AsBefore, sent.Request.SettingsAsBefore
		if mark.Schema && mark.Tools && mark.Messages && mark.Settings == models.AddsSettings {
			mark = carriage{Route: route, Before: true, LeftOut: sent.LeftOut, CachedDrops: mark.CachedDrops}
		}
	}
	mark.CallsWhole = resp.CallsWhole && len(resp.Choices) > 0 && resp.Choices[0].FinishReason == "length"
	switch {
	case mark.CallsWhole || mark.Before || mark.Schema || mark.Tools || mark.Messages || mark.Settings != 0 || len(mark.LeftOut) > 0 || len(mark.CachedDrops) > 0:
		extra[carriageField], _ = json.Marshal(mark)
	case route == models.RouteResponses:
		extra[carriageField] = json.RawMessage(`true`)
	case route != "":
		extra[carriageField], _ = json.Marshal(route)
	}
	if len(extra) == 0 {
		extra = nil
	}
	stored.Extra = extra
	return &stored
}

// readCarriage reads a stored mark; ok is false for one that this gateway does
// not know.
func readCarriage(raw json.RawMessage) (mark carriage, ok bool) {
	if string(raw) == "true" {
		return carriage{Route: models.RouteResponses}, true
	}
	if json.Unmarshal(raw, &mark.Route) != nil && json.Unmarshal(raw, &mark) != nil {
		return carriage{}, false
	}
	switch mark.Route {
	case "", models.RouteResponses, models.RouteGemini, models.RouteMessages, models.RouteMiniMax, models.RouteBedrock, models.RouteCohere, models.RouteChat, models.RouteAccount:
		return mark, true
	}
	return carriage{}, false
}

// restoreCarriage strips carriageField from a cached response. When the entry
// was produced over a marked route, it reports what that route omits
// from the current request, combined with this request's translator notes,
// for the request log and the x-agentcc-translation-drops header. It returns
// a copy rather than editing resp: an in-memory backend may share resp's
// Extra map with the stored entry, which later hits still need.
func restoreCarriage(rc *models.RequestContext, resp *models.ChatCompletionResponse) *models.ChatCompletionResponse {
	if resp == nil {
		return nil
	}
	raw, ok := resp.Extra[carriageField]
	if !ok {
		return resp
	}
	served := *resp
	extra := make(map[string]json.RawMessage, len(resp.Extra))
	for k, v := range resp.Extra {
		if k != carriageField {
			extra[k] = v
		}
	}
	if len(extra) == 0 {
		extra = nil
	}
	served.Extra = extra

	mark, ok := readCarriage(raw)
	served.CallsWhole = mark.CallsWhole
	if !ok || rc.Request == nil {
		return &served
	}
	// The request as the producing attempt sent it, so that this one's notes are
	// about what the stored answer was given to.
	sent := rc.Request
	if mark.Before {
		sent = models.WithoutAddedParts(sent)
	} else {
		if mark.Schema {
			sent = models.WithEarlierSchema(sent)
		}
		if mark.Tools {
			sent = models.WithEarlierTools(sent)
		}
		if mark.Messages {
			sent = models.WithoutOtherParts(sent)
		}
		sent = models.WithoutSettings(sent, mark.Settings)
		if slices.Contains(mark.LeftOut, models.ResultPicturesPart) {
			sent = models.WithoutResultPictures(sent)
		}
	}
	for _, d := range mark.CachedDrops {
		if d == "" || slices.Contains(rc.TranslationDrops, d) {
			continue
		}
		if d == "thinking_unsupported" && rc.Request.TranslatedFrom != "anthropic" && !rc.MessagesThinkingIntent.SentThinking {
			continue
		}
		rc.TranslationDrops = append(rc.TranslationDrops, d)
	}
	rc.ChatRoute = mark.Route
	drops := models.OmittedParams(mark.Route, sent)
	if mark.Route == models.RouteGemini {
		// The provider uses this same helper to apply the request's
		// allowed_tools selection. Recompute warnings for the served request.
		drops = models.GeminiOmittedParams(sent)
	}
	rc.SetRouteDrops(append(slices.Clone(mark.LeftOut), models.RouteNotes(rc.Request, drops)...))
	return &served
}

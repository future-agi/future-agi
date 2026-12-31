package main

import (
	"bytes"
	"context"
	"encoding/json"
	"math"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/admission"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/tokenizer"
)

// orgAdmissionEstimator is what the budget plugin knows of a call's cost
// before it is sent: the same admission.WorstCase the run-budget plugin uses,
// at the price the call is recorded at after it. For a call on the org's own
// provider that is byokPrice, which reads the org's prices too; for a managed
// call it is the gateway's price lookup and its markup. prices and limits (a
// model's most input and output tokens, 0 when unknown) are read per call
// because the server installs them after the plugin is built.
func orgAdmissionEstimator(
	prices models.PriceLookup,
	byokPrice func(rc *models.RequestContext, kind models.AttemptKind, providerID, model string) costplugin.Admission,
	limits func(providerID, model string) (maxIn, maxOut int),
	markupPercent float64, reserveDefaultOutput int,
) budgetplugin.Estimator {
	markup := 0
	if markupPercent > 0 {
		markup = int(math.Round(markupPercent * 100))
	}
	return func(ctx context.Context, rc *models.RequestContext, a budgetplugin.Attempt) budgetplugin.CallEstimate {
		if !charged(rc.EndpointType) {
			return budgetplugin.CallEstimate{State: budgetplugin.Estimated}
		}
		req, unread := tokenRequest(ctx, rc)
		model := a.Model
		if model == "" {
			model = sentModel(rc, req)
		}
		if rc.Request != nil {
			req = rc.FirstForm(a.Provider, model)
		}
		// What each return says of the call's price and size, for model.
		estimate := func(state budgetplugin.EstimateState, usd float64) budgetplugin.CallEstimate {
			return budgetplugin.CallEstimate{State: state, USD: usd, Model: model}
		}
		managed := rc.Metadata["billing_mode"] == models.BillingModeManaged
		lookup, bps := prices, markup
		var tiered func(promptTokens, completionTokens int) (float64, bool)
		if !managed {
			price := byokPrice(rc, a.Kind, a.Provider, model)
			switch price.Basis {
			case costplugin.NoPrice:
				return estimate(budgetplugin.Unpriced, 0)
			case costplugin.WholeCall:
				return estimate(budgetplugin.Estimated, price.USD)
			case costplugin.AfterTheCall:
				return estimate(budgetplugin.Unestimated, 0)
			}
			tiered = price.Tiered
			lookup, bps = func(string, string, string) (models.PriceCard, bool) { return price.Card, true }, 0
		}
		if req == nil {
			return estimate(budgetplugin.Unestimated, 0)
		}
		maxIn, maxOut := 0, 0
		if limits != nil {
			maxIn, maxOut = limits(a.Provider, model)
		}
		if maxIn > 0 {
			unread = min(unread, maxIn)
		}
		sized, output := *req, 0
		sized.CountDense = a.DenseText
		if a.FullOutput && hasReferencedContent(rc, req) {
			refTokens := referencedContentFallbackTokens
			if maxIn > 0 {
				refTokens = maxIn
				if inline := billing.EstimateInputTokens(&sized); inline > 0 {
					refTokens = max(maxIn-inline, 0)
				}
			}
			if refTokens > unread {
				unread = refTokens
			}
		}
		if !embeds(rc.EndpointType) {
			if a.FullOutput && maxOut > 0 {
				output = maxOut
			} else {
				reserve := reserveDefaultOutput
				if reserve <= 0 {
					// 0 sets no default for credit holds; here it would hold no output,
					// unless the whole of a model's known limit counts.
					reserve = config.DefaultReserveOutputTokens
				}
				output = billing.DefaultMaxOut(maxOut, reserve)
			}
			if !a.FullOutput && !a.NamedOutput {
				held := min(billing.OutputCap(req, output), output)
				sized.MaxTokens, sized.MaxCompletionTokens = &held, nil
			}
		}
		if unread > 0 {
			sized.Messages = append(sized.Messages[:len(sized.Messages):len(sized.Messages)], unreadMessage(unread))
		}
		e := admission.WorstCaseOf(rc, &sized, a.Provider, model, lookup, bps, output)
		switch {
		case e.Priced:
			usd, longPrompt := billing.MicrosToUSD(e.Micros), e.LongPrompt
			if tiered != nil {
				answers := 1
				if sized.N != nil {
					answers = max(*sized.N, 1)
				}
				in, out := billing.EstimateInputTokens(&sized), billing.OutputCap(&sized, output)*answers
				if long, ok := tiered(in, out); ok && long > usd {
					usd, longPrompt = long, longTier(tiered, in, out, long)
				}
			}
			call := estimate(budgetplugin.Estimated, usd)
			call.LongPrompt = longPrompt
			return call
		case managed && e.Unpriced:
			return estimate(budgetplugin.Unpriced, 0)
		}
		return estimate(budgetplugin.Unestimated, 0)
	}
}

// longTier reports whether usd, the tiered cost of a call, is more than its
// tokens cost at the rates of a one-token prompt.
func longTier(tiered func(promptTokens, completionTokens int) (float64, bool), in, out int, usd float64) bool {
	prompt, ok := tiered(1, 0)
	call, priced := tiered(1, out)
	return ok && priced && usd > (float64(in-1)*prompt+call)*(1+1e-9)
}

// charged is false for an endpoint whose calls the cost plugin records no cost
// for, and for video, which reserves in its own durable settlement.
func charged(endpoint string) bool {
	switch endpoint {
	case "anthropic_count_tokens", "genai_count_tokens", "assistants", "vector_stores", "files", "video":
		return false
	}
	return true
}

// embeds reports whether endpoint is priced on its input alone.
func embeds(endpoint string) bool { return endpoint == "embedding" || endpoint == "genai_embed" }

// tokenRequest is rc's request in the chat shape its tokens are counted in,
// and the tokens of what that shape leaves out; nil when the gateway cannot
// read it.
func tokenRequest(ctx context.Context, rc *models.RequestContext) (*models.ChatCompletionRequest, int) {
	if rc.Request != nil {
		return rc.Request, 0
	}
	if e := rc.EmbeddingRequest; e != nil {
		if n, ok := tokenIDs(e.Input); ok {
			return &models.ChatCompletionRequest{Model: e.Model}, n
		}
	}
	if rc.PassThrough == nil {
		return nil, 0
	}
	req, _ := rc.PassThrough.ChatRequest(ctx)
	if view, ok := rc.PassThrough.(interface{ UnreadTokens() int }); ok && req != nil {
		return req, view.UnreadTokens()
	}
	return req, 0
}

// tokenIDs counts the numbers of an embedding input given as token ids: a list
// of numbers, or a list of such lists.
func tokenIDs(input json.RawMessage) (n int, ok bool) {
	inNumber := false
	for _, c := range input {
		switch {
		case c >= '0' && c <= '9':
			if !inNumber {
				n++
			}
			inNumber = true
		case strings.IndexByte("[], \t\r\n", c) >= 0:
			inNumber = false
		default:
			return 0, false
		}
	}
	return n, n > 0
}

// unreadMessage is a message the tokenizer counts at tokens: as many media
// parts as fit in them, and text for the rest.
func unreadMessage(tokens int) models.Message {
	media := strings.Repeat(`{"type":"file"},`, tokens/tokenizer.MediaPartTokens)
	text := strings.Repeat("abcd", tokens%tokenizer.MediaPartTokens)
	return models.Message{Role: "user", Content: json.RawMessage("[" + media + `{"type":"text","text":"` + text + `"}]`)}
}

// referencedContentFallbackTokens is the input token floor used under strict
// admission when a request references external or stored content whose size is
// not in the request body and the model's input limit is unknown.
const referencedContentFallbackTokens = 32_768

// hasReferencedContent reports whether rc or req references external or stored
// content (such as a prior response, a stored file ID/URL, or a video link)
// whose actual token size is absent from the request body.
func hasReferencedContent(rc *models.RequestContext, req *models.ChatCompletionRequest) bool {
	if req != nil {
		for _, msg := range req.Messages {
			raw := bytes.TrimSpace(msg.Content)
			if len(raw) == 0 || raw[0] != '[' {
				continue
			}
			var parts []any
			if json.Unmarshal(raw, &parts) == nil && anyHasReferencedContent(parts, 0) {
				return true
			}
		}
	}
	if rc == nil || rc.PassThrough == nil {
		return false
	}
	wire, ok := rc.PassThrough.(interface{ Body() []byte })
	if !ok {
		return false
	}
	body := bytes.TrimSpace(wire.Body())
	if len(body) == 0 || body[0] != '{' {
		return false
	}
	var top map[string]json.RawMessage
	if json.Unmarshal(body, &top) != nil {
		return false
	}
	if rc.EndpointType == "responses" {
		if nonEmptyJSONString(top["previous_response_id"]) ||
			nonEmptyJSONValue(top["conversation"]) ||
			nonEmptyJSONValue(top["prompt"]) {
			return true
		}
	}
	for _, field := range []string{"input", "messages", "contents"} {
		raw := bytes.TrimSpace(top[field])
		if len(raw) == 0 || (raw[0] != '[' && raw[0] != '{') {
			continue
		}
		var v any
		if json.Unmarshal(raw, &v) == nil && anyHasReferencedContent(v, 0) {
			return true
		}
	}
	return false
}

func nonEmptyJSONString(raw json.RawMessage) bool {
	raw = bytes.TrimSpace(raw)
	if len(raw) == 0 || bytes.Equal(raw, []byte("null")) {
		return false
	}
	var s string
	return json.Unmarshal(raw, &s) == nil && strings.TrimSpace(s) != ""
}

func nonEmptyJSONValue(raw json.RawMessage) bool {
	raw = bytes.TrimSpace(raw)
	if len(raw) == 0 || bytes.Equal(raw, []byte("null")) {
		return false
	}
	if raw[0] == '"' {
		return nonEmptyJSONString(raw)
	}
	return !bytes.Equal(raw, []byte("{}")) && !bytes.Equal(raw, []byte("[]"))
}

func nonEmptyString(v any) bool {
	s, ok := v.(string)
	return ok && strings.TrimSpace(s) != ""
}

func anyHasReferencedContent(v any, depth int) bool {
	if depth > 12 {
		return false
	}
	switch x := v.(type) {
	case []any:
		for _, item := range x {
			if anyHasReferencedContent(item, depth+1) {
				return true
			}
		}
	case map[string]any:
		typ, _ := x["type"].(string)
		switch typ {
		case "text", "input_text", "output_text", "function_call", "tool_use", "tool_result":
			return false
		}
		for _, key := range []string{"file_id", "file_url", "file_uri", "fileUri"} {
			if nonEmptyString(x[key]) {
				return true
			}
		}
		if vu, ok := x["video_url"]; ok {
			if nonEmptyString(vu) {
				return true
			}
			if m, ok := vu.(map[string]any); ok && nonEmptyString(m["url"]) {
				return true
			}
		}
		if typ == "video_url" || typ == "input_video" || typ == "video" {
			if nonEmptyString(x["url"]) {
				return true
			}
		}
		if typ == "document" || typ == "file" || typ == "input_file" {
			if src, ok := x["source"].(map[string]any); ok {
				srcType, _ := src["type"].(string)
				if (srcType == "url" || srcType == "file") && (nonEmptyString(src["url"]) || nonEmptyString(src["file_id"])) {
					return true
				}
			}
		}
		for _, child := range x {
			if anyHasReferencedContent(child, depth+1) {
				return true
			}
		}
	}
	return false
}

// sentModel is the model rc's request names now that it is routed, which can
// be another one than rc.Model, the model asked for.
func sentModel(rc *models.RequestContext, req *models.ChatCompletionRequest) string {
	named := ""
	switch {
	case rc.Request != nil:
		named = rc.Request.Model
	case rc.EmbeddingRequest != nil:
		named = rc.EmbeddingRequest.Model
	case rc.ImageRequest != nil:
		named = rc.ImageRequest.Model
	case rc.SpeechRequest != nil:
		named = rc.SpeechRequest.Model
	case rc.TranscriptionReq != nil:
		named = rc.TranscriptionReq.Model
	case rc.TranslationReq != nil:
		named = rc.TranslationReq.Model
	case rc.RerankRequest != nil:
		named = rc.RerankRequest.Model
	case rc.OCRRequest != nil:
		named = rc.OCRRequest.Model
	case req != nil:
		named = req.Model
	}
	if named == "" {
		return rc.Model
	}
	return named
}

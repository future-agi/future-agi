package server

import (
	"context"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// translatedChatCompletion calls provider with a request translated from
// another dialect: over the Responses API when the model refuses the request on
// chat completions, as gpt-5.6 and the GPT-6 models refuse function tools while
// they reason.
func translatedChatCompletion(ctx context.Context, provider providers.Provider, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	if rp, ok := provider.(providers.ChatViaResponsesProvider); ok && rp.ChatNeedsResponses(req) {
		return rp.ChatCompletionViaResponses(ctx, req)
	}
	resp, err := provider.ChatCompletion(ctx, req)
	if err == nil {
		resp.JoinAnswerParts()
	}
	return resp, err
}

// translatedStreamChatCompletion is translatedChatCompletion for a stream.
func translatedStreamChatCompletion(ctx context.Context, provider providers.Provider, req *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	if rp, ok := provider.(providers.ChatViaResponsesProvider); ok && rp.ChatNeedsResponses(req) {
		return rp.StreamChatCompletionViaResponses(ctx, req)
	}
	return provider.StreamChatCompletion(ctx, req)
}

// translatesDialect reports whether rc's chat request was translated from
// another dialect (Anthropic Messages or Responses here; GenAI calls the
// helpers above itself). Only such a request may move to the Responses API:
// /v1/chat/completions forwards the caller's request as sent.
func translatesDialect(rc *models.RequestContext) bool {
	return rc != nil && (rc.EndpointType == "anthropic_messages" || rc.EndpointType == "responses")
}

// withOutputLimit is req with the output limit its credit hold was taken for
// (rc.Billing.OutputLimit), when the caller set none. It is written into a copy
// for this one upstream call: rc.Request keeps the caller's own fields, which
// the budget holds and the next attempt read.
func withOutputLimit(rc *models.RequestContext, req *models.ChatCompletionRequest) *models.ChatCompletionRequest {
	if rc == nil || req == nil || rc.Billing.OutputLimit <= 0 || credentialType(rc) != models.CredentialManaged ||
		req.MaxTokens != nil || req.MaxCompletionTokens != nil {
		return req
	}
	limited, limit := *req, rc.Billing.OutputLimit
	limited.MaxTokens = &limit
	return &limited
}

// dispatchChatCompletion is the chat dispatch's one upstream call (sendChat can
// make it in two forms).
func (h *Handlers) dispatchChatCompletion(ctx context.Context, rc *models.RequestContext, provider providers.Provider, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	if rc != nil && rc.Flags.AdmissionDryRun != nil {
		return nil, nil
	}
	if chain := messagesChainFrom(ctx); chain != nil {
		return chain.call(ctx, rc, provider, req.Model)
	}
	return h.sendChat(ctx, rc, provider, withOutputLimit(rc, req), func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
		if translatesDialect(rc) {
			return translatedChatCompletion(ctx, provider, req)
		}
		return provider.ChatCompletion(ctx, req)
	})
}

// dispatchStreamChatCompletion is dispatchChatCompletion for a stream. It waits with
// wait until the stream has begun (startStream).
func (h *Handlers) dispatchStreamChatCompletion(begin, live context.Context, rc *models.RequestContext, provider providers.Provider, req *models.ChatCompletionRequest,
	wait func(context.Context, <-chan models.StreamChunk, <-chan error) error) error {
	if rc != nil && rc.Flags.AdmissionDryRun != nil {
		chunks, errs := make(chan models.StreamChunk), make(chan error)
		close(chunks)
		close(errs)
		return wait(begin, chunks, errs)
	}
	if chain := messagesChainFrom(live); chain != nil {
		chunks, errs := chain.begin(live, rc, provider, req.Model)
		return wait(begin, chunks, errs)
	}
	translated := translatesDialect(rc) // read here: the stream can outlive the request
	return h.startStream(begin, live, rc, provider, withOutputLimit(rc, req), func(ctx context.Context, req *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
		if translated {
			return translatedStreamChatCompletion(ctx, provider, req)
		}
		return provider.StreamChatCompletion(ctx, req)
	}, wait)
}

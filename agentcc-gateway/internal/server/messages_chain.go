package server

import (
	"bytes"
	"context"
	"errors"
	"io"
	"net/http"
	"strings"
	"sync"

	"github.com/futureagi/agentcc-gateway/internal/anthropicfmt"
	"github.com/futureagi/agentcc-gateway/internal/models"
	capbudget "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	anthropicprov "github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// messagesChain runs a passed-through /v1/messages request with the retries, the
// provider failover and the model fallbacks that chat has. A request that the
// translation cannot carry (beta headers, thinking, cache marks, tools of
// Anthropic's own, as Claude Code sends them) goes this way when its organization
// has any of these on.
//
// The loop is chat's (runNonStream, openRoutedStream), with its admission of every
// hop: rc.Request holds the body in the chat shape while it runs, for the holds and
// checks of a hop to read. Only the upstream call is another one: the body goes out
// as written, with the hop's model, to a provider that speaks the Messages API
// natively. A hop to any other provider, or on Future AGI credits, is skipped, as
// such a request would lose what the translation has no place for.
type messagesChain struct {
	h        *Handlers
	orgCfg   *tenant.OrgConfig
	provider providers.Provider // the one routing chose
	model    string             // what routing sends it
	req      models.NativeBody
	headers  map[string]string
	asked    string // the model that the checks on the request read, for model

	answer  []byte        // the serving provider's answer, not streamed
	begun   sync.Map      // of each streamed attempt that began: its chunks -> *begunStream
	opened  *routedStream // the serving attempt, streamed
	stream  io.ReadCloser // its events, with what was read to know that it began
	attempt string        // the serving attempt's record
	settled bool          // ended has said how the stream ended
}

type messagesChainKey struct{}

// messagesChainFrom is the chain whose loop ctx belongs to, or nil.
func messagesChainFrom(ctx context.Context) *messagesChain {
	c, _ := ctx.Value(messagesChainKey{}).(*messagesChain)
	return c
}

// takes reports whether p can be sent the request: it speaks the Messages API, on
// a key of the caller's side.
func (c *messagesChain) takes(rc *models.RequestContext, p providers.Provider) bool {
	_, native := p.(providers.AnthropicNativeProvider)
	return native && credentialType(rc) != models.CredentialManaged
}

// passesOver is the error by which a failover run leaves p out when it chooses its
// target, so that p takes none of its attempts; nil for a target that can be sent the
// request, and for a run of another request. takes looks once more at the attempt.
func passesOver(ctx context.Context, p providers.Provider, model string) error {
	if messagesChainFrom(ctx) == nil {
		return nil
	}
	if _, native := p.(providers.AnthropicNativeProvider); native {
		return nil
	}
	return routing.ExcludeTarget(routing.ProvidersUnavailableError("the providers of model \"" + model + "\" that speak the Messages API are unavailable"))
}

// carrying runs loop with rc.Request holding the request in the chat shape. The
// plugins around it read a passed-through request from rc.PassThrough, so they
// find rc.Request as they left it.
func (c *messagesChain) carrying(ctx context.Context, rc *models.RequestContext, loop func(ctx context.Context) error) error {
	chat, _ := c.req.ChatRequest(ctx)
	carrier := &models.ChatCompletionRequest{}
	if chat != nil {
		*carrier = *chat
	}
	carrier.Model, carrier.Stream, carrier.TranslatedFrom = c.model, rc.IsStream, "anthropic"
	c.asked = checkedModel(rc)
	before := rc.Request
	rc.Request = carrier
	defer func() { rc.Request = before }()
	return loop(routing.WithMoveOn(context.WithValue(ctx, messagesChainKey{}, c), func(err error) bool { return c.movesOn(rc, err) }))
}

// movesOn reports whether err sends the request to something other than the
// failover's next provider: to another connected account, or to a fallback model.
// Then no attempt waits as long as the provider asks; the caller is told that wait
// when nothing served the request.
func (c *messagesChain) movesOn(rc *models.RequestContext, err error) bool {
	if _, _, account := isRetryableAccountPoolError(err); account && rc.Metadata["account_pool_id"] != "" {
		return true
	}
	return len(c.h.effectiveFallbackPlan(rc, rc.FallbackRoute())) > 0 &&
		shouldTryModelFallback(c.h.effectiveFailover(c.orgCfg), rc, c.orgCfg, err)
}

// run sends the request that is not streamed, and leaves the answer in c.answer.
func (c *messagesChain) run(ctx context.Context, rc *models.RequestContext) error {
	return c.carrying(ctx, rc, func(ctx context.Context) error {
		_, err := c.h.runNonStream(ctx, rc, c.provider, c.orgCfg, runInPipeline)
		return err
	})
}

// open starts the stream, and leaves it in c.stream and c.opened.
func (c *messagesChain) open(ctx context.Context, rc *models.RequestContext) error {
	return c.carrying(ctx, rc, func(loopCtx context.Context) error {
		opened, err := c.h.openRoutedStream(loopCtx, rc, c.provider, c.orgCfg, false)
		if err != nil {
			return err
		}
		c.opened, c.attempt = opened, latestStreamAttempt(rc)
		if stream, ok := c.begun.Load(opened.chunks); ok {
			c.stream = stream.(*begunStream)
		}
		return nil
	})
}

// body is what p is sent for model: the request after the checks on it, with any
// rewrite of theirs, naming the model as p's host knows it.
func (c *messagesChain) body(ctx context.Context, rc *models.RequestContext, p providers.Provider, model string) (context.Context, []byte, capbudget.NativeAttempt, error) {
	callCtx, body, attempt, refusal := c.h.beforeNativeDispatch(ctx, rc, c.req, p, c.headers, "")
	if refusal != nil {
		return nil, nil, nil, refusal
	}
	body, err := rewriteRequestModel(body, c.sentModel(rc, p, model))
	if err != nil {
		c.h.endNativeAttempt(attempt, capbudget.NativeAborted)
		return nil, nil, nil, err
	}
	return callCtx, body, attempt, nil
}

// sentModel is the name of model at p's host: the id that p lists, which can have a
// slash of its own (anthropic/claude-haiku-4.5 at a router), or model without p's own
// name in front.
func (c *messagesChain) sentModel(rc *models.RequestContext, p providers.Provider, model string) string {
	id := strings.TrimSuffix(p.ID(), "_org_"+rc.Metadata["org_id"]) // of an organization's own instance
	if own := c.orgCfg != nil && c.h.isOrgOwnedProvider(rc, id, p); own {
		if entry := c.orgCfg.Providers[id]; entry != nil {
			if host, listed := orgProviderListing(entry, id, model); listed {
				return host
			}
		}
	} else if c.h.registry != nil && containsFold(c.h.registry.ProvidersFor(model), id) {
		return model
	}
	if prefix, rest, ok := strings.Cut(model, "/"); ok && strings.EqualFold(prefix, id) {
		return rest
	}
	return model
}

// refused is a provider's answer with a status that is no success, for the loop to
// judge: the same error as of a stream that the provider refuses.
func (c *messagesChain) refused(rc *models.RequestContext, status int, headers http.Header, answer []byte) *models.APIError {
	if withholdUpstreamError(rc, status, answer) || withholdRemovedRequestSecrets(rc, status) {
		answer = withheldErrorBody
	}
	return anthropicprov.NativeError(status, headers, answer, rc.ProviderSecrets()...)
}

// messagesFailure is what the caller of a passed-through /v1/messages call is told of
// err, which ended it: the provider's own status, and one code for it, whether the call
// was streamed and whether a chain made it (as withheldNativeFailure tells it of an
// answer). A text of the provider's that quotes a credential is withheld. A run of a
// chain says also when it had no time or no provider left (attemptLimitError).
func (h *Handlers) messagesFailure(w http.ResponseWriter, rc *models.RequestContext, chain *messagesChain, err error) error {
	err = withheldProviderError(rc, 0, err)
	var apiErr *models.APIError
	if errors.As(err, &apiErr) && apiErr.ProviderStatus >= http.StatusBadRequest {
		own := *apiErr
		own.Status = apiErr.ProviderStatus
		err = &own
	}
	if chain != nil {
		err = h.attemptLimitError(w, rc, err)
	}
	return nativeStreamProviderFailure(rc, err)
}

// nameRefusingProvider gives failure, what the caller is told of err, the headers of a
// single call's refusal when a provider refused the call: that provider, and whose key it
// ran on. The chain may have asked others after it.
func (h *Handlers) nameRefusingProvider(w http.ResponseWriter, rc *models.RequestContext, err, failure error) {
	var refused, told *models.APIError
	if !errors.As(err, &refused) || refused.ProviderStatus < http.StatusBadRequest || !errors.As(failure, &told) {
		return
	}
	h.setAgentccErrorHeaders(w, rc)
	about, _ := told.Metadata.(map[string]any)
	if id, _ := about["provider"].(string); id != "" {
		w.Header().Set("x-agentcc-provider", id)
	}
}

// call is one attempt that is not streamed. The answer's text and usage come back
// in the chat shape, for the attempt's record.
func (c *messagesChain) call(ctx context.Context, rc *models.RequestContext, p providers.Provider, model string) (*models.ChatCompletionResponse, error) {
	ap := p.(providers.AnthropicNativeProvider) // takes
	callCtx, body, attempt, err := c.body(ctx, rc, p, model)
	if err != nil {
		return nil, err
	}
	defer c.h.endNativeAttempt(attempt, capbudget.NativeAborted)
	answer, status, answerHeaders, err := ap.CreateAnthropicMessage(models.WithRemovedErrorSecretsSink(callCtx, rc), body, c.headers)
	if err != nil {
		return nil, err
	}
	if status >= http.StatusMultipleChoices {
		return nil, c.refused(rc, status, answerHeaders, answer)
	}
	var resp *models.ChatCompletionResponse
	answerInTurn(callCtx, answer, func() { resp, err = anthropicprov.AnswerFromNative(answer) })
	if err != nil {
		// The provider has run the call and is paid for it, so this is the answer, as of a
		// single call. The checks after it learn that it cannot be read (readAnswer).
		resp = &models.ChatCompletionResponse{Model: model, Usage: anthropicfmt.ExtractUsageEvidence(answer)}
	}
	if refusal := c.h.endNativeAttempt(attempt, capbudget.NativeCompleted); refusal != nil {
		return nil, refusal
	}
	c.answer = answer
	return resp, nil
}

// begin is one streamed attempt. A stream has begun with its first event that is
// no keep-alive; an error event there is the attempt's failure, as a refused
// request is. The loop gets one chunk that says so. The events themselves stay in
// c.stream, for the handler to relay as they came.
func (c *messagesChain) begin(ctx context.Context, rc *models.RequestContext, p providers.Provider, model string) (<-chan models.StreamChunk, <-chan error) {
	chunks, errs := make(chan models.StreamChunk, 1), make(chan error, 1)
	fail := func(err error) (<-chan models.StreamChunk, <-chan error) {
		errs <- err
		close(errs)
		close(chunks)
		return chunks, errs
	}
	ap := p.(providers.AnthropicNativeProvider) // takes
	callCtx, body, attempt, err := c.body(ctx, rc, p, model)
	if err != nil {
		return fail(err)
	}
	rc.AddFinalizer(func() { c.h.endNativeAttempt(attempt, capbudget.NativeAborted) })
	go func() {
		defer close(chunks)
		defer close(errs)
		stream, status, err := ap.StreamAnthropicMessage(callCtx, body, c.headers)
		if err != nil {
			if stream != nil {
				stream.Close()
			}
			errs <- err
			return
		}
		if status >= http.StatusMultipleChoices {
			answer, truncated := readBoundedErrorBody(stream, 1024*1024)
			stream.Close()
			if truncated {
				logUpstreamErrorWithheld(rc, status)
				answer = withheldErrorBody
			}
			errs <- c.refused(rc, status, nil, answer)
			return
		}
		var read bytes.Buffer
		events := streaming.NewEventReader(io.TeeReader(stream, &read))
		for {
			ev, readErr := events.Next()
			if readErr != nil {
				stream.Close()
				if readErr == io.EOF {
					readErr = models.ErrUpstreamProvider(http.StatusBadGateway, "upstream stream closed before model output")
				} else {
					readErr = relayStreamReadError(readErr, "anthropic stream")
				}
				errs <- readErr
				return
			}
			if ev.Name == "error" || anthropicUnnamedErrorFrame(ev) {
				stream.Close()
				errs <- anthropicprov.NativeStreamError(ev.Data(), rc.ProviderSecrets()...)
				return
			}
			if keepsAlive(ev) {
				continue
			}
			began := &begunStream{Reader: io.MultiReader(&read, stream), upstream: stream}
			context.AfterFunc(ctx, func() { began.Close() }) // an attempt that the loop gives up
			c.begun.Store((<-chan models.StreamChunk)(chunks), began)
			begun := " " // the loop takes a stream as begun with its first text; nobody reads this one
			chunks <- models.StreamChunk{Object: "chat.completion.chunk", Model: model, Choices: []models.StreamChoice{{Delta: models.Delta{Content: &begun}}}}
			return
		}
	}()
	return chunks, errs
}

// ended says once how the serving stream ended, for the circuit and the health of
// its provider, and lets its call go. cut is a stream that did not finish. One that
// its caller stopped (callerGone: writing to it failed), or our own shutdown, says
// nothing about the provider. A nil chain has nothing to say.
func (c *messagesChain) ended(ctx context.Context, cut, callerGone bool) {
	if c == nil || c.opened == nil || c.settled {
		return
	}
	c.settled = true
	defer c.opened.cancel()
	var err error
	if cut {
		if callerStoppedStream(ctx, callerGone) || isServerShutdown(ctx) {
			c.opened.lease.Abandon()
			return
		}
		err = incompleteStreamError()
	}
	c.opened.lease.Complete(ctx, err)
	c.h.recordProviderOutcome(ctx, c.opened.provider, c.opened.firstChunkLatency, err)
}

// book writes the usage of the stream to the attempt that served it.
func (c *messagesChain) book(rc *models.RequestContext) {
	if c == nil || rc.Response == nil {
		return
	}
	bindStreamEvidence(rc, c.attempt, models.GenerationEvidence{}, rc.Response.Usage)
}

// begunStream is a stream with the bytes in front that were read to know that it
// began. It is closed once: the provider's place goes back with it.
type begunStream struct {
	io.Reader
	upstream io.Closer
	once     sync.Once
	err      error
}

func (s *begunStream) Close() error {
	s.once.Do(func() { s.err = s.upstream.Close() })
	return s.err
}

package providers

import (
	"context"
	"fmt"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
	"github.com/futureagi/agentcc-gateway/internal/providers/systemone"
)

// admissionProvider describes a cold org-owned route for policy inspection.
// It owns no credentials, transport, limiter or cache entry, and cannot execute.
// A BYOK descriptor can never make a model eligible for managed billing; the
// shared resolver still stamps BYOK and the shared judge applies its policies.
// This is not a promise that the org's credentials work or its upstream is up.
// Warm inspection uses the existing provider's read-only identity instead.
// Only ID, UsesOpenRouter and SupportsThoughtSignatureFallback are consumed
// before the managed probe stops.
// In particular, do not embed Provider: an accidentally called method must
// refuse, not dereference a nil embedded adapter or dispatch upstream.
type admissionProvider struct {
	id                 string
	openRouter         bool
	thoughtSigFallback bool
}

func inspectOrgProvider(id string, cfg config.ProviderConfig) (Provider, error) {
	// Preserve config-only constructor checks without constructing adapters
	// (some constructors register limiters, log TLS settings or load external
	// credentials). URL validation and config inheritance already ran in the
	// same cache entrypoint ordinary routing uses.
	var err error
	switch cfg.APIFormat {
	case "openai":
		_, err = common.NewHeaderDefaults(cfg.Headers)
	case "azure":
		_, err = common.NewHeaderDefaults(cfg.Headers, "api-version", "auth-type")
	case APIFormatSystemOne, apiFormatTypeSafe:
		err = systemone.Check(id, cfg)
	case "deepgram", "cartesia":
		if cfg.APIKey == "" {
			err = fmt.Errorf("speech provider %q: api_key is required", id)
		}
	case "anthropic", "gemini", "google", "bedrock", "cohere", "twelvelabs":
		// Native adapters do not use the OpenRouter wire format. Do not
		// initialize their credential loaders for an org-level policy read.
	default:
		err = fmt.Errorf("unsupported api_format %q (supported: openai, anthropic, gemini, bedrock, cohere, azure, systemone, deepgram, cartesia, twelvelabs)", cfg.APIFormat)
	}
	if err != nil {
		return nil, err
	}
	return &admissionProvider{
		id:                 id,
		openRouter:         cfg.APIFormat == "openai" && cfg.Type == "openrouter",
		thoughtSigFallback: cfg.APIFormat == "gemini" || cfg.APIFormat == "google",
	}, nil
}

func (p *admissionProvider) ID() string { return p.id }

func (p *admissionProvider) UsesOpenRouter() bool { return p.openRouter }

func (p *admissionProvider) SupportsThoughtSignatureFallback() bool { return p.thoughtSigFallback }

func (*admissionProvider) ChatCompletion(context.Context, *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	return nil, models.ErrBadRequest("admission_dry_run", "policy inspection cannot execute")
}

func (*admissionProvider) StreamChatCompletion(context.Context, *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	chunks := make(chan models.StreamChunk)
	errs := make(chan error, 1)
	close(chunks)
	errs <- models.ErrBadRequest("admission_dry_run", "policy inspection cannot execute")
	close(errs)
	return chunks, errs
}

func (*admissionProvider) ListModels(context.Context) ([]models.ModelObject, error) {
	return nil, models.ErrBadRequest("admission_dry_run", "policy inspection cannot perform discovery")
}

func (*admissionProvider) Close() error { return nil }

package providers

import "context"

// ResponsesBindingProvider identifies the actual upstream namespace used for a
// Responses call. The opaque binding covers provider, endpoint and effective
// credentials (including account/project headers), not caller-supplied metadata.
// Providers without this contract may create responses, but their IDs cannot
// authorize continuations. The binding is private to the gateway's store.
type ResponsesBindingProvider interface {
	ResponsesBinding(context.Context) string
}

// PartialResponsesProvider is a ResponsesProvider whose entries do not all have the
// Responses API: an Azure resource can lack it, or have a model that does not work with
// it. A routing strategy passes such an entry over while another one serves the model.
type PartialResponsesProvider interface {
	ResponsesProvider
	// LacksResponses reports whether the entry has shown that it does not have the
	// Responses API for model.
	LacksResponses(model string) bool
	// CannotServeResponses reports whether err, an answer to a request, says that the
	// entry cannot serve the model there at all. Such a request ran nothing.
	CannotServeResponses(err error) bool
}

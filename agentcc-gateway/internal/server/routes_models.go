package server

import "github.com/futureagi/agentcc-gateway/internal/models"

// registerModelsRoutes registers the developer model list and lookup.
func (s *Server) registerModelsRoutes(router *Router) {
	modelCatalogInspection := RouteInspection{Auth: inspectionAuthCatalog, Contract: models.InspectionContract{
		Input: models.InspectionNotApplicable, Output: models.InspectionNotApplicable,
		Reason: "exact model catalog operation emits only configured model identifiers, owner, numeric limits/pricing and capability flags; it neither reads nor returns inference content",
	}}
	router.handleInspected("GET", "/v1/models", "", s.handlers.ListModels, modelCatalogInspection)
	router.handleInspected("GET", "/v1/models/{model...}", "", s.handlers.GetModel, modelCatalogInspection)
	// Deliberately outside /v1: no KeyAuth or LicenseAuth exception.
	router.handleInspected("GET", "/public/model-prices/v1.json", "", s.modelPricesHandler(), RouteInspection{Auth: inspectionAuthPublic})
}

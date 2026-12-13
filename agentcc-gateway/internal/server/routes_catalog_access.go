package server

// registerCatalogAccessRoutes registers the per-org catalog access view and
// the read-only managed eligibility query (admin token).
func (s *Server) registerCatalogAccessRoutes(router *Router) {
	router.Handle("GET", "/-/orgs/{org_id}/catalog/access", s.handleCatalogAccess)
	router.Handle("POST", "/-/orgs/{org_id}/managed/eligibility", s.handleManagedEligibility)
}

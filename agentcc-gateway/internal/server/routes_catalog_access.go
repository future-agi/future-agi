package server

// registerCatalogAccessRoutes registers the per-org catalog access view and
// the read-only managed eligibility query (admin token).
func (s *Server) registerCatalogAccessRoutes(router *Router) {
	s.adminRoutes(router).Handle("GET", "/-/orgs/{org_id}/catalog/access", s.handleCatalogAccess)
	s.adminRoutes(router).Handle("POST", "/-/orgs/{org_id}/managed/eligibility", s.handleManagedEligibility)
}

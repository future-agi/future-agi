package server

// registerCreditsAdminRoutes registers the org managed-credit account the
// control plane reads and pushes granted totals to (enabled by
// EnableManaged). The legacy POST and PUT on the account are retired (410).
func (s *Server) registerCreditsAdminRoutes(router *Router) {
	s.adminRoutes(router).Handle("GET", "/-/orgs/{org_id}/credits", s.managedRoute(s.handleOrgCredits))
	s.adminRoutes(router).Handle("PUT", "/-/orgs/{org_id}/credits/granted", s.managedRoute(s.handleOrgCreditsGranted))
	s.adminRoutes(router).Handle("POST", "/-/orgs/{org_id}/credits", s.managedRoute(s.handleRetiredOrgCredits))
	s.adminRoutes(router).Handle("PUT", "/-/orgs/{org_id}/credits", s.managedRoute(s.handleRetiredOrgCredits))
}

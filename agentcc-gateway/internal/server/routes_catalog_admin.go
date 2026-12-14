package server

// registerCatalogAdminRoutes registers the managed catalog the console reads:
// the model list, endpoints, stats, history and kept snapshots, the admin
// refresh, and runtime blocks.
func (s *Server) registerCatalogAdminRoutes(router *Router) {
	s.adminRoutes(router).Handle("GET", "/-/catalog", s.managedRoute(s.handleCatalog))
	s.adminRoutes(router).Handle("GET", "/-/catalog/endpoints", s.managedRoute(s.handleCatalogEndpoints))
	s.adminRoutes(router).Handle("GET", "/-/catalog/stats", s.managedRoute(s.handleCatalogStats))
	s.adminRoutes(router).Handle("GET", "/-/catalog/history", s.managedRoute(s.handleCatalogHistory))
	s.adminRoutes(router).Handle("GET", "/-/catalog/snapshots/{id}", s.managedRoute(s.handleCatalogSnapshot))
	s.adminRoutes(router).Handle("POST", "/-/catalog/refresh", s.managedRoute(s.handleCatalogRefresh))
	s.adminRoutes(router).Handle("PUT", "/-/catalog/blocks", s.managedRoute(s.handleCatalogBlocks))
}

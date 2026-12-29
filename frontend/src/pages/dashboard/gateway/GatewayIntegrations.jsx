import React from "react";
import IntegrationsSection from "src/sections/gateway/connectors/IntegrationsSection";
import LegacyFalconConnectorsBridge from "src/sections/gateway/connectors/components/LegacyFalconConnectorsBridge";

// The page frame sets the browser-tab title.
const GatewayIntegrations = () => (
  <>
    <LegacyFalconConnectorsBridge />
    <IntegrationsSection />
  </>
);

export default GatewayIntegrations;

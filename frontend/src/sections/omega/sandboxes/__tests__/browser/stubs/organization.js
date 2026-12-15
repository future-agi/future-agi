export * from "/src/contexts/OrganizationContext.jsx";

const organization = {
  isReady: true,
  currentOrganizationId: "harness-org",
  currentOrganizationName: "harness-org",
  currentOrganizationDisplayName: "Harness organization",
};

export const useOrganization = () => organization;

import { describe, expect, it } from "vitest";
import { endpoints } from "src/utils/axios";

describe("integrations destination and webhooks endpoint keys", () => {
  it("registers the destination registry and webhooks API paths", () => {
    expect(endpoints.integrations.destinations).toBe(
      "/integrations/destinations/",
    );
    expect({
      endpoints: endpoints.webhooks.endpoints,
      endpoint: endpoints.webhooks.endpoint("whep_1"),
      enable: endpoints.webhooks.enable("whep_1"),
      disable: endpoints.webhooks.disable("whep_1"),
      resume: endpoints.webhooks.resume("whep_1"),
      rotateSecret: endpoints.webhooks.rotateSecret("whep_1"),
      revokePreviousSecret: endpoints.webhooks.revokePreviousSecret("whep_1"),
      test: endpoints.webhooks.test("whep_1"),
      endpointDeliveries: endpoints.webhooks.endpointDeliveries("whep_1"),
      activity: endpoints.webhooks.activity("whep_1"),
      deliveries: endpoints.webhooks.deliveries,
      delivery: endpoints.webhooks.delivery("dlv_1"),
      redeliver: endpoints.webhooks.redeliver("dlv_1"),
      redeliverBulk: endpoints.webhooks.redeliverBulk,
      preview: endpoints.webhooks.preview,
      eventTypes: endpoints.webhooks.eventTypes,
      egressIps: endpoints.webhooks.egressIps,
      policy: endpoints.webhooks.policy,
      workspacePolicy: endpoints.webhooks.workspacePolicy("ws-1"),
    }).toEqual({
      endpoints: "/webhooks/endpoints/",
      endpoint: "/webhooks/endpoints/whep_1/",
      enable: "/webhooks/endpoints/whep_1/enable/",
      disable: "/webhooks/endpoints/whep_1/disable/",
      resume: "/webhooks/endpoints/whep_1/resume/",
      rotateSecret: "/webhooks/endpoints/whep_1/rotate-secret/",
      revokePreviousSecret:
        "/webhooks/endpoints/whep_1/revoke-previous-secret/",
      test: "/webhooks/endpoints/whep_1/test/",
      endpointDeliveries: "/webhooks/endpoints/whep_1/deliveries/",
      activity: "/webhooks/endpoints/whep_1/activity/",
      deliveries: "/webhooks/deliveries/",
      delivery: "/webhooks/deliveries/dlv_1/",
      redeliver: "/webhooks/deliveries/dlv_1/redeliver/",
      redeliverBulk: "/webhooks/deliveries/redeliver/",
      preview: "/webhooks/preview/",
      eventTypes: "/webhooks/event-types/",
      egressIps: "/webhooks/egress-ips/",
      policy: "/webhooks/policy/",
      workspacePolicy: "/webhooks/policy/workspace/ws-1/",
    });
  });

  it("encodes path parameters and refuses missing ids", () => {
    expect(endpoints.webhooks.endpoint("whep/1")).toBe(
      "/webhooks/endpoints/whep%2F1/",
    );
    expect(endpoints.webhooks.workspacePolicy("ws/1")).toBe(
      "/webhooks/policy/workspace/ws%2F1/",
    );
    expect(() => endpoints.webhooks.endpoint(null)).toThrow(/endpoint_id/);
    expect(() => endpoints.webhooks.workspacePolicy(undefined)).toThrow(
      /workspace_id/,
    );
  });
});

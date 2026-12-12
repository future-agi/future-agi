import type { Browser, BrowserContext, Page } from "@playwright/test";
import type { ApiClient, Tokens } from "./api-client";
import type { OrgMember } from "./org-member";

export function signInSecondMember(
  api: ApiClient,
  input: {
    email: string;
    password: string;
    organizationId: string;
    workspaceId: string;
  },
): Promise<{ tokens: Tokens; api: ApiClient }>;

export interface SecondMemberSession {
  member: OrgMember;
  context: BrowserContext;
  page: Page;
}

export function withSecondMemberSession(
  browser: Browser,
  provision: () => Promise<OrgMember>,
  use: (session: SecondMemberSession) => Promise<void>,
): Promise<void>;

export function openMemberBrowserContext(
  browser: Browser,
  appUrl: string,
  installLogin: (seed: import("./auth").AuthSeed) => void,
  tokens: Tokens,
  scope: { organizationId: string; workspaceId: string },
): Promise<BrowserContext>;

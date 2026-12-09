# OME-34 round 12: prior art

## Cancel during key creation

- [Stripe API keys](https://docs.stripe.com/keys#reveal-an-api-key): User-created live secret and restricted keys are revealed once. If lost, rotate or replace them. Sandbox keys can be viewed again.
- [Vercel Academy](https://vercel.com/academy/production-monorepos/remote-caching) tells users to copy the new token. [Vercel’s create API](https://vercel.com/docs/rest-api/authentication/create-an-auth-token) confirms the secret is returned only in the creation response and cannot be retrieved later.
- [Cloudflare token creation](https://developers.cloudflare.com/fundamentals/api/get-started/create-token/) shows the secret once. [Rolling a lost token](https://developers.cloudflare.com/fundamentals/api/how-to/roll-token/) replaces its value and keeps its permissions.
- [Linear’s API guide](https://linear.app/developers/graphql) points to Security & Access for creation. The [Plandeck listing in Linear’s directory](https://linear.app/integrations/plandeck), written by the integration publisher, says the key is shown only once.
- [GitHub PAT docs](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens) document generating and copying a classic PAT. A [GitHub Community reply](https://github.com/orgs/community/discussions/23933) reports that it cannot be viewed again; the official guide does not specify that.

None of these creation guides documents whether Cancel is disabled while the request runs. Closing a dialog is not evidence that the server stopped creating the key.

## Overlapping create and edit requests

- [React `useFormStatus`](https://react.dev/reference/react-dom/hooks/useFormStatus) scopes `pending` to the parent form. Its example disables that form’s submit button, not unrelated forms.
- [React’s race-condition example](https://react.dev/reference/react/useEffect#fetching-data-with-effects) ignores stale results because responses can arrive out of order. For saves, match the response to the form instance and submission ID before changing the UI. Ignoring a response does not undo a write.
- [TanStack Query mutations](https://tanstack.com/query/latest/docs/framework/react/guides/mutations) run in parallel by default. A shared `scope.id` serializes writes; a [`mutationKey`](https://tanstack.com/query/latest/docs/framework/react/reference/useMutation) does not. Per-call callbacks can be skipped on unmount, and only the latest call’s per-call callback runs when calls overlap.
- [TanStack optimistic updates](https://tanstack.com/query/latest/docs/framework/react/guides/optimistic-updates) can show each pending submission separately, then reconcile with server data. Cache updates need a rollback or refetch strategy.
- [HTTP `If-Match`](https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/If-Match) rejects a stale write with `412` rather than silently letting the last write win. That protects server state; a form ID protects UI state.

## Queued or repeated test sends

- [Stripe](https://docs.stripe.com/webhooks#test-your-handler) documents triggering sandbox events and [viewing delivery status in Workbench](https://docs.stripe.com/webhooks#view-event-deliveries). A [Hookdeck tutorial](https://hookdeck.com/webhooks/guides/setting-up-webhook-tutorial) shows Stripe’s **Send test webhook** button; Stripe’s current guide does not describe that button’s pending behavior.
- [GitHub Redeliver](https://docs.github.com/en/webhooks/testing-and-troubleshooting-webhooks/redelivering-webhooks) acts on a selected recent delivery. The [API returns `202 Accepted`](https://docs.github.com/en/rest/repos/webhooks#redeliver-a-delivery-for-a-repository-webhook), which acknowledges the request but does not confirm delivery.
- [Svix’s Testing tab](https://docs.svix.com/receiving/using-app-portal/testing-events) sends a sample event and shows each delivery attempt and its outcome under the message.
- [Hookdeck Inspect](https://hookdeck.com/docs/inspect/webhooks-library) sends a sample by platform and event type. [Hookdeck Retry](https://hookdeck.com/docs/retries) adds an attempt to the same event instead of creating a new event.

These sources show how to send and inspect attempts. They do not establish whether a second click during an in-flight send is blocked, queued, or accepted in parallel.

## Touch-safe drawer flyouts

- [Radix Dropdown Menu source](https://github.com/radix-ui/primitives/blob/main/packages/react/menu/src/menu.tsx) opens a submenu on click or tap and gates hover logic to `pointerType === 'mouse'`. [Radix Menubar](https://www.radix-ui.com/primitives/docs/components/menubar#keyboard-interactions) also supports arrow keys and Escape.
- [React Aria `useSubmenuTrigger`](https://github.com/adobe/react-spectrum/blob/main/packages/react-aria/src/menu/useSubmenuTrigger.ts) opens on touch release so the release cannot land on a newly opened item. Hover has a separate delay; pointer leave clears that timer rather than closing an already-open submenu.
- [MUI Menu](https://mui.com/material-ui/react-menu/) documents `MenuList` and `Popper` composition, not a built-in submenu. The separate [Base UI Menu](https://base-ui.com/react/components/menu#submenutrigger) has a submenu trigger with optional hover opening.
- [Apple HIG](https://developer.apple.com/design/human-interface-guidelines/menus#Submenus) recommends a chevron and one level of nesting. [Material Design](https://m1.material.io/components/menus.html#menus-usage) treats side-cascading menus as desktop-only. These guidelines support a shallow mobile layout; the component sources establish tap behavior.
- [WAI disclosure navigation](https://www.w3.org/WAI/ARIA/apg/patterns/disclosure/examples/disclosure-navigation/) uses disclosure buttons for ordinary navigation links rather than ARIA menubar roles. Escape closes the disclosure and returns focus to its trigger.

## What we apply

- **Keys create cancel:** Disable Cancel and other dialog dismissal while **Creating…**; on success keep the copy-once reveal open until **Done**, and on failure restore the draft.
- **Webhook create vs edit:** Track pending state and a submission ID per form instance; only a matching response may close, reset, or set an error on that form.
- **Deliveries test send:** Show **Sending…** and block repeat clicks until the send request settles; then allow another send and keep each accepted attempt visible in Deliveries.
- **Drawer flyouts:** Open on tap as an in-drawer disclosure; keep it open until selection or explicit dismissal, and reserve hover handlers for mouse input.

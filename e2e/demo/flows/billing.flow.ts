import { demoFlow } from '../recorder/define';
import { app, outside } from '../recorder/target';

const CREDITS = 'sections/settings/BillingV2/gateway-credits/GatewayCreditsSection.jsx';
const TOPUP = 'sections/settings/BillingV2/gateway-credits/TopUpDialog.jsx';
const LEDGER = 'sections/settings/BillingV2/gateway-credits/CreditLedger.jsx';

demoFlow({
  id: 'billing',
  title: 'Billing',
  subtitle: 'Buy credits with a test card and see what each use takes from them.',
  viewports: ['desktop', 'phone'],
  account: 'signed-in',
  models: false,
  steps: [
    {
      name: 'The balance',
      caption: 'Billing shows the credits that are left and what was spent.',
      expected: 'available, credited and spent amounts',
      async run(d) {
        await d.open('/dashboard/settings/billing', app.region(CREDITS, 'AI Gateway credits'));
        await d.see(app.region(CREDITS, 'AI Gateway credits'), /Available\s*\$.*Credited\s*\$.*Spent\s*\$/);
      },
    },
    {
      name: 'Add credits',
      caption: 'An amount is chosen; the payment itself happens at Stripe.',
      expected: 'the payment page of Stripe in test mode',
      async run(d) {
        await d.click(app.button(CREDITS, 'Add credits'));
        await d.fill(app.label(TOPUP, 'Amount (USD)'), '25');
        await d.click(app.button(TOPUP, 'Continue to payment'));
        await d.see(outside('text', 'TEST MODE', { starts: true }));
      },
    },
    {
      name: 'Pay with a test card',
      caption: 'The card is the public test card of Stripe. No money moves.',
      expected: 'back in the app, with the new amount in the ledger as a top-up',
      async run(d) {
        await d.fill(outside('label', 'Card number'), '4242 4242 4242 4242');
        await d.fill(outside('label', 'Expiration'), '12 / 34');
        await d.fill(outside('label', 'CVC'), '123');
        await d.fill(outside('label', 'Cardholder name'), 'Maya Chen');
        await d.click(outside('testId', 'hosted-payment-submit-button'));
        await d.wait('the payment', app.testId(LEDGER, 'credit-ledger-table'));
        await d.see(app.testId(LEDGER, 'credit-ledger-table'), 'Top-up');
      },
    },
    {
      name: 'What usage takes',
      caption: 'Each model call and each paid feature is one line of the credit ledger.',
      expected: 'spend lines with the model and the amount',
      async run(d) {
        await d.see(app.testId(LEDGER, 'credit-ledger-table'), 'Spend');
      },
    },
  ],
});

import PropTypes from "prop-types";
import { describe, it, expect, vi } from "vitest";
import { FormProvider, useForm } from "react-hook-form";
import { render, screen, fireEvent } from "src/utils/test-utils";
import RecoveryCodesDialog from "../RecoveryCodesDialog";
import TotpSetupDialog from "../TotpSetupDialog";
import CreateSecretModal from "src/sections/common/SecretSelect/CreateSecretModal";
import OneTimeKeyReveal from "src/sections/gateway/keys/OneTimeKeyReveal";
import APIKeyForm from "src/components/custom-model-dropdown/APIKeyForm";
import CustomConfigurationField from "src/pages/dashboard/settings/CustomConfigurationField";
import AgentEnvValues from "src/sections/agent-playground/connected/detail/AgentEnvValues";
import EditAgentDetails from "src/sections/agents/AgentConfiguration/EditAgentDetails";
import AddHeadersSection from "src/sections/agents/CreateNewAgent/AddHeadersSection";
import AgentVoiceForm from "src/sections/agents/CreateNewAgent/AgentConfigurationStep/AgentVoiceForm";
import RuleDestinationFields from "src/sections/annotations/queues/view/rule-destination-fields";
import TaskWebhookFields from "src/sections/common/EvalsTasks/TaskWebhookFields";
import AddFieldInput from "src/sections/develop-detail/AddColumn/AddColumnApiCall/AddFieldInput";
import AlertingConfigTab from "src/sections/gateway/settings/AlertingConfigTab";
import AuditConfigTab from "src/sections/gateway/settings/AuditConfigTab";
import CreateEditWebhookDialog from "src/sections/gateway/webhooks/CreateEditWebhookDialog";
import SendTestDialog from "src/sections/gateway/webhooks/SendTestDialog";
import MaskedValue from "src/sections/omega/deployments/components/MaskedValue";
import RunOptions from "src/sections/omega/sandboxes/detail/RunOptions";
import AlertSettingsForm from "src/sections/projects/Alerts/components/AlertSettingsForm";
import { useAlertStore } from "src/sections/projects/Alerts/store/useAlertStore";
import CloudStorageCredentials from "src/sections/settings/integrations/AddIntegrationWizard/credentials/CloudStorageCredentials";
import MessageQueueCredentials from "src/sections/settings/integrations/AddIntegrationWizard/credentials/MessageQueueCredentials";
import CodeEnvValues from "src/sections/simulate/environments/buildDrawer/forms/CodeEnvValues";
import DrawerEnvValues from "src/sections/simulate/environments/buildDrawer/forms/DrawerEnvValues";
import RefusedValuesForm from "src/sections/simulate/environments/buildDrawer/forms/RefusedValuesForm";
import EnvValueRows from "src/sections/simulate/environments/buildDrawer/forms/shared/EnvValueRows";
import BuildQuestionCard from "src/sections/simulate/environments/buildEnvironment/console/BuildQuestionCard";
import BuildMissingInputForm from "src/sections/simulate/environments/workspace/BuildMissingInputForm";
import {
  AUTH_REPLAY_MASK_CLASS,
  REPLAY_BLOCK_CLASS,
} from "src/utils/sessionReplayPolicy";

vi.mock("src/components/iconify", () => ({
  default: () => <span data-testid="iconify" />,
}));

vi.mock("src/components/form-code-editor", () => ({
  FormCodeEditor: () => <div data-testid="code-editor" />,
}));

vi.mock("src/routes/hooks", () => ({
  useRouter: () => ({ push: vi.fn() }),
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      // No read answers here: every form keeps its first state.
      get: vi.fn(() => new Promise(() => {})),
      post: vi.fn().mockResolvedValue({
        data: {
          secret: "JBSWY3DPEHPK3PXP",
          qr_code: "data:image/png;base64,iVBORw0KGgo=",
        },
      }),
    },
  };
});

vi.mock("src/api/agents/agentDetail", async (importOriginal) => ({
  ...(await importOriginal()),
  useAgentVersionValues: () => ({
    isLoading: false,
    data: {
      names: [{ name: "MONGO_URI", required: false, madeByEnvironment: false }],
      missingRequired: [],
      madeByEnvironment: [],
    },
  }),
}));

vi.mock(
  "src/api/agent-definition/agent-definition-version",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useAgentDefinitionVersions: () => ({
      data: { pages: [{ results: [] }] },
      isLoading: false,
    }),
  }),
);

function ApiKeyFormHarness({ isJsonKey = false }) {
  const { control } = useForm({ defaultValues: { key: "" } });
  return <APIKeyForm control={control} isJsonKey={isJsonKey} />;
}

ApiKeyFormHarness.propTypes = {
  isJsonKey: PropTypes.bool,
};

const SECRET = "synthetic-secret-value";
const WEBHOOK_URL = `https://hooks.example.test/${SECRET}`;
const BLOCKED = `[data-sentry-block].${REPLAY_BLOCK_CLASS}`;

function WithForm({ values, children }) {
  const form = useForm({ defaultValues: values });
  return <FormProvider {...form}>{children(form)}</FormProvider>;
}

WithForm.propTypes = {
  values: PropTypes.object.isRequired,
  children: PropTypes.func.isRequired,
};

const type = (field, value = SECRET) =>
  fireEvent.change(field, { target: { value } });

const pasteEnv = () => {
  fireEvent.click(screen.getByRole("button", { name: "Paste .env" }));
  type(screen.getByLabelText("Paste .env contents"), `MONGO_URI=${SECRET}`);
};

const chooseAlertChannel = (channel) => () => {
  fireEvent.click(screen.getByRole("radio", { name: channel }));
  type(screen.getByLabelText(/Webhook URL/), WEBHOOK_URL);
};

const agentValues = (auth) => ({
  agentType: "voice",
  agentName: "Support",
  provider: "others",
  inbound: true,
  languages: [],
  headers: [],
  ...auth,
});
const basicAuth = agentValues({
  authenticationMethod: "basicAuth",
  username: "caller",
  password: SECRET,
});
const bearerToken = agentValues({
  authenticationMethod: "bearerToken",
  token: SECRET,
});

const newAgent = (values) => (
  <WithForm values={values}>{() => <AgentVoiceForm />}</WithForm>
);
const savedAgent = (values) => (
  <WithForm values={values}>
    {(form) => (
      <EditAgentDetails
        control={form.control}
        errors={{}}
        trigger={form.trigger}
        setValue={form.setValue}
        getValues={form.getValues}
        clearErrors={form.clearErrors}
        agentKind="existing"
      />
    )}
  </WithForm>
);
const alertForm = (
  <AlertSettingsForm
    onThresholdTypeChange={vi.fn()}
    setThresholdOperator={vi.fn()}
    setWarningValue={vi.fn()}
    setCriticalValue={vi.fn()}
    setFormIsDirty={vi.fn()}
    onPayloadChange={vi.fn()}
  />
);
const wizardStep = { onUpdate: vi.fn(), onNext: vi.fn(), onBack: vi.fn() };

// Fields that take or show a password, token, header value, webhook address
// or environment value in readable text. `blocks` is how many separate
// elements of the screen hold one; `show` fills or opens what starts empty.
const READABLE_SECRETS = [
  {
    name: "agent custom header value",
    blocks: 1,
    ui: (
      <WithForm values={{ headers: [{ key: "Authorization", value: SECRET }] }}>
        {(form) => <AddHeadersSection control={form.control} />}
      </WithForm>
    ),
  },
  { name: "new agent password", blocks: 1, ui: newAgent(basicAuth) },
  { name: "new agent bearer token", blocks: 1, ui: newAgent(bearerToken) },
  { name: "saved agent password", blocks: 1, ui: savedAgent(basicAuth) },
  { name: "saved agent bearer token", blocks: 1, ui: savedAgent(bearerToken) },
  {
    name: "dataset API call header values",
    blocks: 2,
    ui: (
      <WithForm
        values={{
          headers: [
            { name: "Authorization", type: "PlainText", value: SECRET },
            { name: "X-Key", type: "Variable", value: `${SECRET} {{input}}` },
          ],
        }}
      >
        {(form) => (
          <AddFieldInput
            control={form.control}
            fieldName="headers"
            allColumns={[]}
            jsonSchemas={{}}
          />
        )}
      </WithForm>
    ),
  },
  {
    name: "custom model configuration value",
    blocks: 1,
    ui: (
      <WithForm values={{ config: [{ key: "api_key", value: SECRET }] }}>
        {(form) => (
          <CustomConfigurationField
            control={form.control}
            fieldName="config"
            onFocusInput={() => vi.fn()}
          />
        )}
      </WithForm>
    ),
  },
  {
    name: "alert Slack webhook URL",
    blocks: 1,
    ui: alertForm,
    show: chooseAlertChannel("Slack"),
  },
  {
    name: "alert webhook URL",
    blocks: 1,
    ui: alertForm,
    show: chooseAlertChannel("Webhook"),
  },
  {
    name: "automation rule webhook URL",
    blocks: 1,
    ui: (
      <RuleDestinationFields
        value={{
          destination: "webhook",
          sampling_rate: 100,
          webhook_url: WEBHOOK_URL,
        }}
        onChange={vi.fn()}
        sourceType="trace"
      />
    ),
  },
  {
    name: "eval task webhook URL",
    blocks: 1,
    ui: (
      <WithForm values={{ webhook_url: WEBHOOK_URL, rowType: "spans" }}>
        {(form) => <TaskWebhookFields control={form.control} />}
      </WithForm>
    ),
  },
  {
    name: "gateway alert channel URL",
    blocks: 1,
    ui: (
      <AlertingConfigTab
        alerting={{
          enabled: true,
          rules: [],
          channels: [{ name: "ops", type: "webhook", url: WEBHOOK_URL }],
        }}
        onChange={vi.fn()}
      />
    ),
  },
  {
    name: "gateway audit sink URL, saved header and typed header value",
    blocks: 3,
    ui: (
      <AuditConfigTab
        audit={{
          enabled: true,
          sinks: [
            {
              type: "webhook",
              url: WEBHOOK_URL,
              headers: { Authorization: SECRET },
            },
          ],
        }}
        onChange={vi.fn()}
      />
    ),
    show: () => type(screen.getByPlaceholderText("Value")),
  },
  {
    name: "gateway webhook URL and header value",
    blocks: 2,
    ui: (
      <CreateEditWebhookDialog
        open
        onClose={vi.fn()}
        onSubmit={vi.fn()}
        webhook={{
          id: "wh-1",
          name: "ops",
          url: WEBHOOK_URL,
          events: ["error.occurred"],
          is_active: true,
          headers: { Authorization: SECRET },
        }}
      />
    ),
  },
  {
    name: "gateway webhook URL in Send a test",
    blocks: 1,
    ui: (
      <SendTestDialog
        open
        webhooks={[{ id: "wh-1", name: "ops", url: WEBHOOK_URL }]}
        onClose={vi.fn()}
        onSend={vi.fn()}
      />
    ),
  },
  {
    name: "code agent environment value and pasted .env",
    blocks: 2,
    ui: (
      <CodeEnvValues
        names={["MONGO_URI"]}
        values={{ MONGO_URI: SECRET }}
        onValues={vi.fn()}
        extra={[]}
        onExtra={vi.fn()}
      />
    ),
    show: pasteEnv,
  },
  {
    name: "repository environment value and pasted .env",
    blocks: 2,
    ui: (
      <EnvValueRows
        values={[{ name: "MONGO_URI", value: SECRET }]}
        onValues={vi.fn()}
        files={[]}
        onFiles={vi.fn()}
        onEgress={vi.fn()}
      />
    ),
    show: pasteEnv,
  },
  {
    name: "build drawer environment values",
    blocks: 1,
    ui: <DrawerEnvValues envText={`MONGO_URI=${SECRET}`} onEnvText={vi.fn()} />,
  },
  {
    name: "connected agent environment value and pasted .env",
    blocks: 2,
    ui: (
      <AgentEnvValues
        agentId="agent-1"
        agent={{ id: "agent-1", activeVersionId: "v2", activeVersionNumber: 2 }}
        canEdit
      />
    ),
    show: () => {
      type(screen.getByTestId("agent-env-value-MONGO_URI"));
      pasteEnv();
    },
  },
  {
    name: "environment value to update",
    blocks: 1,
    ui: (
      <RefusedValuesForm
        canEdit
        build={{
          status: "idle",
          updateValues: vi.fn(),
          valuesToFix: [
            { name: "MONGO_URI", reason: "rejected", kind: "value" },
          ],
        }}
      />
    ),
    show: () => type(screen.getByPlaceholderText("New value for MONGO_URI")),
  },
  {
    name: "sensitive multi-line build input",
    blocks: 1,
    ui: (
      <BuildMissingInputForm
        envId="env-1"
        inputRequest={{
          fields: [
            { key: "login", label: "Login", kind: "text", sensitive: true },
          ],
        }}
      />
    ),
    show: () => type(screen.getByTestId("missing-input-field-login")),
  },
  {
    name: "missing build environment value",
    blocks: 1,
    ui: (
      <BuildMissingInputForm
        envId="env-1"
        inputRequest={{
          fields: [
            {
              key: "MONGO_URI",
              label: "MONGO_URI",
              kind: "env_var",
              sensitive: false,
            },
          ],
        }}
      />
    ),
    show: () => type(screen.getByTestId("missing-input-field-MONGO_URI")),
  },
  {
    name: "build question environment value",
    blocks: 1,
    ui: (
      <BuildQuestionCard
        question={{
          question_id: "q-1",
          type: "supply_missing_env_var",
          subject: "MONGO_URI",
        }}
        onAnswer={vi.fn()}
        onAnswerSecret={vi.fn()}
        onStop={vi.fn()}
      />
    ),
    show: () => type(screen.getByLabelText("MONGO_URI")),
  },
  {
    name: "Cloud Storage service account",
    blocks: 1,
    ui: (
      <CloudStorageCredentials
        {...wizardStep}
        data={{
          credentials: { sub_platform: "gcs", service_account_json: SECRET },
        }}
      />
    ),
  },
  {
    name: "Pub/Sub service account",
    blocks: 1,
    ui: (
      <MessageQueueCredentials
        {...wizardStep}
        data={{ credentials: { sub_platform: "pubsub" } }}
      />
    ),
    show: () => type(screen.getByLabelText(/Service Account JSON/)),
  },
  {
    name: "deployment variable after Show",
    blocks: 1,
    ui: <MaskedValue name="MONGO_URI" value={SECRET} />,
    show: () => fireEvent.click(screen.getByRole("button", { name: /^Show/ })),
  },
  {
    name: "sandbox command environment value",
    blocks: 1,
    ui: (
      <RunOptions
        id="run-options"
        options={{
          cwd: "",
          env: [{ id: "env-1", key: "MONGO_URI", value: SECRET }],
        }}
        errors={{}}
        onChange={vi.fn()}
      />
    ),
  },
];

// Every input whose value, and every element whose own text, has the secret.
const secretHolders = () =>
  [...document.body.querySelectorAll("*")].filter(
    (element) =>
      String(element.value ?? "").includes(SECRET) ||
      [...element.childNodes].some(
        (node) =>
          node.nodeType === Node.TEXT_NODE && node.data.includes(SECRET),
      ),
  );

describe("Replay masking on credential dialogs and forms", () => {
  it("marks the recovery codes grid as replay-blocked", () => {
    render(
      <RecoveryCodesDialog
        open
        codes={["ABCD-1234", "EFGH-5678"]}
        onClose={vi.fn()}
      />,
    );

    const codeEl = screen.getByText("ABCD-1234");
    const blockedAncestor = codeEl.closest(
      `[data-sentry-block].${REPLAY_BLOCK_CLASS}`,
    );
    expect(blockedAncestor).not.toBeNull();
  });

  it("marks TOTP QR code and manual secret as replay-blocked", async () => {
    render(<TotpSetupDialog open onClose={vi.fn()} onSuccess={vi.fn()} />);

    const secretEl = await screen.findByText("JBSWY3DPEHPK3PXP");
    expect(
      secretEl.closest(
        `[data-sentry-block].${REPLAY_BLOCK_CLASS}.${AUTH_REPLAY_MASK_CLASS}`,
      ),
    ).not.toBeNull();

    const qrImg = screen.getByAltText("TOTP QR Code");
    expect(
      qrImg.closest(`[data-sentry-block].${REPLAY_BLOCK_CLASS}`),
    ).not.toBeNull();
  });

  it("marks one-time gateway key display as replay-blocked when revealed", () => {
    render(
      <OneTimeKeyReveal
        reveal={{
          name: "checkout-service",
          secret: "fi_gw_test_one_time_secret_12345",
        }}
        gatewayId="gw-1"
        baseUrl="https://gw.example.com"
        onClose={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Show key" }));
    const secretEl = screen.getByText("fi_gw_test_one_time_secret_12345");
    expect(
      secretEl.closest(
        `[data-sentry-block].${REPLAY_BLOCK_CLASS}.${AUTH_REPLAY_MASK_CLASS}`,
      ),
    ).not.toBeNull();
  });

  it("marks CreateSecretModal secret input as password and replay-blocked", () => {
    render(<CreateSecretModal open onClose={vi.fn()} />);

    const secretInput = screen.getByPlaceholderText("Enter key");
    expect(secretInput).toHaveAttribute("type", "password");
    expect(
      secretInput.closest(
        `[data-sentry-block].${REPLAY_BLOCK_CLASS}.${AUTH_REPLAY_MASK_CLASS}`,
      ),
    ).not.toBeNull();
  });

  it("marks APIKeyForm plain-text and JSON inputs as replay-blocked", () => {
    const { container, rerender } = render(<ApiKeyFormHarness />);
    const input = container.querySelector("input");
    expect(
      input?.closest(`[data-sentry-block].${REPLAY_BLOCK_CLASS}`),
    ).not.toBeNull();

    rerender(<ApiKeyFormHarness isJsonKey />);
    const editor = screen.getByTestId("code-editor");
    expect(
      editor.closest(`[data-sentry-block].${REPLAY_BLOCK_CLASS}`),
    ).not.toBeNull();
  });

  it.each(READABLE_SECRETS)("blocks $name", ({ blocks, ui, show }) => {
    useAlertStore.setState({
      selectedProject: "project-1",
      alertType: "count_of_errors",
      openSheetView: null,
    });
    render(ui);
    show?.();

    const holders = secretHolders();
    expect(holders.length).toBeGreaterThanOrEqual(blocks);
    const found = holders.map((element) => element.closest(BLOCKED));
    expect(found).not.toContain(null);
    expect(new Set(found).size).toBe(blocks);
  });
});

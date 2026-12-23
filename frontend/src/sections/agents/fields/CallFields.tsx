import {
  Box,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
  type SxProps,
  type Theme,
} from "@mui/material";
import type {
  ComponentType,
  CSSProperties,
  ReactNode,
  RefAttributes,
} from "react";
import {
  useWatch,
  type Control,
  type UseFormClearErrors,
  type UseFormSetValue,
  type UseFormTrigger,
} from "react-hook-form";
import { pinCodeOptions } from "src/components/agent-definitions/helper";
import { FormSearchSelectFieldControl } from "src/components/FromSearchSelectField";
import ImageJs from "src/components/image";
import SwitchField from "src/components/Switch/SwitchField";
import CustomTooltip from "src/components/tooltip";
import type { AgentFormValues } from "../agentDefinitionSchema";
import CallDirectionField from "../CallDirectionField";
import {
  TARGET_SPEAKS_FIRST_COPY,
  VOICE_TRANSPORT,
  VOICE_TRANSPORT_COPY,
} from "../constants";

const Image: ComponentType<
  RefAttributes<HTMLSpanElement> & {
    src: string;
    width: string;
    wrapperProps: { style: CSSProperties };
  }
> = ImageJs;

const SettingCopy = ({
  title,
  description,
}: {
  title: string;
  description: string;
}) => (
  <Box display="flex" flexDirection="column">
    <Typography
      typography="s1"
      fontWeight="fontWeightMedium"
      color="text.primary"
    >
      {title}
    </Typography>
    <Typography
      typography="s2_1"
      fontWeight="fontWeightRegular"
      color="text.secondary"
    >
      {description}
    </Typography>
  </Box>
);

interface CallTransportFieldProps {
  control: Control<AgentFormValues>;
  setValue: UseFormSetValue<AgentFormValues>;
  clearErrors: UseFormClearErrors<AgentFormValues>;
  /** The phone number's fields, shown while calls are placed by phone. */
  children: ReactNode;
}

export function CallTransportField({
  control,
  setValue,
  clearErrors,
  children,
}: CallTransportFieldProps) {
  const transport =
    useWatch({ control, name: "voiceTransport" }) || VOICE_TRANSPORT.WEBRTC;
  const { title, description } = VOICE_TRANSPORT_COPY[transport];
  return (
    <>
      <Box
        display="flex"
        justifyContent="space-between"
        alignItems="center"
        gap={2}
        border="1px solid"
        borderColor="background.neutral"
        borderRadius="8px !important"
        bgcolor="background.neutral"
        p={1.5}
      >
        <SettingCopy title={title} description={description} />
        <ToggleButtonGroup
          value={transport}
          exclusive
          size="small"
          onChange={(_, value) => {
            if (!value) return;
            setValue("voiceTransport", value, { shouldDirty: true });
            if (value === VOICE_TRANSPORT.WEBRTC) {
              clearErrors(["countryCode", "contactNumber"]);
            }
          }}
        >
          <ToggleButton value={VOICE_TRANSPORT.WEBRTC}>
            {VOICE_TRANSPORT_COPY[VOICE_TRANSPORT.WEBRTC].label}
          </ToggleButton>
          <ToggleButton value={VOICE_TRANSPORT.TELEPHONY}>
            {VOICE_TRANSPORT_COPY[VOICE_TRANSPORT.TELEPHONY].label}
          </ToggleButton>
        </ToggleButtonGroup>
      </Box>
      {transport === VOICE_TRANSPORT.TELEPHONY && children}
    </>
  );
}

const countryCodeOptions = pinCodeOptions.map(
  ({ label, value, countryFlag }) => {
    const text = `${label} (+${value})`;
    return {
      label: text.length > 20 ? `${label.slice(0, 13)}... (+${value})` : text,
      value,
      component: (
        <Box
          sx={{
            py: 1,
            pr: 1,
            display: "flex",
            flexDirection: "row",
            width: "100%",
            alignItems: "center",
            justifyContent: "space-between",
          }}
        >
          <Box display="flex" alignItems="center" gap={1}>
            <Image
              src={countryFlag}
              width="20px"
              wrapperProps={{
                style: { display: "flex", alignItems: "center" },
              }}
            />
            <Typography
              variant="body2"
              maxWidth="100px"
              noWrap
              textOverflow="ellipsis"
            >
              {label}
            </Typography>
          </Box>
          <Typography variant="body2" fontWeight="fontWeightRegular">
            +{value}
          </Typography>
        </Box>
      ),
    };
  },
);

interface CountryCodeFieldProps {
  control: Control<AgentFormValues>;
  placeholder: string;
  required?: boolean;
  fullWidth?: boolean;
  sx?: SxProps<Theme>;
}

export const CountryCodeField = ({
  control,
  ...rest
}: CountryCodeFieldProps) => (
  <FormSearchSelectFieldControl
    control={control}
    fieldName="countryCode"
    label="Country Code"
    size="small"
    options={countryCodeOptions}
    {...rest}
  />
);

interface CallDirectionFieldsProps {
  control: Control<AgentFormValues>;
  setValue: UseFormSetValue<AgentFormValues>;
  trigger: UseFormTrigger<AgentFormValues>;
  noteSx?: SxProps<Theme>;
}

/** Who places the call, and which side speaks first once it connects. */
export function CallDirectionFields({
  control,
  setValue,
  trigger,
  noteSx,
}: CallDirectionFieldsProps) {
  const [inbound, provider] = useWatch({
    control,
    name: ["inbound", "provider"],
  });
  const outboundLocked = provider === "others";
  return (
    <>
      <CallDirectionField
        inbound={Boolean(inbound)}
        outboundLocked={outboundLocked}
        onChange={(nextInbound: boolean) => {
          setValue("inbound", nextInbound, { shouldDirty: true });
          trigger(["apiKey", "assistantId"]);
        }}
      />
      {outboundLocked && (
        <Typography
          typography="s2_1"
          fontWeight="fontWeightRegular"
          color="text.secondary"
          sx={noteSx}
        >
          Outbound is not supported for the Others provider. This agent uses
          your own endpoint, which we can only receive calls into.
        </Typography>
      )}
      <Box
        display="flex"
        justifyContent="space-between"
        alignItems="center"
        border="1px solid"
        borderColor="background.neutral"
        borderRadius="8px !important"
        p={1.5}
      >
        <SettingCopy
          title={TARGET_SPEAKS_FIRST_COPY.title}
          description={TARGET_SPEAKS_FIRST_COPY.description}
        />
        <CustomTooltip
          show={true}
          title={TARGET_SPEAKS_FIRST_COPY.tooltip}
          placement="bottom"
          arrow
          size="small"
          type="black"
        >
          <Box>
            <SwitchField
              control={control}
              fieldName="targetSpeaksFirst"
              label=""
              labelPlacement="end"
              onChange={undefined}
            />
          </Box>
        </CustomTooltip>
      </Box>
    </>
  );
}

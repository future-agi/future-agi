import type { ReactNode } from "react";
import { alpha } from "@mui/material/styles";
import { Box, ButtonBase, Stack, Switch, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import SoonTag from "../../../components/SoonTag";
import { ROW_BOX_SX, T12, chipSx, focusRing } from "../../drawerStyles";
import { HintLine } from "./formText";

/** A chip that picks one value: Voice or Chat, Public or Private. */
export function ChipToggle({
  label,
  icon,
  on,
  onClick,
  soon = false,
  fullWidth = false,
}: {
  label?: ReactNode;
  icon?: string;
  on?: boolean;
  onClick?: () => void;
  soon?: boolean;
  fullWidth?: boolean;
}) {
  return (
    <ButtonBase
      aria-pressed={on}
      disabled={soon}
      onClick={onClick}
      sx={{
        ...chipSx(on),
        justifyContent: "flex-start",
        ...(fullWidth && { width: "100%" }),
        "&.Mui-focusVisible": focusRing,
      }}
    >
      {icon && (
        <Iconify
          icon={icon}
          width={13}
          sx={{ color: on ? "text.primary" : "text.secondary" }}
        />
      )}
      <Box component="span" sx={{ color: soon ? "text.disabled" : "inherit" }}>
        {label}
      </Box>
      {soon && <SoonTag />}
    </ButtonBase>
  );
}

/** Two or more short options in a 28px track, as Web or Phone. */
export function SegmentedToggle<Value extends string>({
  value,
  onChange,
  options,
  label,
}: {
  value?: Value;
  onChange: (value: Value) => void;
  options: { value: Value; label: ReactNode; soon?: boolean }[];
  label?: string;
}) {
  return (
    <Stack
      direction="row"
      role="group"
      aria-label={label}
      spacing={0.25}
      sx={{
        p: "2px",
        borderRadius: "6px",
        bgcolor: "action.hover",
        width: "fit-content",
        flexShrink: 0,
        alignSelf: "flex-start",
      }}
    >
      {options.map((o) => {
        const on = value === o.value;
        return (
          <ButtonBase
            key={o.value}
            aria-pressed={on}
            disabled={o.soon}
            onClick={() => onChange(o.value)}
            sx={{
              height: 24,
              px: 1.25,
              gap: 0.75,
              borderRadius: "4px",
              fontSize: 11,
              lineHeight: "22px",
              fontWeight: 500,
              color: on ? "text.primary" : "text.secondary",
              bgcolor: on ? "background.paper" : "transparent",
              boxShadow: (t) =>
                on ? `0 0 0 1px ${t.palette.divider}` : "none",
              "&:hover": { color: "text.primary" },
              "&.Mui-disabled": { color: "text.disabled" },
              "&.Mui-focusVisible": focusRing,
            }}
          >
            {o.label}
            {o.soon && <SoonTag sx={{ height: 18 }} />}
          </ButtonBase>
        );
      })}
    </Stack>
  );
}

/** A bordered row with a title, a line and a switch at the end. */
export function ToggleRow({
  title,
  body,
  hint,
  checked,
  onChange,
  disabled = false,
  soon = false,
}: {
  title?: string;
  body?: ReactNode;
  hint?: string;
  checked?: boolean;
  onChange?: (checked: boolean) => void;
  disabled?: boolean;
  soon?: boolean;
}) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.5}
      sx={{ ...ROW_BOX_SX, px: 1.75, py: 1.25 }}
    >
      <Box flex={1} minWidth={0}>
        <Typography sx={{ ...T12, fontWeight: 600 }}>{title}</Typography>
        {body && (
          <Typography sx={{ ...T12, color: "text.secondary", mt: 0.25 }}>
            <HintLine text={body} hint={hint} />
          </Typography>
        )}
      </Box>
      {soon && <SoonTag />}
      <Switch
        size="small"
        checked={!!checked}
        disabled={disabled || soon}
        onChange={(e) => onChange?.(e.target.checked)}
        inputProps={{ "aria-label": title }}
      />
    </Stack>
  );
}

/** A radio card: an icon, a label, a short line, and a check when picked. */
export function WhereOption({
  icon,
  label,
  short,
  hint,
  on,
  onClick,
  soon = false,
}: {
  icon: string;
  label?: string;
  short?: ReactNode;
  hint?: string;
  on?: boolean;
  onClick?: () => void;
  soon?: boolean;
}) {
  return (
    <ButtonBase
      role="radio"
      aria-checked={on}
      aria-label={label}
      disabled={soon}
      onClick={onClick}
      sx={{
        display: "flex",
        alignItems: "flex-start",
        gap: 1.25,
        px: 1.5,
        py: 1.25,
        textAlign: "left",
        borderRadius: "6px",
        border: "1px solid",
        borderColor: on ? "text.primary" : "divider",
        bgcolor: (t) =>
          on ? alpha(t.palette.text.primary, 0.08) : "transparent",
        "&.Mui-focusVisible": focusRing,
      }}
    >
      <Iconify
        icon={icon}
        width={14}
        sx={{ color: "text.secondary", mt: 0.25, flexShrink: 0 }}
      />
      <Box flex={1} minWidth={0}>
        <Typography sx={{ ...T12, fontWeight: 600 }}>{label}</Typography>
        <Typography
          component="div"
          sx={{ ...T12, color: "text.secondary", mt: 0.25 }}
        >
          <HintLine text={short} hint={hint} />
        </Typography>
      </Box>
      {soon ? (
        <SoonTag />
      ) : (
        <Iconify
          icon={on ? "solar:check-circle-bold" : "solar:circle-linear"}
          width={14}
          sx={{ color: on ? "text.primary" : "text.disabled", flexShrink: 0 }}
        />
      )}
    </ButtonBase>
  );
}

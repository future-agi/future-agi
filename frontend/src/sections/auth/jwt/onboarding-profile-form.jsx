import React, { useEffect } from "react";
import PropTypes from "prop-types";
import { Controller, useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import {
  Button,
  Head,
  Ic,
  LinkBtn,
  RHFField,
} from "src/sections/auth/signal/parts";
import { AVAILABLE_ROLES, DEFAULT_ROLES, GOALS_LIST } from "./constants";
import { userDataSchema } from "./zodSchema";

export default function OnboardingProfileForm({
  initialData,
  activeStep,
  setActiveStep,
  saveUserData,
  isSavingUserData,
  onRoleContinue,
}) {
  const customRole = !DEFAULT_ROLES.includes(initialData.role);
  // The first successful read seeds this wizard's draft; refetches must not reset it.
  const userForm = useForm({
    resolver: zodResolver(userDataSchema),
    defaultValues: {
      role: customRole ? "" : initialData.role || "",
      customRole: customRole ? initialData.role || "" : "",
      goals: GOALS_LIST.map((goal) =>
        (initialData.goals ?? []).some(
          (g) => g.toLowerCase() === goal.label.toLowerCase(),
        ),
      ),
    },
  });
  const customRoleValue = userForm.watch("customRole");
  const roleValue = userForm.watch("role");

  useEffect(() => {
    if (customRoleValue) {
      userForm.setValue("role", "");
    }
  }, [customRoleValue, userForm]);

  useEffect(() => {
    if (roleValue) {
      userForm.setValue("customRole", "");
    }
  }, [roleValue, userForm]);

  const onSubmitUserData = (data, isSkipped = false) => {
    if (isSavingUserData) {
      return;
    }
    saveUserData({
      role: data.customRole || data.role,
      goals: isSkipped
        ? []
        : GOALS_LIST.filter((_, index) => data.goals[index]).map(
            (goal) => goal.label,
          ),
    });
  };

  switch (activeStep) {
    case 0:
      return (
        <>
          <Head
            title="What’s your role?"
            sub="Select the job title you most identify with."
          />
          <Controller
            name="role"
            control={userForm.control}
            render={({ field, fieldState: { error } }) => (
              <div className="sg-field">
                <div
                  className="sg-opts"
                  role="radiogroup"
                  aria-label="Your role"
                >
                  {AVAILABLE_ROLES.map((r) => (
                    <label
                      key={r.value}
                      className={`sg-opt ${field.value === r.value ? "on" : ""}`}
                    >
                      <input
                        type="radio"
                        name={field.name}
                        value={r.value}
                        checked={field.value === r.value}
                        onChange={() => field.onChange(r.value)}
                      />
                      <span className="sg-radio" />
                      {r.label}
                    </label>
                  ))}
                </div>
                {error && <div className="sg-help err">{error.message}</div>}
              </div>
            )}
          />
          <RHFField
            control={userForm.control}
            name="customRole"
            label="Don’t see your role?"
            placeholder="Tell us about your role"
          />
          <Button
            disabled={!roleValue && !customRoleValue}
            onClick={() => {
              onRoleContinue?.(customRoleValue || roleValue);
              setActiveStep(1);
            }}
          >
            Continue
          </Button>
        </>
      );

    case 1:
      return (
        <>
          <Head title="Tell us about your goals" sub="Pick all that apply." />
          <div className="sg-opts">
            {GOALS_LIST.map((goal, index) => (
              <Controller
                key={goal.id}
                name={`goals.${index}`}
                control={userForm.control}
                render={({ field }) => (
                  <label className={`sg-opt goal ${field.value ? "on" : ""}`}>
                    <input
                      type="checkbox"
                      name={field.name}
                      checked={!!field.value}
                      onChange={(e) => field.onChange(e.target.checked)}
                    />
                    <span className="sg-box">{Ic.tick(9)}</span>
                    <div>
                      <b>{goal.label}</b>
                      <span className="d">{goal.description}</span>
                    </div>
                  </label>
                )}
              />
            ))}
          </div>
          <Button
            busy={isSavingUserData}
            busyLabel="Saving"
            disabled={!roleValue && !customRoleValue}
            onClick={userForm.handleSubmit((data) =>
              onSubmitUserData(data, false),
            )}
          >
            Continue
          </Button>
          <p className="sg-foot sg-center">
            <LinkBtn
              disabled={isSavingUserData}
              onClick={userForm.handleSubmit((data) =>
                onSubmitUserData(data, true),
              )}
            >
              Skip for now
            </LinkBtn>
          </p>
        </>
      );

    default:
      return null;
  }
}

OnboardingProfileForm.propTypes = {
  initialData: PropTypes.shape({
    role: PropTypes.string,
    goals: PropTypes.arrayOf(PropTypes.string),
  }).isRequired,
  activeStep: PropTypes.number.isRequired,
  setActiveStep: PropTypes.func.isRequired,
  saveUserData: PropTypes.func.isRequired,
  isSavingUserData: PropTypes.bool.isRequired,
  // Optional: called with the chosen role when the role step continues.
  onRoleContinue: PropTypes.func,
};

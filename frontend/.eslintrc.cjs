const queryPlugin = require("@tanstack/eslint-plugin-query");
const a11yPlugin = require("eslint-plugin-jsx-a11y");

// `yarn lint:changed` fails on any warning a change adds, so a warning is
// enough to keep new problems out. As errors, the ones already in a file would
// block every commit that touches it.
const asWarnings = (rules) =>
  Object.fromEntries(
    Object.entries(rules).map(([name, setting]) => {
      const [level, ...options] = [setting].flat();
      return [name, level === "off" ? setting : ["warn", ...options]];
    }),
  );

module.exports = {
  env: {
    browser: true,
    es2021: true,
  },
  ignorePatterns: ["**/*.d.ts", "src/generated/**"],
  extends: [
    "eslint:recommended",
    "plugin:react/recommended",
    "plugin:react-hooks/recommended",
    "plugin:storybook/recommended",
  ],
  overrides: [
    {
      files: ["**/*.ts", "**/*.tsx"],
      parser: "@typescript-eslint/parser",
      extends: ["plugin:@typescript-eslint/eslint-recommended"],
      plugins: ["@typescript-eslint"],
      rules: {
        "no-unused-vars": "off",
        "@typescript-eslint/no-unused-vars": [
          "warn",
          {
            argsIgnorePattern: "^_",
            varsIgnorePattern: "^(_|React$)",
            ignoreRestSiblings: true,
          },
        ],
        "react/prop-types": "off",
      },
    },
    {
      env: {
        node: true,
      },
      files: [".eslintrc.{js,cjs}"],
      parserOptions: {
        sourceType: "script",
      },
    },
  ],
  parserOptions: {
    ecmaVersion: "latest",
    sourceType: "module",
  },
  plugins: [
    "react",
    "react-refresh",
    "react-hooks",
    "@tanstack/query",
    "jsx-a11y",
    "unused-imports",
  ],
  settings: {
    // Without this the click rules skip a clickable Box or Stack, which is what
    // most of the clickable elements here are.
    "jsx-a11y": {
      components: { Box: "div", Stack: "div" },
      polymorphicPropName: "component",
      polymorphicAllowList: ["Box", "Stack"],
    },
    react: {
      version: "detect",
    },
  },
  rules: {
    ...asWarnings(queryPlugin.configs.recommended.rules),
    ...asWarnings(a11yPlugin.configs.recommended.rules),
    // Our own components take a `role` that isn't an ARIA role (StatusBadge).
    "jsx-a11y/aria-role": ["warn", { ignoreNonDOM: true }],
    // A dialog's first field takes the focus on purpose.
    "jsx-a11y/no-autofocus": ["warn", { ignoreNonDOM: true }],
    "jsx-a11y/label-has-associated-control": [
      "warn",
      {
        controlComponents: [
          "Checkbox",
          "InputBase",
          "OutlinedInput",
          "Radio",
          "Select",
          "Switch",
          "TextField",
        ],
        depth: 5,
      },
    ],
    // A tooltip's span takes focus so the keyboard can read it, and so does a
    // scroll area, which then needs a role and a name.
    "jsx-a11y/no-noninteractive-tabindex": [
      "warn",
      {
        tags: ["span"],
        roles: ["tabpanel", "region", "group", "separator"],
        allowExpressionValues: true,
      },
    ],
    "unused-imports/no-unused-imports": [
      "warn",
      {
        argsIgnorePattern: "^_",
        varsIgnorePattern: "^(_|React$)",
        ignoreRestSiblings: true,
      },
    ],
    "react/react-in-jsx-scope": "off",
    "react/jsx-uses-react": "off",
    "react/no-children-prop": "off",
    "no-unused-vars": [
      "warn",
      {
        argsIgnorePattern: "^_",
        varsIgnorePattern: "^(_|React$)",
        ignoreRestSiblings: true,
      },
    ],
    "no-useless-catch": "warn",
    "no-console": process.env.NODE_ENV === "production" ? "error" : "warn",
    "react-refresh/only-export-components": "warn",
    "react-hooks/exhaustive-deps": "warn",
    "prefer-const": "warn",
    "no-var": "error",
    // Additional security and performance rules
    "no-eval": "error",
    "no-implied-eval": "error",
    "no-new-func": "error",
    "no-script-url": "error",
  },
};

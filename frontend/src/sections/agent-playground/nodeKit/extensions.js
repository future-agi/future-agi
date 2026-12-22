// Reusable widgets and actions that templates name in `ui_schema`. Imported
// once by SchemaConfigForm so every generic drawer can resolve them.
import { registerWidget } from "./widgets";
import lazyWidget from "./widgets/lazyWidget";
import { VariableRefWidget } from "./widgets/variableRef";

registerWidget("variable-ref", VariableRefWidget);
registerWidget(
  "eval-picker",
  lazyWidget(() => import("./widgets/EvalPickerWidget")),
);

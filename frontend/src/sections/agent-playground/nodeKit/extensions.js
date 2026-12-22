// Reusable widgets and actions that templates name in `ui_schema`. Imported
// once by SchemaConfigForm so every generic drawer can resolve them.
import { registerWidget } from "./widgets";
import { VariableRefWidget } from "./widgets/variableRef";

registerWidget("variable-ref", VariableRefWidget);

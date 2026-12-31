# Langfuse SDK spans show tokens and cost

Spans that the Langfuse SDK sends to the OpenTelemetry address now show their
type, model, token counts, cost, input, output, tags and metadata. Until now they
showed the type **unknown**, 0 tokens and **$0.00**.

This applies to spans received after the update; stored spans are not changed.
Token and cost charts of a project that receives such spans rise from that moment
on, and an alert on tokens or cost can fire although the application did not
change. Check the thresholds of those alerts when you update.

The amount of data counted for usage and for plan limits does not change. A
Langfuse span is measured as it was sent. The attributes added for the display
are not counted.

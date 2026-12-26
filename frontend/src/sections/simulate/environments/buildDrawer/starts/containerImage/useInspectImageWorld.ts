import { useMutation } from "@tanstack/react-query";
import type { UseFormReturn } from "react-hook-form";
import { inspectImageWorld } from "src/api/simulate-environments/containerImageWorlds";
import { clearActiveWorldId, writeActiveWorldId } from "./activeImageWorld";
import type { ImageWorld } from "./imageWorldRules";
import {
  type ImageWorldFormValues,
  buildInspectRequest,
} from "./imageWorldFormSchema";

/**
 * Inspects the image the form describes. The request is read from the form as
 * it is sent, not passed to `mutate`, so the registry token never sits in the
 * mutation cache.
 */
export function useInspectImageWorld({
  getValues,
  setValue,
}: UseFormReturn<ImageWorldFormValues>) {
  return useMutation<ImageWorld>({
    mutationFn: () => inspectImageWorld(buildInspectRequest(getValues())),
    // Kept even when the person left meanwhile: reopening continues from it.
    onSuccess: (world) => writeActiveWorldId(world.id),
    onError: clearActiveWorldId,
    onSettled: () => {
      setValue("registryUsername", "");
      setValue("registryToken", "");
    },
    // Offline, it fails at once rather than holding the form until there is a network.
    networkMode: "always",
    meta: { errorHandled: true },
  });
}

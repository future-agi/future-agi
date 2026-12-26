import { useEffect } from "react";
import { useParams } from "react-router-dom";

interface HookPageProps<Result> {
  useSubject: (envId: string) => Result;
  onRender: (result: Result) => void;
}

/** A page that only runs the hook under test, for the environment in its URL. */
export default function HookPage<Result>({
  useSubject,
  onRender,
}: HookPageProps<Result>) {
  const { envId = "" } = useParams();
  const result = useSubject(envId);
  useEffect(() => onRender(result));
  return null;
}

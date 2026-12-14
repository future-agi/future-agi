import { useEffect, useState } from "react";
import { logger } from "src/utils/logger";

const read = (key) => {
  if (!key) return undefined;
  try {
    const raw = window.sessionStorage.getItem(key);
    return raw == null ? undefined : JSON.parse(raw);
  } catch (error) {
    logger.error(`Failed to read session key: ${key}`, error);
    return undefined;
  }
};

export default function useSessionState(key, initial) {
  const [value, setValue] = useState(() => {
    const restored = read(key);
    if (restored !== undefined) return restored;
    return typeof initial === "function" ? initial() : initial;
  });
  useEffect(() => {
    if (!key) return;
    try {
      if (value == null) window.sessionStorage.removeItem(key);
      else window.sessionStorage.setItem(key, JSON.stringify(value));
    } catch (error) {
      logger.error(`Failed to write session key: ${key}`, error);
    }
  }, [key, value]);
  return [value, setValue];
}

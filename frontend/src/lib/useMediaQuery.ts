"use client";

import { useCallback, useSyncExternalStore } from "react";

/**
 * Subscribe to a CSS media query. `serverValue` is used during SSR and hydration, so the
 * first paint matches the most likely client layout (desktop for the workstation).
 */
export function useMediaQuery(query: string, serverValue = true): boolean {
  const subscribe = useCallback(
    (onChange: () => void) => {
      const media = window.matchMedia(query);
      media.addEventListener("change", onChange);
      return () => media.removeEventListener("change", onChange);
    },
    [query],
  );
  return useSyncExternalStore(
    subscribe,
    () => window.matchMedia(query).matches,
    () => serverValue,
  );
}

/** Tailwind `lg` breakpoint: the split-pane layout starts at 1024 px. */
export const DESKTOP_QUERY = "(min-width: 1024px)";

export interface PortalRoute {
  path: `/${string}`;
  title: string;
  /** Program 1 phase that delivers the page. */
  phase: 1 | 2 | 3 | 4;
}

/**
 * Pages planned for the static-first portal. App.jsx does not mount these yet:
 * it still serves the current explorer at "/" and redirects every other path.
 */
export const PORTAL_ROUTES = {
  overview: { path: "/", title: "Overview", phase: 1 },
  lakeChemistry: { path: "/lake/chemistry", title: "Lake chemistry", phase: 1 },
  lakeProbe: { path: "/lake/probe", title: "Lake probe profiles", phase: 1 },
  streamChemistry: { path: "/streams/chemistry", title: "Stream chemistry", phase: 1 },
  streamProbe: { path: "/streams/probe", title: "Stream probe", phase: 1 },
  corrections: { path: "/corrections", title: "Data corrections", phase: 1 },
  hydrology: { path: "/hydrology", title: "Flow and rain", phase: 2 },
  trends: { path: "/trends", title: "Long-term trends", phase: 2 },
  models: { path: "/models", title: "Phosphorus models", phase: 4 },
} as const satisfies Record<string, PortalRoute>;

export type PortalRouteId = keyof typeof PORTAL_ROUTES;
export type PortalPath = (typeof PORTAL_ROUTES)[PortalRouteId]["path"];

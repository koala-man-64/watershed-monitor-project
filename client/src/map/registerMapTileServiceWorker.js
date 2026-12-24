import { trackException } from "../utils/telemetry";

export async function registerMapTileServiceWorker() {
  if (import.meta.env.MODE === "test") {
    return null;
  }

  const navigatorImpl = globalThis.navigator;
  if (!navigatorImpl?.serviceWorker) {
    return null;
  }

  const baseUrl = import.meta.env.BASE_URL;
  const serviceWorkerUrl = new URL(
    `${baseUrl.replace(/\/$/, "")}/sw.js`,
    globalThis.location?.origin || "http://localhost"
  ).toString();

  try {
    return await navigatorImpl.serviceWorker.register(serviceWorkerUrl);
  } catch (error) {
    trackException(error, {
      component: "registerMapTileServiceWorker",
      serviceWorkerUrl,
    });
    return null;
  }
}

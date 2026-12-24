import { registerMapTileServiceWorker } from "./registerMapTileServiceWorker";
import { trackException } from "../utils/telemetry";

vi.mock("../utils/telemetry", () => ({
  trackException: vi.fn(),
}));

describe("registerMapTileServiceWorker", () => {
  const originalNavigator = global.navigator;
  const originalLocation = global.location;

  function setGlobalValue(name, value) {
    Object.defineProperty(global, name, {
      configurable: true,
      value,
      writable: true,
    });
  }

  beforeEach(() => {
    vi.clearAllMocks();
    setGlobalValue("location", { origin: "https://example.test" });
  });

  afterAll(() => {
    setGlobalValue("navigator", originalNavigator);
    setGlobalValue("location", originalLocation);
  });

  test("does nothing in tests", async () => {
    vi.stubEnv("MODE", "test");
    setGlobalValue("navigator", {
      serviceWorker: {
        register: vi.fn(),
      },
    });

    await expect(registerMapTileServiceWorker()).resolves.toBeNull();
    expect(trackException).not.toHaveBeenCalled();
  });

  test("registers the service worker in development", async () => {
    vi.stubEnv("MODE", "development");
    const registration = { scope: "https://example.test/" };
    setGlobalValue("navigator", {
      serviceWorker: {
        register: vi.fn().mockResolvedValue(registration),
      },
    });

    await expect(registerMapTileServiceWorker()).resolves.toBe(registration);
    expect(global.navigator.serviceWorker.register).toHaveBeenCalledWith(
      "https://example.test/sw.js"
    );
  });

  test("registers the service worker in production", async () => {
    vi.stubEnv("MODE", "production");
    vi.stubEnv("BASE_URL", "/nwmiws/");
    const registration = { scope: "https://example.test/nwmiws/" };
    setGlobalValue("navigator", {
      serviceWorker: {
        register: vi.fn().mockResolvedValue(registration),
      },
    });

    await expect(registerMapTileServiceWorker()).resolves.toBe(registration);
    expect(global.navigator.serviceWorker.register).toHaveBeenCalledWith(
      "https://example.test/nwmiws/sw.js"
    );
  });

  test("swallows registration failures after tracking them", async () => {
    vi.stubEnv("MODE", "production");
    const failure = new Error("register failed");
    setGlobalValue("navigator", {
      serviceWorker: {
        register: vi.fn().mockRejectedValue(failure),
      },
    });

    await expect(registerMapTileServiceWorker()).resolves.toBeNull();
    expect(trackException).toHaveBeenCalledWith(
      failure,
      expect.objectContaining({
        component: "registerMapTileServiceWorker",
      })
    );
  });
});

/// <reference types="vite/client" />

interface ImportMetaEnv {
  readonly VITE_PUBLIC_DATA_REVALIDATE_AFTER_MS?: string;
  readonly VITE_PRIMARY_DATA_BLOB?: string;
  readonly VITE_INFO_DATA_BLOB?: string;
  readonly VITE_LOCATIONS_DATA_BLOB?: string;
}

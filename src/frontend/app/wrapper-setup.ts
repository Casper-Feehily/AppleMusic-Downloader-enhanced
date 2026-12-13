import { useEffect, useRef, useState } from "react";
import { apiUrl, DEFAULT_WRAPPER_URL, getWrapperStatus, isWrapperSetupBusy } from "./service";
import type { WrapperSetupStatus, WrapperStatus } from "./service";

type SetupRequest = { resume_only: true } | { apkm_path: string; replace_existing?: true };

type WrapperView =
  | { phase: "checking" }
  | { phase: "connected"; status: WrapperStatus }
  | { phase: "unavailable" | "setup_error"; detail?: string }
  | { phase: "setup"; status: WrapperSetupStatus; picking?: boolean; pickerError?: boolean };

const CHECKING: WrapperView = { phase: "checking" };
const SETUP_URL = "/api/wrapper/setup";
let setupStart: Promise<WrapperSetupStatus> | null = null;
let pickerOpen = false;

async function readSetupResponse(response: Response): Promise<WrapperSetupStatus> {
  const body = await response.json().catch(() => null);
  if (response.ok && typeof body?.supported === "boolean") return body;
  throw new Error(typeof body?.detail === "string" ? body.detail : `HTTP ${response.status}`);
}

async function getSetupStatus(signal?: AbortSignal) {
  return readSetupResponse(await fetch(apiUrl(`${SETUP_URL}/status`), { signal, cache: "no-store" }));
}

function startSetup(request: SetupRequest) {
  // The backend job can outlive the download page. Share an outstanding POST across mounts.
  setupStart ??= (async () => {
    const response = await fetch(apiUrl(SETUP_URL), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(request),
    });
    if (response.status === 409) return getSetupStatus();
    return readSetupResponse(response);
  })().finally(() => { setupStart = null; });
  return setupStart;
}

export function useDownloadWrapper(enabled: boolean, alac: boolean, url: string) {
  const [nativePicker, setNativePicker] = useState(false);
  const [result, setResult] = useState<{ key: string; view: WrapperView } | null>(null);
  const actions = useRef<{ retry: () => void; importPackage: (confirmReplacement: string) => void } | null>(null);
  const managed = alac && nativePicker && url.trim().replace(/\/+$/, "") === DEFAULT_WRAPPER_URL;
  const key = JSON.stringify([enabled, url, alac, managed]);

  useEffect(() => {
    const detect = () => setNativePicker(typeof window.pywebview?.api?.open_apkm === "function");
    window.addEventListener("pywebviewready", detect);
    detect();
    return () => window.removeEventListener("pywebviewready", detect);
  }, []);

  useEffect(() => {
    if (!enabled) return;
    const controller = new AbortController();
    const { signal } = controller;
    let busy = false;
    let selectedPath: string | null = null;
    let lastSetup: WrapperSetupStatus | null = null;

    const publish = (view: WrapperView) => {
      if (!signal.aborted) setResult({ key, view });
    };
    const detail = (error: unknown) => error instanceof Error ? error.message : undefined;

    async function probe(): Promise<WrapperView> {
      try {
        const status = await getWrapperStatus(url, signal);
        return status.reachable && status.compatible
          ? { phase: "connected", status }
          : { phase: "unavailable", detail: status.reachable ? status.version ?? undefined : undefined };
      } catch (error) {
        return { phase: "unavailable", detail: detail(error) };
      }
    }

    async function follow(status: WrapperSetupStatus) {
      while (!signal.aborted) {
        lastSetup = status;
        if (status.phase === "ready") {
          publish(await probe());
          return;
        }
        publish({ phase: "setup", status });
        if (!isWrapperSetupBusy(status.phase)) return;
        await new Promise((resolve) => window.setTimeout(resolve, 1000));
        if (signal.aborted) return;
        status = await getSetupStatus(signal);
      }
    }

    async function check(retry = false) {
      if (busy || signal.aborted) return;
      busy = true;
      try {
        const connection = await probe();
        if (signal.aborted) return;
        if (connection.phase === "connected" || !managed) {
          publish(connection);
          return;
        }
        let status = await (setupStart ?? getSetupStatus(signal));
        if (signal.aborted) return;
        const canResume = status.phase === "idle" || status.phase === "ready" ||
          (retry && !isWrapperSetupBusy(status.phase));
        if (status.supported && canResume) {
          status = await startSetup({ resume_only: true });
        }
        await follow(status);
      } catch (error) {
        publish({ phase: "setup_error", detail: detail(error) });
      } finally {
        busy = false;
      }
    }

    async function importPackage(confirmReplacement: string) {
      const bridge = window.pywebview?.api;
      if (!managed || !bridge?.open_apkm || !lastSetup || !lastSetup.supported ||
        !lastSetup.docker.installed || busy || pickerOpen || signal.aborted) return;
      const replace = lastSetup.requires_confirmation;
      if (replace && !window.confirm(confirmReplacement)) return;
      busy = true;
      let path = replace ? selectedPath : null;
      try {
        if (!path) {
          publish({ phase: "setup", status: lastSetup, picking: true });
          pickerOpen = true;
          try {
            path = await bridge.open_apkm();
          } catch {
            publish({ phase: "setup", status: lastSetup, pickerError: true });
            return;
          } finally {
            pickerOpen = false;
          }
        }
        if (signal.aborted) return;
        if (!path) {
          publish({ phase: "setup", status: lastSetup });
          return;
        }
        selectedPath = path;
        publish(CHECKING);
        await follow(await startSetup({ apkm_path: path, ...(replace && { replace_existing: true }) }));
      } catch (error) {
        publish({ phase: "setup_error", detail: detail(error) });
      } finally {
        busy = false;
      }
    }

    actions.current = {
      retry: () => {
        if (busy) return;
        publish(CHECKING);
        void check(true);
      },
      importPackage: (message) => void importPackage(message),
    };
    queueMicrotask(() => {
      publish(CHECKING);
      void check();
    });
    return () => {
      controller.abort();
      actions.current = null;
    };
  }, [enabled, key, managed, url]);

  return {
    view: result?.key === key ? result.view : CHECKING,
    canSwitchToLocal: alac && nativePicker && !managed,
    retry: () => actions.current?.retry(),
    importPackage: (message: string) => actions.current?.importPackage(message),
  };
}

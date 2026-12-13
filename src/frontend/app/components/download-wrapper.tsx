import { useI18n } from "../i18n";
import { isWrapperSetupBusy } from "../service";
import type { useDownloadWrapper } from "../wrapper-setup";

export default function DownloadWrapper({ wrapper, onNavigate, onSwitchToLocal, switching }: {
  wrapper: ReturnType<typeof useDownloadWrapper>;
  onNavigate: (id: string) => void;
  onSwitchToLocal: () => void;
  switching: boolean;
}) {
  const { t } = useI18n();
  const { view } = wrapper;
  const settingsButton = (
    <button className="btn-secondary" onClick={() => onNavigate("settings")}>{t("download.wrapper_settings")}</button>
  );
  const retryButton = (
    <button className="btn-secondary" onClick={wrapper.retry}>{t("download.wrapper_retry")}</button>
  );

  if (view.phase === "checking") {
    return <div className="download-notice" role="status">{t("download.wrapper_checking")}</div>;
  }

  if (view.phase === "connected") {
    const { status } = view;
    if (status.authenticated && status.playback_ready) return null;
    const challenge = status.auth_state === "awaiting_2fa";
    const authMessage = {
      awaiting_2fa: "settings.wrapper_awaiting_2fa",
      expired: "settings.wrapper_session_expired",
      logged_out: "download.wrapper_sign_in_hint",
      unknown: "download.wrapper_sign_in_hint",
      authenticated: "download.wrapper_playback_unavailable",
    }[status.auth_state];
    return (
      <div className="download-notice">
        <p role="status">{t(authMessage)}</p>
        <div className="mt-2 flex flex-wrap gap-2">
          {status.authenticated ? settingsButton : (
            <button className="btn-primary" onClick={() => onNavigate("wrapper-sign-in")}>
              {t(challenge ? "download.wrapper_2fa" : "settings.wrapper_login")}
            </button>
          )}
          {retryButton}
        </div>
      </div>
    );
  }

  if (view.phase !== "setup") {
    return (
      <div className="download-notice">
        <p role="status">{t(view.phase === "setup_error" ? "download.wrapper_setup_error" : "download.wrapper_not_ready")}</p>
        {view.detail && <p className="mt-1 break-words">{view.detail}</p>}
        <div className="mt-2 flex flex-wrap gap-2">
          {wrapper.canSwitchToLocal && (
            <button className="btn-primary" disabled={switching} onClick={onSwitchToLocal}>
              {t("download.wrapper_switch_local")}
            </button>
          )}
          {retryButton}
          {settingsButton}
        </div>
        {wrapper.canSwitchToLocal && <p className="mt-1">{t("download.wrapper_switch_local_hint")}</p>}
      </div>
    );
  }

  const { status, picking, pickerError } = view;
  const running = isWrapperSetupBusy(status.phase);
  const needsPackage = status.phase === "needs_package";
  const canImport = status.supported && status.docker.installed && (needsPackage || status.phase === "error");
  const packageHint = status.architecture
    ? t("download.wrapper_package_arch", { architecture: status.architecture })
    : t("download.wrapper_package_hint");
  let message = t("download.wrapper_not_ready");
  if (!status.supported) message = t("download.wrapper_setup_unsupported");
  else if (running) message = status.message || t("download.wrapper_checking");
  else if (status.error) message = status.error;
  else if (!status.docker.installed) message = t("download.wrapper_docker_missing");
  else if (picking) message = t("download.wrapper_picking");
  else if (needsPackage) message = packageHint;

  return (
    <div className="download-notice">
      <p role="status">{message}</p>
      {running && (
        <progress className="mt-2 block h-2 w-full accent-[var(--accent)]" value={status.progress} max={100}
          aria-label={t("settings.wrapper_setup_title")} />
      )}
      {pickerError && <p className="mt-1 text-[var(--danger)]" role="alert">{t("download.wrapper_picker_error")}</p>}
      {status.supported && !running && !status.docker.installed && (
        <a className="mt-2 block text-[var(--accent)] underline" href="https://www.docker.com/products/docker-desktop/" target="_blank" rel="noreferrer">
          {t("settings.wrapper_setup_get_docker")}
        </a>
      )}
      <div className="mt-2 flex flex-wrap gap-2">
        {canImport && (
          <button className="btn-primary" disabled={picking} onClick={() => wrapper.importPackage(t("settings.wrapper_setup_replace_confirm"))}>
            {t(status.requires_confirmation ? "settings.wrapper_setup_replace" : "download.wrapper_import")}
          </button>
        )}
        {!running && !picking && retryButton}
        {settingsButton}
      </div>
    </div>
  );
}

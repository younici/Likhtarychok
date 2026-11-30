const TG_SCRIPT_URL = 'https://telegram.org/js/telegram-web-app.js';
const TG_SCRIPT_TIMEOUT_MS = 6000;

let scriptLoadPromise = null;

/**
 * Динамічно завантажує https://telegram.org/js/telegram-web-app.js лише для сторінки /tg.
 * Повертає window.Telegram.WebApp або null, якщо скрипт недоступний.
 */
export function loadTelegramWebAppScript() {
  if (typeof window === 'undefined') {
    return Promise.resolve(null);
  }

  if (window.Telegram?.WebApp) {
    return Promise.resolve(window.Telegram.WebApp);
  }

  if (scriptLoadPromise) {
    return scriptLoadPromise;
  }

  scriptLoadPromise = new Promise((resolve) => {
    let settled = false;
    const finish = (webApp) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      if (!webApp) {
        scriptLoadPromise = null;
      }
      resolve(webApp || null);
    };

    const timer = setTimeout(() => {
      finish(window.Telegram?.WebApp || null);
    }, TG_SCRIPT_TIMEOUT_MS);

    const existing = document.querySelector(`script[src="${TG_SCRIPT_URL}"]`);
    if (existing) {
      if (existing.dataset.tgLoaded === 'true') {
        finish(window.Telegram?.WebApp || null);
        return;
      }
      existing.addEventListener('load', () => {
        existing.dataset.tgLoaded = 'true';
        finish(window.Telegram?.WebApp || null);
      }, { once: true });
      existing.addEventListener('error', () => finish(null), { once: true });
      return;
    }

    const script = document.createElement('script');
    script.src = TG_SCRIPT_URL;
    script.async = true;
    script.dataset.tgWebapp = 'true';

    script.addEventListener('load', () => {
      script.dataset.tgLoaded = 'true';
      finish(window.Telegram?.WebApp || null);
    }, { once: true });

    script.addEventListener('error', () => {
      finish(null);
    }, { once: true });

    document.head.appendChild(script);
  });

  return scriptLoadPromise;
}

const THEME_PARAM_MAP = {
  bg_color: '--tg-theme-bg-color',
  text_color: '--tg-theme-text-color',
  hint_color: '--tg-theme-hint-color',
  link_color: '--tg-theme-link-color',
  button_color: '--tg-theme-button-color',
  button_text_color: '--tg-theme-button-text-color',
  secondary_bg_color: '--tg-theme-secondary-bg-color',
  header_bg_color: '--tg-theme-header-bg-color',
  bottom_bar_bg_color: '--tg-theme-bottom-bar-bg-color',
  accent_text_color: '--tg-theme-accent-text-color',
  section_bg_color: '--tg-theme-section-bg-color',
  section_header_text_color: '--tg-theme-section-header-text-color',
  section_separator_color: '--tg-theme-section-separator-color',
  subtitle_text_color: '--tg-theme-subtitle-text-color',
  destructive_text_color: '--tg-theme-destructive-text-color',
};

/**
 * Синхронізує WebApp.themeParams у CSS-змінні --tg-theme-*.
 */
export function applyTelegramTheme(webApp) {
  if (typeof document === 'undefined' || !webApp) return;

  const root = document.documentElement;
  const params = webApp.themeParams || {};

  Object.entries(THEME_PARAM_MAP).forEach(([paramKey, cssVar]) => {
    const value = params[paramKey];
    if (typeof value === 'string' && value.trim()) {
      root.style.setProperty(cssVar, value);
    }
  });

  const bg = params.secondary_bg_color || params.bg_color;
  if (bg) {
    document.body.style.backgroundColor = bg;
  }
  if (params.text_color) {
    document.body.style.color = params.text_color;
  }
}

export function isVersionAtLeast(webApp, version) {
  if (!webApp) return false;
  if (typeof webApp.isVersionAtLeast === 'function') {
    try {
      return Boolean(webApp.isVersionAtLeast(version));
    } catch {
      return false;
    }
  }
  return true;
}

export function isRealTelegramClient(webApp) {
  return Boolean(
    webApp &&
      typeof webApp.initData === 'string' &&
      webApp.initData.trim().length > 0 &&
      webApp.platform !== 'unknown',
  );
}

export function canUseNativeMainButton(webApp) {
  return Boolean(isRealTelegramClient(webApp) && webApp?.MainButton);
}

export function canUseNativeBackButton(webApp) {
  return Boolean(
    isRealTelegramClient(webApp) &&
      webApp?.BackButton &&
      isVersionAtLeast(webApp, '6.1'),
  );
}

export function canUseNativeConfirm(webApp) {
  return Boolean(
    isRealTelegramClient(webApp) &&
      typeof webApp?.showConfirm === 'function' &&
      isVersionAtLeast(webApp, '6.2'),
  );
}

/**
 * Безпечний виклик HapticFeedback (ігнорується на старих клієнтах).
 */
export function triggerHaptic(webApp, kind = 'notification', value = 'success') {
  const haptic = webApp?.HapticFeedback;
  if (!haptic) return;
  try {
    if (kind === 'notification' && typeof haptic.notificationOccurred === 'function') {
      haptic.notificationOccurred(value);
    } else if (kind === 'impact' && typeof haptic.impactOccurred === 'function') {
      haptic.impactOccurred(value);
    } else if (kind === 'selection' && typeof haptic.selectionChanged === 'function') {
      haptic.selectionChanged();
    }
  } catch {
    /* клієнт не підтримує HapticFeedback */
  }
}

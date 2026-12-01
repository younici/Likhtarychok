import { useCallback, useEffect, useRef, useState } from 'react';
import {
  TgApiError,
  createTgRule,
  deleteTgRule,
  fetchTgRules,
  updateTgRule,
} from '../../lib/api.js';
import RuleCard from './RuleCard.jsx';
import RuleForm from './RuleForm.jsx';
import {
  applyTelegramTheme,
  canUseNativeConfirm,
  loadTelegramWebAppScript,
  triggerHaptic,
} from './telegram.js';
import {
  DEFAULT_QUEUES,
  formatRuleSummary,
  getFriendlyErrorMessage,
} from './tgFormat.js';
import styles from './TgSettings.module.css';

export default function TgSettings() {
  const [sdkState, setSdkState] = useState({
    status: 'loading', // 'loading' | 'ready' | 'outside'
    webApp: null,
    initData: '',
    colorScheme: 'dark',
  });

  const [rules, setRules] = useState([]);
  const [maxRules, setMaxRules] = useState(10);
  const [queues, setQueues] = useState(DEFAULT_QUEUES);
  const [loadingRules, setLoadingRules] = useState(true);
  const [loadError, setLoadError] = useState(null);
  const [actionError, setActionError] = useState('');
  const [busyIds, setBusyIds] = useState({});

  const [view, setView] = useState({ mode: 'list', rule: null });
  const [formSubmitting, setFormSubmitting] = useState(false);
  const [formError, setFormError] = useState('');
  const [pendingDeleteRule, setPendingDeleteRule] = useState(null);

  const syncSeqRef = useRef(0);
  const formSubmittingRef = useRef(false);
  const busyIdsRef = useRef(new Set());

  // Set page title for /tg
  useEffect(() => {
    const prevTitle = document.title;
    document.title = 'Сповіщення — Likhtarychok';
    return () => {
      document.title = prevTitle;
    };
  }, []);

  // Dynamically load telegram-web-app.js, initialize WebApp, and sync theme
  useEffect(() => {
    let cancelled = false;
    let activeWebApp = null;
    const prevBodyBg = document.body.style.backgroundColor;
    const prevBodyColor = document.body.style.color;

    const handleThemeChanged = () => {
      if (!activeWebApp || cancelled) return;
      applyTelegramTheme(activeWebApp);
      const nextScheme = activeWebApp.colorScheme === 'light' ? 'light' : 'dark';
      setSdkState((prev) =>
        prev.colorScheme === nextScheme ? prev : { ...prev, colorScheme: nextScheme },
      );
    };

    loadTelegramWebAppScript().then((webApp) => {
      if (cancelled) return;

      if (!webApp) {
        setSdkState({
          status: 'outside',
          webApp: null,
          initData: '',
          colorScheme: 'dark',
        });
        return;
      }

      activeWebApp = webApp;

      try {
        webApp.ready();
        webApp.expand();
      } catch {
        /* ignore on unsupported clients */
      }

      applyTelegramTheme(webApp);
      try {
        webApp.onEvent?.('themeChanged', handleThemeChanged);
      } catch {
        /* ignore */
      }

      const initData = typeof webApp.initData === 'string' ? webApp.initData.trim() : '';
      const colorScheme = webApp.colorScheme === 'light' ? 'light' : 'dark';

      if (!initData) {
        setSdkState({
          status: 'outside',
          webApp,
          initData: '',
          colorScheme,
        });
        return;
      }

      setSdkState({
        status: 'ready',
        webApp,
        initData,
        colorScheme,
      });
    });

    return () => {
      cancelled = true;
      if (activeWebApp) {
        try {
          activeWebApp.offEvent?.('themeChanged', handleThemeChanged);
        } catch {
          /* ignore */
        }
      }
      document.body.style.backgroundColor = prevBodyBg;
      document.body.style.color = prevBodyColor;
    };
  }, []);

  // Fetch initial rules once Telegram initData is ready
  const loadRules = useCallback(async (initData, signal) => {
    const reqSeq = ++syncSeqRef.current;
    setLoadingRules(true);
    setLoadError(null);
    setActionError('');

    try {
      const data = await fetchTgRules(initData, signal);
      if (reqSeq !== syncSeqRef.current) return;
      setRules(data.rules);
      setMaxRules(data.max || 10);
      if (data.queues && Object.keys(data.queues).length > 0) {
        setQueues(data.queues);
      }
    } catch (err) {
      if (err?.name === 'AbortError' || reqSeq !== syncSeqRef.current) return;
      setLoadError({
        message: getFriendlyErrorMessage(err),
        isAuthError: err instanceof TgApiError && err.status === 401,
      });
    } finally {
      if (!signal?.aborted && reqSeq === syncSeqRef.current) {
        setLoadingRules(false);
      }
    }
  }, []);

  // Silent re-sync from server without flashing the loading skeleton
  const refreshRules = useCallback(async (initData) => {
    if (!initData) return;
    const reqSeq = ++syncSeqRef.current;
    try {
      const data = await fetchTgRules(initData);
      if (reqSeq !== syncSeqRef.current) return;
      setRules(data.rules);
      setMaxRules(data.max || 10);
      if (data.queues && Object.keys(data.queues).length > 0) {
        setQueues(data.queues);
      }
    } catch (err) {
      if (err?.name === 'AbortError' || reqSeq !== syncSeqRef.current) return;
      if (err instanceof TgApiError && err.status === 401) {
        setLoadError({
          message: getFriendlyErrorMessage(err),
          isAuthError: true,
        });
      }
    }
  }, []);

  useEffect(() => {
    if (sdkState.status !== 'ready' || !sdkState.initData) return undefined;
    const controller = new AbortController();
    loadRules(sdkState.initData, controller.signal);
    return () => controller.abort();
  }, [sdkState.status, sdkState.initData, loadRules]);

  const setRuleBusy = useCallback((id, busy) => {
    if (busy) {
      busyIdsRef.current.add(id);
    } else {
      busyIdsRef.current.delete(id);
    }
    setBusyIds((prev) => {
      if (busy) return { ...prev, [id]: true };
      const next = { ...prev };
      delete next[id];
      return next;
    });
  }, []);

  const handleToggleRule = useCallback(
    async (rule) => {
      if (busyIdsRef.current.has(rule.id)) return;
      const nextEnabled = !rule.enabled;
      syncSeqRef.current += 1;
      setActionError('');
      setRuleBusy(rule.id, true);

      // Optimistic toggle
      setRules((prev) =>
        prev.map((item) =>
          item.id === rule.id ? { ...item, enabled: nextEnabled } : item,
        ),
      );

      try {
        const updated = await updateTgRule(
          rule.id,
          { enabled: nextEnabled },
          sdkState.initData,
        );
        syncSeqRef.current += 1;
        setRules((prev) =>
          prev.map((item) =>
            item.id === rule.id ? { ...item, ...updated } : item,
          ),
        );
        triggerHaptic(sdkState.webApp, 'notification', 'success');
        await refreshRules(sdkState.initData);
      } catch (err) {
        // Revert optimistic update
        syncSeqRef.current += 1;
        setRules((prev) =>
          prev.map((item) =>
            item.id === rule.id ? { ...item, enabled: rule.enabled } : item,
          ),
        );
        triggerHaptic(sdkState.webApp, 'notification', 'error');

        if (err instanceof TgApiError && err.status === 401) {
          setLoadError({
            message: getFriendlyErrorMessage(err),
            isAuthError: true,
          });
        } else if (err instanceof TgApiError && err.status === 404) {
          setRules((prev) => prev.filter((item) => item.id !== rule.id));
          setActionError(getFriendlyErrorMessage(err));
          await refreshRules(sdkState.initData);
        } else {
          setActionError(getFriendlyErrorMessage(err));
        }
      } finally {
        setRuleBusy(rule.id, false);
      }
    },
    [sdkState.initData, sdkState.webApp, setRuleBusy, refreshRules],
  );

  const executeDeleteRule = useCallback(
    async (rule) => {
      if (busyIdsRef.current.has(rule.id)) return;
      syncSeqRef.current += 1;
      setActionError('');
      setRuleBusy(rule.id, true);

      try {
        await deleteTgRule(rule.id, sdkState.initData);
        syncSeqRef.current += 1;
        setRules((prev) => prev.filter((item) => item.id !== rule.id));
        triggerHaptic(sdkState.webApp, 'notification', 'success');
        await refreshRules(sdkState.initData);
      } catch (err) {
        syncSeqRef.current += 1;
        triggerHaptic(sdkState.webApp, 'notification', 'error');
        if (err instanceof TgApiError && err.status === 401) {
          setLoadError({
            message: getFriendlyErrorMessage(err),
            isAuthError: true,
          });
        } else if (err instanceof TgApiError && err.status === 404) {
          setRules((prev) => prev.filter((item) => item.id !== rule.id));
          setActionError(getFriendlyErrorMessage(err));
          await refreshRules(sdkState.initData);
        } else {
          setActionError(getFriendlyErrorMessage(err));
        }
      } finally {
        setRuleBusy(rule.id, false);
      }
    },
    [sdkState.initData, sdkState.webApp, setRuleBusy, refreshRules],
  );

  const handleRequestDelete = useCallback(
    (rule) => {
      const summary = formatRuleSummary(rule, queues);
      const confirmMessage = `Видалити сповіщення?\n${summary}`;

      if (canUseNativeConfirm(sdkState.webApp)) {
        try {
          sdkState.webApp.showConfirm(confirmMessage, (confirmed) => {
            if (confirmed) {
              executeDeleteRule(rule);
            }
          });
          return;
        } catch {
          /* fallback to in-page dialog */
        }
      }

      setPendingDeleteRule(rule);
    },
    [queues, sdkState.webApp, executeDeleteRule],
  );

  const handleOpenCreate = () => {
    if (rules.length >= maxRules) return;
    setActionError('');
    setFormError('');
    setView({ mode: 'create', rule: null });
    triggerHaptic(sdkState.webApp, 'impact', 'light');
  };

  const handleOpenEdit = useCallback(
    (rule) => {
      setActionError('');
      setFormError('');
      setView({ mode: 'edit', rule });
      triggerHaptic(sdkState.webApp, 'impact', 'light');
    },
    [sdkState.webApp],
  );

  const handleCancelForm = useCallback(() => {
    setFormError('');
    setView({ mode: 'list', rule: null });
  }, []);

  const handleFormSubmit = useCallback(
    async (payload) => {
      if (formSubmittingRef.current) return;
      formSubmittingRef.current = true;
      syncSeqRef.current += 1;
      setFormSubmitting(true);
      setFormError('');

      try {
        if (view.mode === 'edit' && view.rule) {
          const updated = await updateTgRule(
            view.rule.id,
            payload,
            sdkState.initData,
          );
          syncSeqRef.current += 1;
          setRules((prev) =>
            prev.map((item) =>
              item.id === view.rule.id ? { ...item, ...updated } : item,
            ),
          );
        } else {
          const created = await createTgRule(
            { ...payload, enabled: true },
            sdkState.initData,
          );
          syncSeqRef.current += 1;
          setRules((prev) => [...prev, created]);
        }

        triggerHaptic(sdkState.webApp, 'notification', 'success');
        setView({ mode: 'list', rule: null });
        await refreshRules(sdkState.initData);
      } catch (err) {
        syncSeqRef.current += 1;
        triggerHaptic(sdkState.webApp, 'notification', 'error');

        if (err instanceof TgApiError && err.status === 401) {
          setView({ mode: 'list', rule: null });
          setLoadError({
            message: getFriendlyErrorMessage(err),
            isAuthError: true,
          });
        } else if (
          err instanceof TgApiError &&
          err.status === 404 &&
          view.mode === 'edit' &&
          view.rule
        ) {
          setRules((prev) => prev.filter((item) => item.id !== view.rule.id));
          setView({ mode: 'list', rule: null });
          setActionError(getFriendlyErrorMessage(err));
          await refreshRules(sdkState.initData);
        } else if (err instanceof TgApiError && err.status === 409) {
          setFormError(getFriendlyErrorMessage(err));
          await refreshRules(sdkState.initData);
        } else {
          setFormError(getFriendlyErrorMessage(err));
        }
      } finally {
        formSubmittingRef.current = false;
        setFormSubmitting(false);
      }
    },
    [view, sdkState.initData, sdkState.webApp, refreshRules],
  );

  const limitReached = rules.length >= maxRules;

  return (
    <div className={styles.page} data-tg-scheme={sdkState.colorScheme}>
      <main className={styles.container}>
        {/* Loading Telegram SDK */}
        {sdkState.status === 'loading' && (
          <div className={styles.centerState} role="status" aria-live="polite">
            <div className={styles.spinner} aria-hidden="true" />
            <p className={styles.stateText}>Ініціалізація Telegram...</p>
          </div>
        )}

        {/* Opened outside Telegram (no initData) */}
        {sdkState.status === 'outside' && (
          <section className={styles.stateCard}>
            <div className={styles.stateIcon} aria-hidden="true">
              ✈️
            </div>
            <h1 className={styles.stateTitle}>Відкрийте у Telegram</h1>
            <p className={styles.stateDescription}>
              Налаштування сповіщень працюють лише всередині Telegram-бота
              Likhtarychok. Відкрийте бота та натисніть кнопку меню або команду{' '}
              <code>/settings</code>.
            </p>
            <a className={styles.secondaryLinkBtn} href="/">
              Перейти на сайт Likhtarychok
            </a>
          </section>
        )}

        {/* Authenticated Telegram WebApp view */}
        {sdkState.status === 'ready' && (
          <>
            {loadError ? (
              <section className={styles.stateCard} role="alert">
                <div className={styles.stateIcon} aria-hidden="true">
                  {loadError.isAuthError ? '🔒' : '⚠️'}
                </div>
                <h1 className={styles.stateTitle}>
                  {loadError.isAuthError
                    ? 'Потрібно оновити сесію'
                    : 'Не вдалося завантажити правила'}
                </h1>
                <p className={styles.stateDescription}>{loadError.message}</p>
                {!loadError.isAuthError && (
                  <button
                    type="button"
                    className={styles.primaryBtn}
                    onClick={() => loadRules(sdkState.initData)}
                  >
                    Спробувати ще раз
                  </button>
                )}
              </section>
            ) : loadingRules ? (
              <div className={styles.loadingList} role="status" aria-live="polite">
                <div className={styles.header}>
                  <div>
                    <h1 className={styles.title}>Сповіщення</h1>
                    <p className={styles.subtitle}>Завантаження ваших правил...</p>
                  </div>
                </div>
                <div className={styles.skeletonCard} />
                <div className={styles.skeletonCard} />
                <div className={styles.skeletonCard} />
              </div>
            ) : view.mode === 'create' || view.mode === 'edit' ? (
              <RuleForm
                key={view.mode === 'edit' ? `edit-${view.rule?.id}` : 'create'}
                initialRule={view.mode === 'edit' ? view.rule : null}
                queues={queues}
                submitting={formSubmitting}
                serverError={formError}
                webApp={sdkState.webApp}
                onSubmit={handleFormSubmit}
                onCancel={handleCancelForm}
              />
            ) : (
              <>
                <header className={styles.header}>
                  <div className={styles.headerText}>
                    <h1 className={styles.title}>Сповіщення про світло</h1>
                    <p className={styles.subtitle}>
                      Налаштуйте нагадування для потрібних черг
                    </p>
                  </div>
                  <span
                    className={`${styles.counter} ${
                      limitReached ? styles.counterFull : ''
                    }`}
                    aria-label={`Створено ${rules.length} з ${maxRules} правил`}
                  >
                    {rules.length} / {maxRules}
                  </span>
                </header>

                {actionError && (
                  <div className={styles.errorBanner} role="alert">
                    <span>{actionError}</span>
                    <button
                      type="button"
                      className={styles.errorDismiss}
                      aria-label="Закрити повідомлення про помилку"
                      onClick={() => setActionError('')}
                    >
                      ✕
                    </button>
                  </div>
                )}

                {rules.length === 0 ? (
                  <section className={styles.emptyCard}>
                    <div className={styles.stateIcon} aria-hidden="true">
                      🔔
                    </div>
                    <h2 className={styles.stateTitle}>Поки немає сповіщень</h2>
                    <p className={styles.stateDescription}>
                      Додайте перше правило, щоб бот попереджав про вимкнення або
                      увімкнення світла у зручний для вас час.
                    </p>
                    <button
                      type="button"
                      className={styles.primaryBtn}
                      onClick={handleOpenCreate}
                    >
                      + Додати сповіщення
                    </button>
                  </section>
                ) : (
                  <>
                    <section
                      className={styles.rulesList}
                      aria-label="Список правил сповіщень"
                    >
                      {rules.map((rule) => (
                        <RuleCard
                          key={rule.id}
                          rule={rule}
                          queues={queues}
                          busy={Boolean(busyIds[rule.id])}
                          onToggle={handleToggleRule}
                          onEdit={handleOpenEdit}
                          onDelete={handleRequestDelete}
                        />
                      ))}
                    </section>

                    <div className={styles.addBar}>
                      <button
                        type="button"
                        className={styles.primaryBtn}
                        disabled={limitReached}
                        onClick={handleOpenCreate}
                      >
                        + Додати сповіщення
                      </button>
                      {limitReached && (
                        <p className={styles.limitHint}>
                          Досягнуто ліміт ({maxRules} з {maxRules}). Видаліть одне
                          з правил, щоб додати нове.
                        </p>
                      )}
                    </div>
                  </>
                )}
              </>
            )}
          </>
        )}
      </main>

      {/* Fallback confirmation modal when WebApp.showConfirm is unavailable */}
      {pendingDeleteRule && (
        <div
          className={styles.modalBackdrop}
          role="dialog"
          aria-modal="true"
          aria-labelledby="tg-delete-dialog-title"
        >
          <div className={styles.modalCard}>
            <h2 id="tg-delete-dialog-title" className={styles.modalTitle}>
              Видалити сповіщення?
            </h2>
            <p className={styles.modalBody}>
              {formatRuleSummary(pendingDeleteRule, queues)}
            </p>
            <div className={styles.modalActions}>
              <button
                type="button"
                className={styles.secondaryBtn}
                onClick={() => setPendingDeleteRule(null)}
              >
                Скасувати
              </button>
              <button
                type="button"
                className={styles.dangerBtn}
                onClick={() => {
                  const target = pendingDeleteRule;
                  setPendingDeleteRule(null);
                  executeDeleteRule(target);
                }}
              >
                Видалити
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

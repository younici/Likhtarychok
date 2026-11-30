import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  canUseNativeBackButton,
  canUseNativeMainButton,
  triggerHaptic,
} from './telegram.js';
import {
  LEAD_PRESETS,
  MAX_LEAD_MINUTES,
  clampLeadParts,
  formatRulePreview,
  getQueueLabel,
  getSortedQueueEntries,
  splitLeadMinutes,
} from './tgFormat.js';
import styles from './TgSettings.module.css';

export default function RuleForm({
  initialRule,
  queues,
  submitting,
  serverError,
  webApp,
  onSubmit,
  onCancel,
}) {
  const isEditing = Boolean(initialRule?.id);
  const queueEntries = useMemo(() => getSortedQueueEntries(queues), [queues]);
  const defaultQueueCode = initialRule?.queue
    ? String(initialRule.queue)
    : queueEntries[0]?.[0] || '11';

  const initialParts = splitLeadMinutes(
    initialRule?.lead_minutes !== undefined ? initialRule.lead_minutes : 60,
  );

  const [queue, setQueue] = useState(defaultQueueCode);
  const [event, setEvent] = useState(initialRule?.event === 'on' ? 'on' : 'off');
  const [hoursText, setHoursText] = useState(String(initialParts.hours));
  const [minutesText, setMinutesText] = useState(String(initialParts.minutes));
  const [localError, setLocalError] = useState('');

  const clamped = useMemo(
    () => clampLeadParts(hoursText, minutesText),
    [hoursText, minutesText],
  );

  const useNativeMain = canUseNativeMainButton(webApp);
  const useNativeBack = canUseNativeBackButton(webApp);

  const handleHoursChange = (e) => {
    const digits = e.target.value.replace(/\D/g, '');
    setLocalError('');
    if (digits === '') {
      setHoursText('');
      return;
    }
    const parsed = Math.min(24, parseInt(digits, 10));
    setHoursText(String(parsed));
    if (parsed === 24) {
      setMinutesText('0');
    }
  };

  const handleMinutesChange = (e) => {
    const digits = e.target.value.replace(/\D/g, '');
    setLocalError('');
    if (digits === '') {
      setMinutesText('');
      return;
    }
    const currentHours = hoursText === '' ? 0 : parseInt(hoursText, 10) || 0;
    const maxMins = currentHours >= 24 ? 0 : 59;
    const parsed = Math.min(maxMins, parseInt(digits, 10));
    setMinutesText(String(parsed));
  };

  const handleHoursBlur = () => {
    setHoursText(String(clamped.hours));
    setMinutesText(String(clamped.minutes));
  };

  const handleMinutesBlur = () => {
    setHoursText(String(clamped.hours));
    setMinutesText(String(clamped.minutes));
  };

  const applyPreset = (totalMinutes) => {
    const parts = splitLeadMinutes(totalMinutes);
    setHoursText(String(parts.hours));
    setMinutesText(String(parts.minutes));
    setLocalError('');
    triggerHaptic(webApp, 'selection');
  };

  const handleEventChange = (nextEvent) => {
    if (nextEvent === event) return;
    setEvent(nextEvent);
    setLocalError('');
    triggerHaptic(webApp, 'selection');
  };

  const submitForm = useCallback(() => {
    if (submitting) return;

    const queueNum = Number(queue);
    const validQueueCodes = new Set(queueEntries.map(([code]) => Number(code)));
    if (!Number.isInteger(queueNum) || !validQueueCodes.has(queueNum)) {
      setLocalError('Оберіть дійсну чергу зі списку.');
      triggerHaptic(webApp, 'notification', 'error');
      return;
    }

    if (event !== 'off' && event !== 'on') {
      setLocalError('Оберіть тип події.');
      triggerHaptic(webApp, 'notification', 'error');
      return;
    }

    if (clamped.totalMinutes < 0 || clamped.totalMinutes > MAX_LEAD_MINUTES) {
      setLocalError('Час попередження має бути від 0 до 1440 хвилин (24 год).');
      triggerHaptic(webApp, 'notification', 'error');
      return;
    }

    setLocalError('');
    onSubmit({
      queue: queueNum,
      event,
      lead_minutes: clamped.totalMinutes,
    });
  }, [submitting, queue, queueEntries, event, clamped.totalMinutes, onSubmit, webApp]);

  const handleHtmlFormSubmit = (e) => {
    e.preventDefault();
    submitForm();
  };

  // Show/hide Telegram MainButton on mount/unmount of form
  useEffect(() => {
    if (!useNativeMain) return undefined;
    const mainBtn = webApp.MainButton;
    mainBtn.show();
    return () => {
      try {
        mainBtn.hideProgress();
        mainBtn.hide();
      } catch {
        /* ignore cleanup errors */
      }
    };
  }, [useNativeMain, webApp]);

  // Keep Telegram MainButton text, progress, and click handler synced
  useEffect(() => {
    if (!useNativeMain) return undefined;
    const mainBtn = webApp.MainButton;
    const label = isEditing ? 'Зберегти зміни' : 'Зберегти сповіщення';

    try {
      mainBtn.setText(label);
      if (submitting) {
        mainBtn.disable();
        mainBtn.showProgress(true);
      } else {
        mainBtn.hideProgress();
        mainBtn.enable();
      }
      mainBtn.onClick(submitForm);
    } catch {
      /* ignore WebApp errors */
    }

    return () => {
      try {
        mainBtn.offClick(submitForm);
      } catch {
        /* ignore cleanup errors */
      }
    };
  }, [useNativeMain, webApp, isEditing, submitting, submitForm]);

  // Wire Telegram BackButton to cancel
  useEffect(() => {
    if (!useNativeBack) return undefined;
    const backBtn = webApp.BackButton;
    const handleBack = () => {
      if (!submitting) onCancel();
    };

    try {
      backBtn.show();
      backBtn.onClick(handleBack);
    } catch {
      /* ignore WebApp errors */
    }

    return () => {
      try {
        backBtn.offClick(handleBack);
        backBtn.hide();
      } catch {
        /* ignore cleanup errors */
      }
    };
  }, [useNativeBack, webApp, submitting, onCancel]);

  const displayError = localError || serverError;
  const previewText = formatRulePreview(event, clamped.totalMinutes);
  const selectedQueueLabel = getQueueLabel(queue, queues);

  return (
    <form className={styles.form} onSubmit={handleHtmlFormSubmit} noValidate>
      <div className={styles.formHeader}>
        {!useNativeBack && (
          <button
            type="button"
            className={styles.backLinkBtn}
            onClick={onCancel}
            disabled={submitting}
          >
            ← Назад
          </button>
        )}
        <h1 className={styles.title}>
          {isEditing ? 'Редагувати сповіщення' : 'Нове сповіщення'}
        </h1>
      </div>

      {displayError && (
        <div className={styles.errorBanner} role="alert">
          {displayError}
        </div>
      )}

      {/* Черга */}
      <section className={styles.section}>
        <label htmlFor="tg-rule-queue" className={styles.fieldLabel}>
          Черга відключень
        </label>
        <div className={styles.selectWrap}>
          <select
            id="tg-rule-queue"
            className={styles.select}
            value={queue}
            onChange={(e) => {
              setQueue(e.target.value);
              setLocalError('');
            }}
            disabled={submitting}
          >
            {queueEntries.map(([code, label]) => (
              <option key={code} value={code}>
                Черга {label}
              </option>
            ))}
          </select>
          <span className={styles.selectChevron} aria-hidden="true">
            ▾
          </span>
        </div>
      </section>

      {/* Подія */}
      <section className={styles.section}>
        <span className={styles.fieldLabel} id="tg-event-label">
          Подія
        </span>
        <div
          className={styles.segmented}
          role="radiogroup"
          aria-labelledby="tg-event-label"
        >
          <button
            type="button"
            role="radio"
            aria-checked={event === 'off'}
            className={`${styles.segmentBtn} ${
              event === 'off' ? styles.segmentBtnActive : ''
            }`}
            onClick={() => handleEventChange('off')}
            disabled={submitting}
          >
            <span aria-hidden="true">🔌</span>
            <span>Вимкнення світла</span>
          </button>

          <button
            type="button"
            role="radio"
            aria-checked={event === 'on'}
            className={`${styles.segmentBtn} ${
              event === 'on' ? styles.segmentBtnActive : ''
            }`}
            onClick={() => handleEventChange('on')}
            disabled={submitting}
          >
            <span aria-hidden="true">💡</span>
            <span>Увімкнення світла</span>
          </button>
        </div>
      </section>

      {/* За скільки часу попередити */}
      <section className={styles.section}>
        <span className={styles.fieldLabel}>За скільки часу попередити</span>

        <div className={styles.timeGrid}>
          <div className={styles.timeField}>
            <label htmlFor="tg-lead-hours" className={styles.timeLabel}>
              Години (0–24)
            </label>
            <input
              id="tg-lead-hours"
              type="text"
              inputMode="numeric"
              pattern="[0-9]*"
              className={styles.timeInput}
              value={hoursText}
              onChange={handleHoursChange}
              onBlur={handleHoursBlur}
              disabled={submitting}
              aria-describedby="tg-lead-hint"
            />
          </div>

          <div className={styles.timeField}>
            <label htmlFor="tg-lead-minutes" className={styles.timeLabel}>
              Хвилини (0–59)
            </label>
            <input
              id="tg-lead-minutes"
              type="text"
              inputMode="numeric"
              pattern="[0-9]*"
              className={styles.timeInput}
              value={minutesText}
              onChange={handleMinutesChange}
              onBlur={handleMinutesBlur}
              disabled={submitting || clamped.hours >= 24}
              aria-describedby="tg-lead-hint"
            />
          </div>
        </div>

        <p id="tg-lead-hint" className={styles.fieldHint}>
          Максимум — 24 год (1440 хв). Введіть 0 год 0 хв для сповіщення у момент події.
        </p>

        <div className={styles.presets} role="group" aria-label="Швидкий вибір часу">
          {LEAD_PRESETS.map((preset) => {
            const active = clamped.totalMinutes === preset.minutes;
            return (
              <button
                key={preset.minutes}
                type="button"
                className={`${styles.presetChip} ${
                  active ? styles.presetChipActive : ''
                }`}
                onClick={() => applyPreset(preset.minutes)}
                disabled={submitting}
              >
                {preset.label}
              </button>
            );
          })}
        </div>
      </section>

      {/* Прев'ю */}
      <section className={styles.previewCard} aria-live="polite">
        <div className={styles.previewHeader}>
          <span className={styles.previewTag}>Попередній перегляд</span>
          <span className={styles.previewQueue}>Черга {selectedQueueLabel}</span>
        </div>
        <p className={styles.previewText}>{previewText}</p>
      </section>

      {/* Fallback-кнопки, коли Telegram MainButton недоступний */}
      {!useNativeMain && (
        <div className={styles.formActions}>
          <button
            type="submit"
            className={styles.primaryBtn}
            disabled={submitting}
          >
            {submitting
              ? 'Збереження...'
              : isEditing
                ? 'Зберегти зміни'
                : 'Зберегти сповіщення'}
          </button>
          <button
            type="button"
            className={styles.secondaryBtn}
            onClick={onCancel}
            disabled={submitting}
          >
            Скасувати
          </button>
        </div>
      )}
    </form>
  );
}

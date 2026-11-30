export const MAX_LEAD_MINUTES = 1440;

export const DEFAULT_QUEUES = {
  11: '1.1',
  12: '1.2',
  21: '2.1',
  22: '2.2',
  31: '3.1',
  32: '3.2',
  41: '4.1',
  42: '4.2',
  51: '5.1',
  52: '5.2',
  61: '6.1',
  62: '6.2',
};

export const LEAD_PRESETS = [
  { label: '0 хв', minutes: 0 },
  { label: '15 хв', minutes: 15 },
  { label: '30 хв', minutes: 30 },
  { label: '1 год', minutes: 60 },
  { label: '2 год', minutes: 120 },
];

export function splitLeadMinutes(totalMinutes) {
  const clamped = Math.max(0, Math.min(MAX_LEAD_MINUTES, Math.round(Number(totalMinutes) || 0)));
  const hours = Math.floor(clamped / 60);
  const minutes = clamped % 60;
  return { hours, minutes, totalMinutes: clamped };
}

export function clampLeadParts(rawHours, rawMinutes) {
  let hours = Math.floor(Number(rawHours) || 0);
  let minutes = Math.floor(Number(rawMinutes) || 0);

  if (hours < 0) hours = 0;
  if (hours > 24) hours = 24;

  if (minutes < 0) minutes = 0;
  if (minutes > 59) minutes = 59;

  if (hours === 24) {
    minutes = 0;
  }

  const totalMinutes = Math.min(MAX_LEAD_MINUTES, hours * 60 + minutes);
  return {
    hours: Math.floor(totalMinutes / 60),
    minutes: totalMinutes % 60,
    totalMinutes,
  };
}

export function formatLeadDuration(leadMinutes) {
  const { hours, minutes, totalMinutes } = splitLeadMinutes(leadMinutes);
  if (totalMinutes === 0) return '';
  if (hours > 0 && minutes > 0) return `${hours} год ${minutes} хв`;
  if (hours > 0) return `${hours} год`;
  return `${minutes} хв`;
}

export function getSortedQueueEntries(queues) {
  const source = queues && Object.keys(queues).length > 0 ? queues : DEFAULT_QUEUES;
  return Object.entries(source).sort((a, b) => Number(a[0]) - Number(b[0]));
}

export function getQueueLabel(queueCode, queues) {
  const key = String(queueCode);
  if (queues && queues[key]) return queues[key];
  if (DEFAULT_QUEUES[key]) return DEFAULT_QUEUES[key];
  return key;
}

/**
 * Наприклад: "🔌 Вимкнення · черга 3.1 · за 1 год 15 хв"
 */
export function formatRuleSummary(rule, queues) {
  const isOn = rule.event === 'on';
  const icon = isOn ? '💡' : '🔌';
  const eventLabel = isOn ? 'Увімкнення' : 'Вимкнення';
  const queueLabel = getQueueLabel(rule.queue, queues);
  const duration = formatLeadDuration(rule.lead_minutes);
  const timing = duration ? `за ${duration}` : 'у момент події';
  return `${icon} ${eventLabel} · черга ${queueLabel} · ${timing}`;
}

/**
 * Наприклад: "Повідомимо за 1 год 15 хв до вимкнення"
 */
export function formatRulePreview(event, leadMinutes) {
  const isOn = event === 'on';
  const duration = formatLeadDuration(leadMinutes);
  if (!duration) {
    return isOn
      ? 'Повідомимо у момент увімкнення'
      : 'Повідомимо у момент вимкнення';
  }
  return isOn
    ? `Повідомимо за ${duration} до увімкнення`
    : `Повідомимо за ${duration} до вимкнення`;
}

export function getFriendlyErrorMessage(err) {
  if (!err) return 'Сталася невідома помилка. Спробуйте ще раз.';
  if (typeof err.message === 'string' && err.message.trim()) {
    return err.message;
  }
  return 'Не вдалося виконати запит. Спробуйте ще раз.';
}

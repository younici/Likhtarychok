import { formatRuleSummary } from './tgFormat.js';
import styles from './TgSettings.module.css';

export default function RuleCard({
  rule,
  queues,
  busy,
  onToggle,
  onEdit,
  onDelete,
}) {
  const summary = formatRuleSummary(rule, queues);
  const enabled = Boolean(rule.enabled);

  return (
    <article
      className={`${styles.ruleCard} ${!enabled ? styles.ruleCardDisabled : ''}`}
      aria-busy={busy}
    >
      <div className={styles.ruleMain}>
        <div className={styles.ruleTextBlock}>
          <p className={styles.ruleSummary}>{summary}</p>
          {!enabled && <span className={styles.rulePausedTag}>На паузі</span>}
        </div>

        <button
          type="button"
          role="switch"
          aria-checked={enabled}
          aria-label={enabled ? 'Вимкнути сповіщення' : 'Увімкнути сповіщення'}
          className={`${styles.switch} ${enabled ? styles.switchOn : ''}`}
          disabled={busy}
          onClick={() => onToggle(rule)}
        >
          <span className={styles.switchThumb} />
        </button>
      </div>

      <div className={styles.ruleActions}>
        <button
          type="button"
          className={styles.actionBtn}
          disabled={busy}
          onClick={() => onEdit(rule)}
        >
          <svg
            className={styles.actionIcon}
            viewBox="0 0 20 20"
            fill="none"
            aria-hidden="true"
          >
            <path
              d="M14.167 2.5a2.121 2.121 0 0 1 3 3L6.875 15.792 2.5 17.5l1.708-4.375L14.167 2.5Z"
              stroke="currentColor"
              strokeWidth="1.6"
              strokeLinecap="round"
              strokeLinejoin="round"
            />
          </svg>
          <span>Редагувати</span>
        </button>

        <button
          type="button"
          className={`${styles.actionBtn} ${styles.actionBtnDanger}`}
          disabled={busy}
          onClick={() => onDelete(rule)}
        >
          <svg
            className={styles.actionIcon}
            viewBox="0 0 20 20"
            fill="none"
            aria-hidden="true"
          >
            <path
              d="M3.333 5.833h13.334M7.5 5.833V4.167a1.667 1.667 0 0 1 1.667-1.667h1.666a1.667 1.667 0 0 1 1.667 1.667v1.666m2.5 0-.708 10.042a1.667 1.667 0 0 1-1.663 1.542H7.371a1.667 1.667 0 0 1-1.663-1.542L5 5.833"
              stroke="currentColor"
              strokeWidth="1.6"
              strokeLinecap="round"
              strokeLinejoin="round"
            />
          </svg>
          <span>Видалити</span>
        </button>
      </div>
    </article>
  );
}

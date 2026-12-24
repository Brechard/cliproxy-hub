import { useState, type FormEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/Button';
import { useNow } from '@/hooks/useNow';
import { useNotificationStore } from '@/stores';
import { buildResetDisplay, formatInstantShort } from '@/utils/quota';
import { MAX_LEAD_MINUTES, parseLeadMinutes, resetsDueNow } from './api';
import { AutoRedeemControl } from './AutoRedeemControl';
import type { AutoRedeemPlan } from './useAutoRedeem';
import styles from './AutoRedeemCard.module.scss';

interface AutoRedeemCardProps {
  plan: AutoRedeemPlan;
  /** Account name for a router auth index; undefined for an account not in the list. */
  nameFor: (authIndex: string) => string | undefined;
  disabled?: boolean;
}

/** Every banked reset the router will use, when, and how long before expiry. */
export function AutoRedeemCard({ plan, nameFor, disabled = false }: AutoRedeemCardProps) {
  const { t, i18n } = useTranslation();
  const now = useNow();
  const showConfirmation = useNotificationStore((state) => state.showConfirmation);
  // Null while the field shows the saved value.
  const [draft, setDraft] = useState<string | null>(null);
  const { enabled, leadMinutes, resets, lastUsed } = plan.state;
  const minutes = draft === null ? leadMinutes : parseLeadMinutes(draft);
  const changed = draft !== null && minutes !== leadMinutes;
  const label = (authIndex: string) => nameFor(authIndex) ?? authIndex;

  const save = (event: FormEvent) => {
    event.preventDefault();
    if (!changed || minutes === null || disabled || plan.saving) return;
    const apply = () => plan.setLead(minutes).then((saved) => saved && setDraft(null));
    // Saved only on submit, and confirmed when it would use a reset at once.
    const due = resetsDueNow(resets, minutes, Date.now());
    if (due === 0) {
      void apply();
      return;
    }
    showConfirmation({
      title: t('auto_redeem.due_title'),
      message: t('auto_redeem.due_message', { number: due, minutes }),
      variant: 'danger',
      onConfirm: async () => {
        await apply();
      },
    });
  };

  return (
    <section className={styles.card} aria-label={t('auto_redeem.title')}>
      <div className={styles.head}>
        <div>
          <h2 className={styles.title}>{t('auto_redeem.title')}</h2>
          <p className={styles.sub}>
            {enabled ? t('auto_redeem.description') : t('auto_redeem.off')}
          </p>
        </div>
        {enabled && (
          <form className={styles.lead} onSubmit={save}>
            <label>
              {t('auto_redeem.lead_label')}
              <input
                type="number"
                className={`input ${styles.minutes}`}
                min={1}
                max={MAX_LEAD_MINUTES}
                step={1}
                value={draft ?? String(leadMinutes)}
                onChange={(event) => setDraft(event.target.value)}
                disabled={disabled || plan.saving}
                aria-invalid={minutes === null}
              />
            </label>
            <Button
              type="submit"
              size="sm"
              variant="secondary"
              disabled={!changed || minutes === null || disabled || plan.saving}
            >
              {t('common.save')}
            </Button>
          </form>
        )}
      </div>
      {resets.length === 0 ? (
        <p className={styles.sub}>{t('auto_redeem.none')}</p>
      ) : (
        <ul className={styles.list}>
          {resets.map((reset) => {
            const expires = buildResetDisplay(
              formatInstantShort(reset.expiresAtMs),
              reset.expiresAtMs,
              now,
              i18n.resolvedLanguage
            );
            return (
              <li key={`${reset.authIndex}:${reset.id}`} className={styles.row}>
                <span className={styles.name}>{label(reset.authIndex)}</span>
                <span className={styles.expires}>
                  {t('auto_redeem.expires', { time: expires?.absolute ?? '-' })}
                  {expires?.relative && ` · ${expires.relative}`}
                </span>
                {enabled && (
                  <AutoRedeemControl
                    reset={reset}
                    plan={plan}
                    disabled={disabled}
                    account={label(reset.authIndex)}
                  />
                )}
              </li>
            );
          })}
        </ul>
      )}
      {lastUsed && (
        <p className={styles.sub}>
          {t('auto_redeem.last_used', {
            name: label(lastUsed.authIndex),
            time: formatInstantShort(lastUsed.atMs),
          })}
        </p>
      )}
    </section>
  );
}

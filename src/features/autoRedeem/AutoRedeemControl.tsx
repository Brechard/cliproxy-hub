import { useTranslation } from 'react-i18next';
import { ToggleSwitch } from '@/components/ui/ToggleSwitch';
import { formatInstantShort } from '@/utils/quota';
import type { AutoRedeemReset } from './api';
import type { AutoRedeemPlan } from './useAutoRedeem';
import styles from './AutoRedeemControl.module.scss';

interface AutoRedeemControlProps {
  reset: AutoRedeemReset | undefined;
  plan: Pick<AutoRedeemPlan, 'setMode' | 'saving'>;
  disabled?: boolean;
}

/** Under a banked reset: when the router will use it, and whether to hold it to the end. */
export function AutoRedeemControl({ reset, plan, disabled = false }: AutoRedeemControlProps) {
  const { t } = useTranslation();
  if (!reset) return null;
  const time = formatInstantShort(reset.nextTryAtMs);
  return (
    <div className={styles.root}>
      <span className={styles.when}>
        {reset.tries > 0 && reset.lastError
          ? t('auto_redeem.retrying', { time, reason: reset.lastError })
          : t('auto_redeem.used_at', { time })}
      </span>
      <ToggleSwitch
        checked={reset.mode === 'wait'}
        onChange={(wait) => plan.setMode(reset, wait ? 'wait' : 'auto')}
        disabled={disabled || plan.saving}
        label={<span title={t('auto_redeem.wait_hint')}>{t('auto_redeem.wait')}</span>}
        labelPosition="left"
      />
    </div>
  );
}

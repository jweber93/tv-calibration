import { useState } from 'react';
import { Button } from './Button';

/**
 * SessionWarnings — dismissible banner for session warnings (#673, #878).
 *
 * Shows the `warnings` list from session_view: configured session defaults
 * that failed to apply and transient persistence warnings (e.g. a disk-save
 * failure). Dismissing hides only the currently shown warnings; if a new
 * warning arrives later in the same session, or a transient warning clears
 * and recurs, the banner surfaces again.
 *
 * Props:
 *   warnings — string[] (session.warnings); renders nothing when empty
 */
export function SessionWarnings({ warnings }) {
  const [dismissed, setDismissed] = useState([]);
  const activeWarnings = warnings ?? [];

  // Prune dismissed entries that cleared from `warnings` so a recurring
  // transient warning (e.g. a later save failure) surfaces again.
  const activeDismissed = dismissed.filter((w) => activeWarnings.includes(w));
  if (activeDismissed.length !== dismissed.length) {
    setDismissed(activeDismissed);
  }

  const visibleWarnings = activeWarnings.filter((w) => !activeDismissed.includes(w));
  if (visibleWarnings.length === 0) return null;

  const onlyDefaults = visibleWarnings.every((w) => w.startsWith('Default session '));

  return (
    <div className="zro-card warning" data-testid="session-warnings">
      <div className="zro-card-title">
        {onlyDefaults ? 'Session defaults not applied' : 'Session warnings'}
      </div>
      {onlyDefaults && (
        <div className="zro-card-summary" style={{ marginBottom: 8 }}>
          These configured defaults could not be applied, so this session is running with
          different settings than your preferences describe. Review them before measuring.
        </div>
      )}
      <ul style={{ margin: '0 0 10px', paddingLeft: '1.1em', fontSize: '0.82rem', color: 'var(--ink2)' }}>
        {visibleWarnings.map((w, i) => (
          <li key={i}>{w}</li>
        ))}
      </ul>
      <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
        <Button onClick={() => setDismissed([...activeDismissed, ...visibleWarnings])}>
          Dismiss
        </Button>
      </div>
    </div>
  );
}

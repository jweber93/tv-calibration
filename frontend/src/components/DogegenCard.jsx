import { useEffect, useState } from 'react';
import { Button } from './Button';
import { api } from '../api/client';

export function DogegenCard({ dogegenStatus, session, onSaveConfig, onStart, onStop }) {
  // Only what the user has typed. Everything else follows the status payload,
  // whose values may come from env vars or the remote agent and must not be
  // saved back. Status polling never overwrites an edit.
  const [edits, setEdits] = useState({});
  const current = {
    path: dogegenStatus?.path || '',
    resolve_host: dogegenStatus?.resolve_host || '',
    window_pct: dogegenStatus?.window_pct || 10,
    maxcll: dogegenStatus?.maxcll || 1000,
    agent_url: dogegenStatus?.agent_url || '',
  };
  const {
    path,
    resolve_host: resolveHost,
    window_pct: windowPct,
    maxcll,
    agent_url: agentUrl,
  } = { ...current, ...edits };
  const edit = (field, value) => setEdits(prev => ({ ...prev, [field]: value }));
  const [showSettings, setShowSettings] = useState(false);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState('');
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState(null);

  useEffect(() => {
    setMsg('');
    setTestResult(null);
  }, [dogegenStatus]);

  const running = dogegenStatus?.running;
  const configured = dogegenStatus?.configured;
  const isRemote = Boolean(dogegenStatus?.agent_url);
  const agentUnreachable = isRemote && dogegenStatus?.agent_reachable === false;

  async function handleSave() {
    setBusy(true);
    setMsg('');
    try {
      const changed = Object.fromEntries(
        Object.entries(edits)
          .map(([field, value]) => [
            field,
            field === 'window_pct' || field === 'maxcll' ? Number(value) : value,
          ])
          .filter(([field, value]) => value !== current[field])
      );
      await onSaveConfig(changed);
      setEdits({});
      setMsg('Dogegen settings saved');
      setShowSettings(false);
    } catch (e) {
      setMsg(`Error: ${e.message}`);
    } finally {
      setBusy(false);
    }
  }

  async function handleStart() {
    setBusy(true);
    setMsg('');
    try {
      await onStart();
      setMsg(`Dogegen launched for ${session?.mode || 'the current session'}`);
    } catch (e) {
      setMsg(`Error: ${e.message}`);
    } finally {
      setBusy(false);
    }
  }

  async function handleStop() {
    setBusy(true);
    setMsg('');
    try {
      await onStop();
      setMsg('Dogegen stopped');
    } catch (e) {
      setMsg(`Error: ${e.message}`);
    } finally {
      setBusy(false);
    }
  }

  async function handleTestAgentUrl() {
    const url = agentUrl.trim();
    if (!url) {
      setTestResult({ ok: false, message: 'Enter an Agent URL first' });
      return;
    }
    setTesting(true);
    setTestResult(null);
    try {
      const status = await api.testDogegenAgent(url);
      setTestResult(
        status.agent_reachable
          ? { ok: true, message: 'Agent reachable' }
          : { ok: false, message: status.last_error || 'Agent unreachable' }
      );
    } catch (e) {
      setTestResult({ ok: false, message: e.message });
    } finally {
      setTesting(false);
    }
  }

  return (
    <div>
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 8 }}>
        <span
          style={{
            width: 8, height: 8, borderRadius: '50%',
            background: agentUnreachable ? 'var(--red)' : running ? 'var(--green)' : 'var(--ink2)',
            boxShadow: agentUnreachable
              ? '0 0 6px var(--red)'
              : running ? '0 0 6px var(--green)' : 'none',
            flexShrink: 0,
          }}
        />
        <span className="text-sm muted">
          {agentUnreachable
            ? <span className="red">Dogegen agent unreachable</span>
            : running
              ? <span className="green">Dogegen running{isRemote ? ' (remote agent)' : ''}</span>
              : configured
                ? `Dogegen ready to launch${isRemote ? ' via remote agent' : ''}`
                : isRemote
                  ? 'Dogegen path not configured on agent'
                  : 'Dogegen path not configured'}
        </span>
        <button
          className="btn btn-sm"
          style={{ marginLeft: 'auto' }}
          onClick={() => setShowSettings(s => !s)}
        >
          {showSettings ? 'Hide' : 'Settings'}
        </button>
      </div>

      <div className="text-sm muted" style={{ marginBottom: 10 }}>
        For HDR10 sessions the app launches Dogegen with `resolve_hdr` and `MaxCLL {maxcll}`. For SDR sessions it uses `resolve_sdr`. Both connect Dogegen to ColourSpace as the active TPG.
      </div>

      {showSettings && (
        <div className="bridge-settings">
          <div className="text-sm muted">Agent URL (optional — for a remote Dogegen Companion Agent)</div>
          <div className="bridge-url-row">
            <input
              type="text"
              value={agentUrl}
              onChange={e => { edit('agent_url', e.target.value); setTestResult(null); }}
              placeholder="http://<windows-pc>:7071"
            />
            <Button small onClick={handleTestAgentUrl} disabled={testing}>
              {testing ? <span className="spinner" /> : 'Test'}
            </Button>
          </div>
          {testResult && (
            <div className={`text-sm mt-2 ${testResult.ok ? 'green' : 'red'}`}>
              {testResult.message}
            </div>
          )}
          <div className="text-sm muted" style={{ marginTop: 10 }}>
            {isRemote
              ? 'Dogegen executable path (on the agent host — set in agent.json, not here)'
              : 'Dogegen executable path'}
          </div>
          <div className="bridge-url-row">
            <input
              type="text"
              value={path}
              onChange={e => edit('path', e.target.value)}
              placeholder="C:\Program Files\Dogegen\Dogegen.exe"
              disabled={isRemote}
            />
          </div>
          <div className="text-sm muted" style={{ marginTop: 10 }}>Resolve host (optional)</div>
          <div className="bridge-url-row">
            <input
              type="text"
              value={resolveHost}
              onChange={e => edit('resolve_host', e.target.value)}
              placeholder="127.0.0.1"
              disabled={isRemote}
            />
          </div>
          <div className="bridge-url-row" style={{ marginTop: 10 }}>
            <input
              type="number"
              min={1}
              max={100}
              value={windowPct}
              onChange={e => edit('window_pct', e.target.value)}
              style={{ width: 120 }}
              disabled={isRemote}
            />
            <span className="text-sm muted">Window %</span>
            <input
              type="number"
              min={1}
              value={maxcll}
              onChange={e => edit('maxcll', e.target.value)}
              style={{ width: 140, marginLeft: 8 }}
              disabled={isRemote}
            />
            <span className="text-sm muted">MaxCLL</span>
            <Button small onClick={handleSave} disabled={busy}>Save</Button>
          </div>
        </div>
      )}

      <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginTop: 10, flexWrap: 'wrap' }}>
        <Button small primary={!running} disabled={busy || running} onClick={handleStart}>
          {busy ? <span className="spinner" /> : (running ? 'Dogegen Running' : 'Start Dogegen')}
        </Button>
        <Button small disabled={busy || !running} onClick={handleStop}>Stop</Button>
        {dogegenStatus?.path && <span className="muted text-sm">{dogegenStatus.path}</span>}
      </div>

      {(msg || dogegenStatus?.last_error) && (
        <div className="text-sm muted mt-2">{msg || `Error: ${dogegenStatus.last_error}`}</div>
      )}
    </div>
  );
}

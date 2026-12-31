import { useState, useEffect, useRef, useCallback } from 'react';
import { api } from '../api/client';

const SSE_RETRY_DELAY_MS = 1000;
const SSE_RETRY_MAX_DELAY_MS = 30000;
const SSE_MAX_RETRIES = 10;
const LLM_SSE_RETRY_DELAY_MS = 2000;
const LLM_SSE_MAX_RETRIES = 10;
const WATCH_POLL_INTERVAL_MS = 5000;
const BRIDGE_POLL_INTERVAL_MS = 8000;
const DOGEGEN_POLL_INTERVAL_MS = 8000;
const DOGEGEN_READY_RETRY_MS = 500;
const DOGEGEN_STARTUP_TIMEOUT_MS = 5000;
const DOGEGEN_POLL_INTERVAL_MS_MIN = 250;

function trySetLocalStorage(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch (err) {
    if (err.name === 'QuotaExceededError' || err.code === 22) {
      console.warn(`LocalStorage quota exceeded for key: ${key}`);
    } else {
      console.warn(`LocalStorage write failed for key: ${key}`, err);
    }
  }
}

export function useSession() {
  const [session, setSession] = useState(null);
  const [profiles, setProfiles] = useState([]);
  const [watchStatus, setWatchStatus] = useState({ watching: false, path: null, error: null, last_import: null });
  const [bridgeUrl, setBridgeUrl] = useState('');
  const [watchDefaultPath, setWatchDefaultPath] = useState('');
  const [bridgeStatus, setBridgeStatus] = useState(null);
  const [dogegenStatus, setDogegenStatus] = useState(null);
  const [argyllPrefs, setArgyllPrefs] = useState(null);
  const [adbStatus, setAdbStatus] = useState(null);
  const [loading, setLoading] = useState(true);

  // LLM insight state
  const [llmInsight, setLlmInsight] = useState(null);   // { text, phase, timestamp }
  const [llmStreaming, setLlmStreaming] = useState(false);
  const [llmError, setLlmError] = useState(null);
  const [sessionStreamConnected, setSessionStreamConnected] = useState(false);
  const [sessionStreamDown, setSessionStreamDown] = useState(false);
  const [llmStreamDown, setLlmStreamDown] = useState(false);

  const sseRef = useRef(null);
  const sseRetryRef = useRef(null);
  const sseGenRef = useRef(0);
  const deletingRef = useRef(false);
  const llmEsRef = useRef(null);
  const llmEsRetryRef = useRef(null);
  const llmEsGenRef = useRef(0);

  function stopLlmSSE() {
    clearTimeout(llmEsRetryRef.current);
    llmEsRetryRef.current = null;
    llmEsGenRef.current++;  // Invalidate any pending reconnects from old session
    llmEsRef.current?.close();
    llmEsRef.current = null;
    setLlmStreamDown(false);
  }

  function startLlmSSE(sid) {
    stopLlmSSE();
    const generation = llmEsGenRef.current;
    let retryDelay = LLM_SSE_RETRY_DELAY_MS;
    let retryCount = 0;

    function connect() {
      console.log('[LLM] connecting to stream', sid);
      const es = new EventSource(`/api/session/${sid}/llm/stream`);
      es.onopen = () => {
        if (llmEsGenRef.current !== generation) return;
        retryCount = 0;
        retryDelay = LLM_SSE_RETRY_DELAY_MS;
        setLlmStreamDown(false);
      };
      es.addEventListener('llm_start', e => {
        try {
          const data = JSON.parse(e.data);
          if (!data.phase) {
            console.warn('[LLM] malformed llm_start payload - missing phase', data);
            return;
          }
          console.log('[LLM] started', data.phase);
          setLlmStreaming(true);
          setLlmError(null);
        } catch (err) {
          console.warn('[LLM] malformed llm_start payload', e.data, err);
        }
      });
      es.addEventListener('llm_insight', e => {
        try {
          const data = JSON.parse(e.data);
          if (!data.phase || !data.text) {
            console.warn('[LLM] malformed insight payload - missing phase or text', data);
            return;
          }
          console.log('[LLM] insight received', data.phase, data.text?.slice(0, 80));
          setLlmInsight(data);
        } catch (err) {
          console.warn('[LLM] malformed insight payload', { eventData: e?.data }, err);
        } finally {
          // The insight event finishes an LLM run, so the streaming flag must
          // be cleared even when the payload fails validation (#677).
          setLlmStreaming(false);
        }
      });
      es.addEventListener('patch_strategy', e => {
        console.log('[LLM] patch_strategy received', JSON.parse(e.data));
        setLlmStreaming(false);
      });
      es.addEventListener('llm_error', e => {
        const msg = (() => { try { return JSON.parse(e.data); } catch { return String(e.data); } })();
        console.error('[LLM] error received', msg);
        setLlmError(msg);
        setLlmStreaming(false);
      });
      es.onerror = err => {
        es.close();
        // Guard against stale reconnects after stopLlmSSE() or a new startLlmSSE() call
        if (llmEsGenRef.current !== generation) return;
        retryCount++;
        if (retryCount >= LLM_SSE_MAX_RETRIES) {
          console.error('[LLM] max retries reached, giving up');
          setLlmStreamDown(true);
          return;
        }
        console.warn('[LLM] SSE connection error — retrying in', retryDelay, 'ms', err);
        llmEsRetryRef.current = setTimeout(() => {
          retryDelay = Math.min(retryDelay * 2, SSE_RETRY_MAX_DELAY_MS);
          connect();
        }, retryDelay);
      };
      llmEsRef.current = es;
    }

    connect();
  }

  function stopSSE() {
    clearTimeout(sseRetryRef.current);
    sseRetryRef.current = null;
    sseGenRef.current++;  // Invalidate any pending reconnects from old session
    sseRef.current?.close();
    sseRef.current = null;
    setSessionStreamConnected(false);
    setSessionStreamDown(false);
  }

  function startSSE(sid) {
    stopSSE();
    const generation = sseGenRef.current;

    let retryDelay = SSE_RETRY_DELAY_MS;
    let retryCount = 0;

    function connect() {
      const es = new EventSource(`/events/${sid}`);
      es.onopen = () => {
        if (sseGenRef.current !== generation) return;
        retryCount = 0;
        retryDelay = SSE_RETRY_DELAY_MS;
        setSessionStreamConnected(true);
        setSessionStreamDown(false);
      };
      es.addEventListener('session', e => {
        try { setSession(JSON.parse(e.data)); } catch { /* malformed SSE payload */ }
      });
      es.addEventListener('watch_status', e => {
        try { setWatchStatus(JSON.parse(e.data)); } catch { /* malformed SSE payload */ }
      });
      es.onerror = () => {
        es.close();
        // Guard against stale reconnects after a newer startSSE() call
        if (sseGenRef.current !== generation) return;
        setSessionStreamConnected(false);
        retryCount++;
        if (retryCount >= SSE_MAX_RETRIES) {
          console.error('[SSE] max retries reached, giving up');
          setSessionStreamDown(true);
          return;
        }
        sseRetryRef.current = setTimeout(() => {
          retryDelay = Math.min(retryDelay * 2, SSE_RETRY_MAX_DELAY_MS);
          connect();
        }, retryDelay);
      };
      sseRef.current = es;
    }

    connect();
  }

  // Initial load
  useEffect(() => {
    Promise.all([api.getSession(), api.getProfiles(), api.getPrefs()])
      .then(([sess, profs, prefs]) => {
        setSession(sess);
        setProfiles(profs);
        if (sess?.id) startSSE(sess.id);
        // The server owns the URL (saved pref, else ZRO_BRIDGE_URL); never write it back.
        setBridgeUrl(prefs?.bridge_url || '');
        setWatchDefaultPath(prefs?.watch_folder || '');
        setArgyllPrefs(prefs?.argyll || null);
      })
      .catch(() => { /* load failure is non-fatal */ })
      .finally(() => setLoading(false));

    return () => {
      stopSSE();
      stopLlmSSE();
    };
  }, []);
  const refreshWatchStatus = useCallback(async () => {
    try { setWatchStatus(await api.getWatchStatus()); } catch (err) { console.warn('watch status poll error:', err); }
  }, []);

  const refreshBridgeStatus = useCallback(async (url = bridgeUrl) => {
    if (!url) return;
    try { setBridgeStatus(await api.getBridgeStatus(url)); } catch (err) { console.warn('bridge status poll error:', err); setBridgeStatus(null); }
  }, [bridgeUrl]);

  const refreshAdbStatus = useCallback(async () => {
    try { setAdbStatus(await api.getAdbStatus()); } catch (err) { console.warn('ADB status poll error:', err); setAdbStatus(null); }
  }, []);

  const refreshDogegenStatus = useCallback(async () => {
    try { setDogegenStatus(await api.getDogegenStatus()); } catch (err) { console.warn('dogegen status poll error:', err); setDogegenStatus(null); }
  }, []);

  // One-shot watch status fetch on mount
  useEffect(() => {
    refreshWatchStatus();
  }, [refreshWatchStatus]);

  // Polling for watch status when session SSE stream is not connected
  useEffect(() => {
    if (session?.id && sessionStreamConnected) return;
    const t = setInterval(refreshWatchStatus, WATCH_POLL_INTERVAL_MS);
    return () => clearInterval(t);
  }, [refreshWatchStatus, session?.id, sessionStreamConnected]);

  // Bridge polling
  useEffect(() => {
    if (!bridgeUrl || !session?.id) return;
    refreshBridgeStatus(bridgeUrl);
      const t = setInterval(() => refreshBridgeStatus(bridgeUrl), BRIDGE_POLL_INTERVAL_MS);
    return () => clearInterval(t);
  }, [bridgeUrl, refreshBridgeStatus, session?.id]);

  // LLM stream — connect when session has LLM configured, disconnect otherwise
  useEffect(() => {
    const sid = session?.id;
    const llmCfg = session?.llm_config || {};
    if (sid && llmCfg.endpoint && llmCfg.model) {
      startLlmSSE(sid);
    } else {
      stopLlmSSE();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [session?.id, session?.llm_config?.endpoint, session?.llm_config?.model]);

  useEffect(() => {
    if (!session?.id) return;
    refreshDogegenStatus();
    const t = setInterval(refreshDogegenStatus, DOGEGEN_POLL_INTERVAL_MS);
    return () => clearInterval(t);
  }, [refreshDogegenStatus, session?.id]);

  useEffect(() => {
    if (!dogegenStatus?.running || dogegenStatus?.ready) return;
    const t = setTimeout(() => refreshDogegenStatus(), DOGEGEN_READY_RETRY_MS);
    return () => clearTimeout(t);
  }, [dogegenStatus?.running, dogegenStatus?.ready, refreshDogegenStatus]);

  const reload = useCallback(async () => {
    try { setSession(await api.getSession()); } catch { /* reload failure is non-fatal */ }
  }, []);

  function reconnectSSE() {
    if (session?.id) startSSE(session.id);
  }

  function reconnectLlmSSE() {
    const llmCfg = session?.llm_config || {};
    if (session?.id && llmCfg.endpoint && llmCfg.model) {
      startLlmSSE(session.id);
    }
  }

  async function deleteSession() {
    // A second DELETE would 404 and reopen streams for the deleted session (#859).
    if (!session?.id || deletingRef.current) return;
    deletingRef.current = true;
    stopLlmSSE();
    stopSSE();
    try {
      await api.deleteSession(session.id);
    } catch (err) {
      reconnectSSE();
      reconnectLlmSSE();
      throw err;
    } finally {
      deletingRef.current = false;
    }
    setSession(null);
    setLlmInsight(null);
    setLlmError(null);
    setLlmStreaming(false);
  }

  async function createSession(tv, sdrPeakNits) {
    stopLlmSSE();
    const sess = await api.createSession(tv, sdrPeakNits);
    setSession(sess);
    startSSE(sess.id);
    setLlmInsight(null);
    setLlmError(null);
    setLlmStreaming(false);
    return sess;
  }

  async function nextStep() {
    if (!session?.id) return;
    setSession(await api.nextStep(session.id));
  }

  async function prevStep() {
    if (!session?.id) return;
    setSession(await api.prevStep(session.id));
  }

  async function jumpToStep(stepIndex) {
    if (!session?.id) return;
    setSession(await api.jumpToStep(session.id, stepIndex));
  }

  async function confirmMode(mode, sdrPeakNits) {
    if (!session?.id) return;
    setSession(await api.confirmMode(session.id, mode, sdrPeakNits));
  }

  async function confirmPrepared() {
    if (!session?.id) return;
    setSession(await api.confirmPrepared(session.id));
  }

  async function setGammaWorkflow(workflow) {
    if (!session?.id) return;
    setSession(await api.setGammaWorkflow(session.id, workflow));
  }

  async function setSignalRange(range) {
    if (!session?.id) return;
    setSession(await api.setSignalRange(session.id, range));
    api.savePrefs({ signal_range: range }).catch(() => {});
  }

  async function setGrayscaleRamp(rampSteps) {
    if (!session?.id) return;
    setSession(await api.setGrayscaleRamp(session.id, rampSteps));
  }

  async function setCodeScale(codeScale) {
    if (!session?.id) return;
    setSession(await api.setCodeScale(session.id, codeScale));
    api.savePrefs({ code_scale: codeScale }).catch(() => {});
  }

  async function setPatternGenerator(generator) {
    if (!session?.id) return;
    setSession(await api.setPatternGenerator(session.id, generator));
    api.savePrefs({ pattern_generator: generator }).catch(() => {});
  }

  async function setLightspaceTier(tier, rampSteps) {
    if (!session?.id) return;
    setSession(await api.setLightspaceTier(session.id, tier, rampSteps));
  }

  async function uploadCsv(file) {
    if (!session?.id) return null;
    const result = await api.uploadCsv(session.id, file);
    await reload();
    return result;
  }

  async function startWatch(path) {
    if (!session?.id) return;
    setWatchDefaultPath(path);
    api.savePrefs({ watch_folder: path }).catch(() => {});
    const status = await api.startWatch(session.id, path);
    setWatchStatus(status);
  }

  async function stopWatch() {
    const status = await api.stopWatch();
    setWatchStatus(status);
  }

  async function saveBridgeUrl(url) {
    trySetLocalStorage('bridgeUrl', url);
    setBridgeUrl(url);
    await api.saveBridgeUrl(url);
    await refreshBridgeStatus(url);
  }

  async function ensureDogegenReady() {
    if (session?.pattern_generator !== 'dogegen') return null;
    if (!session?.id) throw new Error('Create a session before launching Dogegen.');

    let status = dogegenStatus;
    if (!status?.running) {
      status = await api.startDogegen(session.id);
      setDogegenStatus(status);
    }

    if (status?.ready) return status;

    const deadline = Date.now() + DOGEGEN_STARTUP_TIMEOUT_MS;
    while (Date.now() < deadline) {
      await new Promise(resolve => setTimeout(resolve, DOGEGEN_POLL_INTERVAL_MS_MIN));
      status = await api.getDogegenStatus();
      setDogegenStatus(status);
      if (status?.ready) return status;
    }

    throw new Error('Dogegen is still starting up. Wait a moment and try Measure again.');
  }

  async function triggerMeasure() {
    await ensureDogegenReady();
    const result = await api.triggerMeasure(bridgeUrl, session?.id);
    if (result?.session) setSession(result.session);
    return result;
  }

  async function saveDogegenConfig(config) {
    const status = await api.saveDogegenConfig(config);
    setDogegenStatus(status);
    return status;
  }

  async function startDogegen() {
    if (!session?.id) return null;
    const status = await api.startDogegen(session.id);
    setDogegenStatus(status);
    return status;
  }

  async function stopDogegen() {
    const status = await api.stopDogegen();
    setDogegenStatus(status);
    return status;
  }

  async function scanArgyllInstruments() {
    return api.getArgyllInstruments();
  }

  async function saveArgyllInstrument(config) {
    const result = await api.saveArgyllInstrument(config);
    setArgyllPrefs(result?.argyll || null);
    return result;
  }

  async function adbDeploy() {
    const result = await api.adbDeploy();
    await refreshAdbStatus();
    return result;
  }

  async function adbApply(channel, control, value) {
    await api.adbApply(channel, control, value);
    await reload();
  }

  async function adbReset() {
    await api.adbReset();
    await reload();
  }

  async function adbSetPicture(control, value) {
    await api.adbSetPicture(control, value);
  }

  async function adbGetPicture(control) {
    return await api.adbGetPicture(control);
  }

  async function configureLlm(payload) {
    if (!session?.id) return;
    const result = await api.configureLlm(session.id, payload);
    setSession(await api.getSession());
    return result;
  }

  async function getLlmStatus() {
    if (!session?.id) return null;
    return api.getLlmStatus(session.id);
  }

  async function saveTvSettings(payload) {
    if (!session?.id) return;
    const result = await api.saveTvSettings(session.id, payload);
    await reload(); // the reply has no session view; pick up save warnings (#878)
    return result;
  }

  async function getSuggestedPatches(budget) {
    if (!session?.id) return null;
    return api.getSuggestedPatches(session.id, budget);
  }

  async function runSuggestedPatches(patches) {
    if (!session?.id) return null;
    const result = await api.runSuggestedPatches(session.id, patches);
    await reload(); // readings are saved server-side; pick up save warnings (#878)
    return result;
  }

  const sessionId = session?.id;
  const getPredictedSettings = useCallback(async (phase) => {
    if (!sessionId) return null;
    return api.getPredictedSettings(sessionId, phase);
  }, [sessionId]);

  function dismissLlmInsight() {
    setLlmInsight(null);
    setLlmError(null);
  }

  return {
    session, profiles, watchStatus, watchDefaultPath, bridgeUrl, bridgeStatus, dogegenStatus, adbStatus, loading,
    argyllPrefs,
    createSession, deleteSession, nextStep, prevStep, jumpToStep, confirmMode, confirmPrepared, setGammaWorkflow, setSignalRange, setGrayscaleRamp, setCodeScale, setPatternGenerator, setLightspaceTier,
    uploadCsv, startWatch, stopWatch,
    saveBridgeUrl, triggerMeasure, refreshBridgeStatus,
    saveDogegenConfig, startDogegen, stopDogegen, refreshDogegenStatus,
    scanArgyllInstruments, saveArgyllInstrument,
    adbDeploy, adbApply, adbReset, adbSetPicture, adbGetPicture, refreshAdbStatus,
    configureLlm, getLlmStatus, saveTvSettings,
    llmInsight, llmStreaming, llmError, dismissLlmInsight,
    sessionStreamDown, llmStreamDown, reconnectSSE, reconnectLlmSSE,
    getSuggestedPatches, runSuggestedPatches, getPredictedSettings,
    reload,
  };
}

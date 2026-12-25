import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { DogegenCard } from './DogegenCard';
import { api } from '../api/client';

vi.mock('../api/client', () => ({
  api: {
    testDogegenAgent: vi.fn(),
  },
}));

function renderCard(props = {}) {
  return render(
    <DogegenCard
      dogegenStatus={props.dogegenStatus}
      session={props.session || { mode: 'HDR10' }}
      onSaveConfig={props.onSaveConfig || vi.fn()}
      onStart={props.onStart || vi.fn()}
      onStop={props.onStop || vi.fn()}
    />
  );
}

describe('DogegenCard', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('shows local unconfigured message when no status and no agent url', () => {
    renderCard({ dogegenStatus: { running: false, configured: false } });
    expect(screen.getByText('Dogegen path not configured')).toBeInTheDocument();
  });

  it('shows local running message without remote suffix', () => {
    renderCard({ dogegenStatus: { running: true, configured: true } });
    expect(screen.getByText('Dogegen running')).toBeInTheDocument();
  });

  it('shows remote-agent running message when agent_url is set', () => {
    renderCard({
      dogegenStatus: {
        running: true,
        configured: true,
        agent_url: 'http://192.168.1.50:7071',
        agent_reachable: true,
      },
    });
    expect(screen.getByText('Dogegen running (remote agent)')).toBeInTheDocument();
  });

  it('shows remote ready message when configured but not running', () => {
    renderCard({
      dogegenStatus: {
        running: false,
        configured: true,
        agent_url: 'http://192.168.1.50:7071',
        agent_reachable: true,
      },
    });
    expect(screen.getByText('Dogegen ready to launch via remote agent')).toBeInTheDocument();
  });

  it('shows "agent unreachable" when agent_reachable is false', () => {
    renderCard({
      dogegenStatus: {
        running: false,
        configured: false,
        agent_url: 'http://192.168.1.50:7071',
        agent_reachable: false,
        last_error: 'Cannot reach Dogegen Companion Agent — is it running on the Windows PC?',
      },
    });
    expect(screen.getByText('Dogegen agent unreachable')).toBeInTheDocument();
  });

  it('disables local-only fields (path, resolve host, window %, maxcll) when an agent url is configured', async () => {
    renderCard({
      dogegenStatus: {
        running: false,
        configured: true,
        agent_url: 'http://192.168.1.50:7071',
        agent_reachable: true,
      },
    });
    await userEvent.click(screen.getByText('Settings'));
    expect(screen.getByPlaceholderText('C:\\Program Files\\Dogegen\\Dogegen.exe')).toBeDisabled();
    expect(screen.getByPlaceholderText('127.0.0.1')).toBeDisabled();
  });

  describe('Test connection button', () => {
    it('shows a prompt instead of calling the API when the field is empty', async () => {
      renderCard({ dogegenStatus: { running: false, configured: false } });
      await userEvent.click(screen.getByText('Settings'));
      await userEvent.click(screen.getByText('Test'));

      expect(await screen.findByText('Enter an Agent URL first')).toBeInTheDocument();
      expect(api.testDogegenAgent).not.toHaveBeenCalled();
    });

    it('tests the typed URL without requiring Save first, and shows reachable in green', async () => {
      api.testDogegenAgent.mockResolvedValue({ agent_reachable: true });
      renderCard({ dogegenStatus: { running: false, configured: false } });

      await userEvent.click(screen.getByText('Settings'));
      await userEvent.type(
        screen.getByPlaceholderText('http://<windows-pc>:7071'),
        'http://192.168.1.50:7071'
      );
      await userEvent.click(screen.getByText('Test'));

      expect(api.testDogegenAgent).toHaveBeenCalledWith('http://192.168.1.50:7071');
      const result = await screen.findByText('Agent reachable');
      expect(result).toHaveClass('green');
    });

    it('shows the agent error message in red when unreachable', async () => {
      api.testDogegenAgent.mockResolvedValue({
        agent_reachable: false,
        last_error: 'Cannot reach Dogegen Companion Agent — is it running on the Windows PC?',
      });
      renderCard({ dogegenStatus: { running: false, configured: false } });

      await userEvent.click(screen.getByText('Settings'));
      await userEvent.type(
        screen.getByPlaceholderText('http://<windows-pc>:7071'),
        'http://192.168.1.99:7071'
      );
      await userEvent.click(screen.getByText('Test'));

      const result = await screen.findByText(
        'Cannot reach Dogegen Companion Agent — is it running on the Windows PC?'
      );
      expect(result).toHaveClass('red');
    });

    it('clears a stale test result once the URL is edited again', async () => {
      api.testDogegenAgent.mockResolvedValue({ agent_reachable: true });
      renderCard({ dogegenStatus: { running: false, configured: false } });

      await userEvent.click(screen.getByText('Settings'));
      const input = screen.getByPlaceholderText('http://<windows-pc>:7071');
      await userEvent.type(input, 'http://192.168.1.50:7071');
      await userEvent.click(screen.getByText('Test'));
      await screen.findByText('Agent reachable');

      await userEvent.type(input, '1');
      expect(screen.queryByText('Agent reachable')).not.toBeInTheDocument();
    });
  });

  describe('Save', () => {
    const PATH = 'C:\\Program Files\\Dogegen\\Dogegen.exe';
    const local = {
      running: false,
      configured: true,
      path: 'C:\\env\\Dogegen.exe',
      resolve_host: '10.0.0.5',
      window_pct: 18,
      maxcll: 800,
    };

    async function openSettings(dogegenStatus, onSaveConfig = vi.fn().mockResolvedValue({})) {
      const view = renderCard({ dogegenStatus, onSaveConfig });
      await userEvent.click(screen.getByText('Settings'));
      return { ...view, onSaveConfig };
    }
    const save = () => userEvent.click(screen.getByText('Save'));
    const [windowInput, maxcllInput] = [0, 1].map(
      i => () => screen.getAllByRole('spinbutton')[i]
    );

    async function retype(element, value) {
      await userEvent.clear(element);
      await userEvent.type(element, value);
    }

    it('sends nothing for untouched prefills', async () => {
      const { onSaveConfig } = await openSettings(local);
      await save();
      expect(onSaveConfig).toHaveBeenCalledWith({});
    });

    it('sends only the changed field', async () => {
      const { onSaveConfig } = await openSettings(local);
      await retype(windowInput(), '22');
      await save();
      expect(onSaveConfig).toHaveBeenCalledWith({ window_pct: 22 });
    });

    it('sends every field the user changed', async () => {
      const { onSaveConfig } = await openSettings({ running: false, configured: false });
      await userEvent.type(screen.getByPlaceholderText(PATH), 'D:\\d.exe');
      await userEvent.type(screen.getByPlaceholderText('127.0.0.1'), 'host');
      await retype(maxcllInput(), '4000');
      await save();
      expect(onSaveConfig).toHaveBeenCalledWith({
        path: 'D:\\d.exe',
        resolve_host: 'host',
        maxcll: 4000,
      });
    });

    it('sends a deliberate clear as blank', async () => {
      const { onSaveConfig } = await openSettings(local);
      await userEvent.clear(screen.getByPlaceholderText(PATH));
      await userEvent.clear(screen.getByPlaceholderText('127.0.0.1'));
      await save();
      expect(onSaveConfig).toHaveBeenCalledWith({ path: '', resolve_host: '' });
    });

    it('sends only a cleared agent url, not the prefills from the agent', async () => {
      const { onSaveConfig } = await openSettings({
        ...local,
        agent_url: 'http://192.168.1.50:7071',
        agent_reachable: true,
      });
      await userEvent.clear(screen.getByPlaceholderText('http://<windows-pc>:7071'));
      await save();
      expect(onSaveConfig).toHaveBeenCalledWith({ agent_url: '' });
    });

    it('omits a field typed back to its current value', async () => {
      const { onSaveConfig } = await openSettings(local);
      await retype(windowInput(), '18');
      await save();
      expect(onSaveConfig).toHaveBeenCalledWith({});
    });

    it('keeps an edit across a status poll while untouched fields follow it', async () => {
      const { onSaveConfig, rerender } = await openSettings(local);
      await retype(windowInput(), '22');
      rerender(
        <DogegenCard
          dogegenStatus={{ ...local, maxcll: 4000 }}
          session={{ mode: 'HDR10' }}
          onSaveConfig={onSaveConfig}
        />
      );
      expect(windowInput()).toHaveValue(22);
      expect(maxcllInput()).toHaveValue(4000);
      await save();
      expect(onSaveConfig).toHaveBeenCalledWith({ window_pct: 22 });
    });

    it('forgets edits once saved', async () => {
      const { onSaveConfig } = await openSettings(local);
      await retype(windowInput(), '22');
      await save();
      await userEvent.click(screen.getByText('Settings'));
      await save();
      expect(onSaveConfig).toHaveBeenLastCalledWith({});
    });

    it('keeps edits for a retry when the save fails', async () => {
      const onSaveConfig = vi.fn().mockRejectedValue(new Error('nope'));
      await openSettings(local, onSaveConfig);
      await retype(windowInput(), '22');
      await save();
      await save();
      expect(onSaveConfig).toHaveBeenLastCalledWith({ window_pct: 22 });
    });
  });
});

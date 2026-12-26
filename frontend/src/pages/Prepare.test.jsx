import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { Prepare } from './Prepare';

// Mock the two LLM cards with minimal stubs that expose identifying text,
// and mock DogegenCard so we don't need a backend.
vi.mock('../components/LlmHistoryCard', () => ({
  LlmHistoryCard: () => <div>LlmHistoryCard Stub</div>,
}));
vi.mock('../components/LlmConnectionCard', () => ({
  LlmConnectionCard: () => <div>LlmConnectionCard Stub</div>,
}));
vi.mock('../components/DogegenCard', () => ({
  DogegenCard: () => <div>DogegenCard Stub</div>,
}));

const baseSession = {
  id: 'session-1',
  mode: 'HDR10',
  prepare_data: {
    grayscale_ramp_options: [
      { steps: 11, label: '11-step (5% steps)', summary: '11 patches, 5% steps from 0–100%' },
      { steps: 21, label: '21-step', summary: '21 patches' },
    ],
    pattern_generator_options: [
      { key: 'dogegen', label: 'Dogegen', desc: 'PC HDMI pattern generator' },
    ],
    code_scale_options: [
      { key: '8bit', label: '8-bit', desc: '0..255' },
      { key: '10bit', label: '10-bit', desc: '0..1023' },
    ],
  },
  lightspace_tier: 'free',
  grayscale_ramp_steps: 11,
  signal_range: 'full',
  code_scale: '8bit',
  pattern_generator: 'dogegen',
};

describe('Prepare page — AI Assistant section (regression: issue #354)', () => {
  beforeEach(() => {
    localStorage.clear();
  });

  it('wraps LLM cards in a CollapsibleSection titled "AI Assistant"', () => {
    render(<Prepare session={baseSession} />);

    // CollapsibleSection renders a button with the title; it should be the
    // collapsible trigger, not a flat plain div.
    const aiButton = screen.getByRole('button', { name: /AI Assistant/i });
    expect(aiButton).toBeInTheDocument();
    expect(aiButton).toHaveAttribute('aria-expanded');
  });

  it('keeps the AI Assistant section collapsed by default', () => {
    render(<Prepare session={baseSession} />);
    const aiButton = screen.getByRole('button', { name: /AI Assistant/i });
    // CollapsibleSection wires aria-expanded to its open state.
    expect(aiButton).toHaveAttribute('aria-expanded', 'false');
    // The stub bodies of the two LLM cards should NOT be in the DOM while closed.
    expect(screen.queryByText('LlmHistoryCard Stub')).not.toBeInTheDocument();
    expect(screen.queryByText('LlmConnectionCard Stub')).not.toBeInTheDocument();
  });
});

describe('Prepare page — Signal Range rejection (#698)', () => {
  const serverDetail = '10bit code_scale currently requires Full signal range';
  const pinned10BitSession = {
    ...baseSession,
    mode: 'SDR',
    signal_range: 'full',
    code_scale: '10bit',
    code_scale_explicit: true,
  };

  beforeEach(() => {
    localStorage.clear();
  });

  it('reverts selection and shows the server error when signal range change is rejected', async () => {
    const onSetSignalRange = vi.fn().mockRejectedValueOnce(new Error(serverDetail));
    render(
      <Prepare
        session={pinned10BitSession}
        onSetSignalRange={onSetSignalRange}
      />,
    );

    const measurementToggle = screen.getByRole('button', { name: /Measurement Settings/i });
    expect(measurementToggle).toHaveTextContent('11-step · Full Range · 10-bit');

    await userEvent.click(measurementToggle);
    const fullCard = screen.getByText('Full Range').closest('.mode-card');
    const limitedCard = screen.getByText('Limited Range').closest('.mode-card');
    expect(fullCard).toHaveClass('selected');
    expect(limitedCard).not.toHaveClass('selected');

    await userEvent.click(screen.getByText('Limited Range'));

    expect(onSetSignalRange).toHaveBeenCalledOnce();
    expect(onSetSignalRange).toHaveBeenCalledWith('limited');
    expect(await screen.findByRole('alert')).toHaveTextContent(serverDetail);
    expect(fullCard).toHaveClass('selected');
    expect(limitedCard).not.toHaveClass('selected');

    await userEvent.click(measurementToggle);
    expect(measurementToggle).toHaveTextContent('11-step · Full Range · 10-bit');
    expect(measurementToggle).not.toHaveTextContent('Limited Range');
  });

  it('clears the signal range error after a subsequent valid selection', async () => {
    const onSetSignalRange = vi.fn()
      .mockRejectedValueOnce(new Error(serverDetail))
      .mockResolvedValueOnce({ ...pinned10BitSession, signal_range: 'full' });
    render(
      <Prepare
        session={pinned10BitSession}
        onSetSignalRange={onSetSignalRange}
      />,
    );

    await userEvent.click(screen.getByRole('button', { name: /Measurement Settings/i }));
    await userEvent.click(screen.getByText('Limited Range'));
    expect(await screen.findByRole('alert')).toHaveTextContent(serverDetail);

    await userEvent.click(screen.getByText('Full Range'));
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });
});

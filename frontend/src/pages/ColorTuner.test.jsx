import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, it, expect, vi } from 'vitest';
import { ColorTuner } from './ColorTuner';

vi.mock('../api/client', () => ({
  api: {
    getPrefs: vi.fn(() => Promise.resolve({})),
    autocalRun: vi.fn(),
    autocalStop: vi.fn(),
    autocalConfirm: vi.fn(),
    autocalHistory: vi.fn(),
    savePrefs: vi.fn(),
  },
}));

const adbReady = { connected: true, cms_tool_deployed: true };

const baseSession = {
  id: 'session-1',
  cms_data: {
    colors: [{ name: 'Red 100%', rgb: [255, 0, 0] }],
    measurements: [{ label: 'Red 100%', delta_e: 3.2 }],
    control_plan: [
      { control: 'Hue', direction: 'down', amount: 2, summary: 'Lower Hue' },
    ],
    latest_hint: true,
  },
};

describe('ColorTuner', () => {
  it('renders Color Status with colour swatches and delta_e values', () => {
    render(
      <ColorTuner
        session={baseSession}
        adbStatus={adbReady}
        onAdbApply={vi.fn()}
      />,
    );
    // "Red 100%" appears in both AutocalCard and Color Status sections
    const all = screen.getAllByText('Red 100%');
    expect(all.length).toBeGreaterThanOrEqual(2);
    // DeltaE pill renders as "ΔE 3.20" inside a span with class "de-pill"
    expect(screen.getByText('ΔE 3.20')).toBeInTheDocument();
  });

  it('renders "What to Adjust" when control_plan is present', () => {
    render(
      <ColorTuner
        session={baseSession}
        adbStatus={adbReady}
        onAdbApply={vi.fn()}
      />,
    );
    expect(screen.getByText('What to Adjust')).toBeInTheDocument();
  });

  it('does not render "What to Adjust" when latest_hint is false', () => {
    const session = { ...baseSession, cms_data: { ...baseSession.cms_data, latest_hint: false } };
    render(
      <ColorTuner session={session} adbStatus={adbReady} onAdbApply={vi.fn()} />,
    );
    expect(screen.queryByText('What to Adjust')).not.toBeInTheDocument();
  });

  it('Apply button calls onAdbApply with positive delta for direction=up', async () => {
    const onAdbApply = vi.fn();
    const session = {
      ...baseSession,
      cms_data: {
        ...baseSession.cms_data,
        control_plan: [
          { control: 'Hue', direction: 'up', amount: 3, summary: 'Raise Hue' },
        ],
      },
    };
    render(
      <ColorTuner
        session={session}
        adbStatus={adbReady}
        onAdbApply={onAdbApply}
      />,
    );
    await userEvent.click(screen.getByText('Apply'));
    expect(onAdbApply).toHaveBeenCalledOnce();
    expect(onAdbApply).toHaveBeenCalledWith('Red', 'Hue', 3);
  });

  it('Apply button calls onAdbApply with negative delta for direction=down', async () => {
    const onAdbApply = vi.fn();
    render(
      <ColorTuner
        session={baseSession}
        adbStatus={adbReady}
        onAdbApply={onAdbApply}
      />,
    );
    await userEvent.click(screen.getByText('Apply'));
    expect(onAdbApply).toHaveBeenCalledOnce();
    // direction=down, amount=2 → delta = -2 (relative adjustment)
    expect(onAdbApply).toHaveBeenCalledWith('Red', 'Hue', -2);
  });

  it('Apply all sends one call per non-hold step with correct deltas', async () => {
    const onAdbApply = vi.fn();
    const session = {
      ...baseSession,
      cms_data: {
        ...baseSession.cms_data,
        control_plan: [
          { control: 'Hue', direction: 'up', amount: 3, summary: 'Raise Hue' },
          { control: 'Saturation', direction: 'down', amount: 1, summary: 'Lower Sat' },
          { control: 'Brightness', direction: 'hold', amount: 2, summary: 'Hold Bri' },
        ],
      },
    };
    render(
      <ColorTuner
        session={session}
        adbStatus={adbReady}
        onAdbApply={onAdbApply}
      />,
    );
    await userEvent.click(screen.getByText('Apply all'));
    expect(onAdbApply).toHaveBeenCalledTimes(2);
    expect(onAdbApply).toHaveBeenCalledWith('Red', 'Hue', 3);
    expect(onAdbApply).toHaveBeenCalledWith('Red', 'Saturation', -1);
    // hold step should NOT be called
  });

  it('Reset CMS button is present when ADB is ready', () => {
    render(
      <ColorTuner session={baseSession} adbStatus={adbReady} onAdbApply={vi.fn()} />,
    );
    expect(screen.getByText('Reset All CMS to 0')).toBeInTheDocument();
  });

  it('does not render CMS measurements when there are none', () => {
    const session = { ...baseSession, cms_data: { ...baseSession.cms_data, measurements: [] } };
    render(
      <ColorTuner session={session} adbStatus={adbReady} onAdbApply={vi.fn()} />,
    );
    expect(screen.queryByText('CMS Measurements')).not.toBeInTheDocument();
  });

  it('renders CMS measurements section when there are readings', () => {
    render(
      <ColorTuner session={baseSession} adbStatus={adbReady} onAdbApply={vi.fn()} />,
    );
    expect(screen.getByText('CMS Measurements')).toBeInTheDocument();
  });

  it('deploy button shown when ADB connected but cms_tool.dex missing', () => {
    render(
      <ColorTuner
        session={baseSession}
        adbStatus={{ connected: true, cms_tool_deployed: false }}
        onAdbApply={vi.fn()}
      />,
    );
    expect(screen.getByText('Deploy cms_tool.dex')).toBeInTheDocument();
  });

  it('Reset button disabled when ADB not connected', () => {
    render(
      <ColorTuner
        session={baseSession}
        adbStatus={{ connected: false, cms_tool_deployed: false }}
        onAdbApply={vi.fn()}
      />,
    );
    const btn = screen.getByText('Reset All CMS to 0');
    expect(btn).toBeDisabled();
  });

  it('navigation buttons present', () => {
    const onPrev = vi.fn();
    const onNext = vi.fn();
    render(
      <ColorTuner
        session={baseSession}
        adbStatus={adbReady}
        onAdbApply={vi.fn()}
        onPrev={onPrev}
        onNext={onNext}
      />,
    );
    expect(screen.getByText('← Back')).toBeInTheDocument();
    expect(screen.getByText('Continue to Post-Cal Grayscale →')).toBeInTheDocument();
  });
});

const sixColours = [
  { name: 'Red', rgb: [255, 0, 0] },
  { name: 'Green', rgb: [0, 255, 0] },
  { name: 'Blue', rgb: [0, 0, 255] },
  { name: 'Cyan', rgb: [0, 255, 255] },
  { name: 'Magenta', rgb: [255, 0, 255] },
  { name: 'Yellow', rgb: [255, 255, 0] },
];

const cmsSessionWith = (measurements) => ({
  id: 'session-cms',
  cms_data: {
    colors: sixColours,
    measurements,
    control_plan: [],
    latest_hint: null,
  },
});

describe('ColorTuner — Continue button CMS completeness gate (#829)', () => {
  it('keeps Continue enabled at 0 measurements so untouched Color Tuner stays skippable', async () => {
    const onNext = vi.fn();
    render(
      <ColorTuner
        session={cmsSessionWith([])}
        adbStatus={adbReady}
        onAdbApply={vi.fn()}
        onNext={onNext}
      />,
    );
    const continueBtn = screen.getByRole('button', { name: 'Continue to Post-Cal Grayscale →' });
    expect(continueBtn).toBeEnabled();
    expect(screen.queryByText(/Measure remaining colours to continue:/i)).not.toBeInTheDocument();
    await userEvent.click(continueBtn);
    expect(onNext).toHaveBeenCalledOnce();
  });

  it('disables Continue and lists missing colours on a partial CMS pass', async () => {
    const onNext = vi.fn();
    const partial = [
      { label: 'Red', delta_e: 1.4 },
      { label: 'Green 100%', delta_e: 1.8 },
      { label: 'Blue', delta_e: 1.2 },
    ];
    render(
      <ColorTuner
        session={cmsSessionWith(partial)}
        adbStatus={adbReady}
        onAdbApply={vi.fn()}
        onNext={onNext}
      />,
    );
    const continueBtn = screen.getByRole('button', { name: 'Continue to Post-Cal Grayscale →' });
    expect(continueBtn).toBeDisabled();
    expect(
      screen.getByText('Measure remaining colours to continue: Cyan, Magenta, Yellow.'),
    ).toBeInTheDocument();
    await userEvent.click(continueBtn);
    expect(onNext).not.toHaveBeenCalled();
  });

  it('enables Continue and hides missing-colours notice when all 6/6 profile colours are measured', async () => {
    const onNext = vi.fn();
    const complete = [
      { label: 'Red', delta_e: 1.1 },
      { label: 'Green 100%', delta_e: 1.2 },
      { label: 'Blue', delta_e: 0.9 },
      { label: 'Cyan 100%', delta_e: 1.3 },
      { label: 'Magenta', delta_e: 1.0 },
      { label: 'Yellow 100%', delta_e: 1.4 },
    ];
    render(
      <ColorTuner
        session={cmsSessionWith(complete)}
        adbStatus={adbReady}
        onAdbApply={vi.fn()}
        onNext={onNext}
      />,
    );
    const continueBtn = screen.getByRole('button', { name: 'Continue to Post-Cal Grayscale →' });
    expect(continueBtn).toBeEnabled();
    expect(screen.queryByText(/Measure remaining colours to continue:/i)).not.toBeInTheDocument();
    await userEvent.click(continueBtn);
    expect(onNext).toHaveBeenCalledOnce();
  });
});

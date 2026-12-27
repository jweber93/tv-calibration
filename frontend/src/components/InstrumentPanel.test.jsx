import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, it, expect, vi } from 'vitest';
import { InstrumentPanel } from './InstrumentPanel';

function renderPanel(onMeasure, onUpload = vi.fn()) {
  return render(
    <InstrumentPanel
      session={null}
      watchStatus={{ watching: false }}
      bridgeStatus={{ ok: true }}
      bridgeUrl="http://bridge.test:7070"
      dogegenStatus={{}}
      adbStatus={null}
      argyllPrefs={{}}
      onMeasure={onMeasure}
      onSaveBridgeUrl={vi.fn()}
      onStartWatch={vi.fn()}
      onStopWatch={vi.fn()}
      onUpload={onUpload}
      onSaveDogegenConfig={vi.fn()}
      onStartDogegen={vi.fn()}
      onStopDogegen={vi.fn()}
      onScanArgyllInstruments={vi.fn()}
      onSaveArgyllInstrument={vi.fn()}
    />
  );
}

async function clickMeasure(onMeasure) {
  renderPanel(onMeasure);
  await userEvent.click(screen.getByRole('button', { name: 'Measure' }));
}

describe('InstrumentPanel Measure messages (#849)', () => {
  it('shows "Saved <label>" when the reading was saved', async () => {
    await clickMeasure(vi.fn().mockResolvedValue({ saved: true, label: 'Red' }));
    expect(await screen.findByText('Saved Red')).toBeInTheDocument();
  });

  it('shows "Not saved: <reason>" when the reading was rejected', async () => {
    await clickMeasure(
      vi.fn().mockResolvedValue({ saved: false, reason: 'Meter returned no light' })
    );
    expect(await screen.findByText('Not saved: Meter returned no light')).toBeInTheDocument();
  });

  it('shows "Triggered" when the backend only fired the meter', async () => {
    await clickMeasure(vi.fn().mockResolvedValue({ ok: true, method: 'pyautogui' }));
    expect(await screen.findByText('Triggered')).toBeInTheDocument();
  });
});

describe('InstrumentPanel upload status (#856)', () => {
  it('shows the real row count and import warnings from import_summary', async () => {
    const onUpload = vi.fn().mockResolvedValue({
      import_summary: {
        total_rows: 42,
        import_warnings: [
          'Conflicting ZRO date conventions; skipped 1 row(s).',
          'Duplicate patch; kept first occurrence.',
        ],
      },
    });
    renderPanel(vi.fn(), onUpload);
    const file = new File(['a,b\n1,2'], 'test.csv', { type: 'text/csv' });
    await userEvent.upload(document.querySelector('input[type="file"]'), file);

    expect(await screen.findByText('Imported 42 rows')).toBeInTheDocument();
    expect(
      await screen.findByText(/Conflicting ZRO date conventions; skipped 1 row\(s\)\./)
    ).toBeInTheDocument();
    expect(
      await screen.findByText(/Duplicate patch; kept first occurrence\./)
    ).toBeInTheDocument();
  });
});

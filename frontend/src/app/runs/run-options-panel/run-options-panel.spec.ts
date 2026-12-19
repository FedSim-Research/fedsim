import { TestBed } from '@angular/core/testing';
import { RUN_OPTIONS, defaultOptionValues, optionRequestFields } from '../run-options';
import { RunOptionsPanel } from './run-options-panel';

describe('advanced option hints', () => {
  it('explains an invalid value next to its input until it is corrected', async () => {
    const fixture = TestBed.createComponent(RunOptionsPanel);
    const form: HTMLElement = fixture.nativeElement;
    fixture.componentRef.setInput('options', RUN_OPTIONS.hierfl);
    const values = { ...defaultOptionValues('hierfl'), partitioning: 'label-skew', labels_per_client: 0 };
    fixture.componentRef.setInput('values', values);
    await fixture.whenStable();

    const input = form.querySelector('input[placeholder="Required"]');
    const error = form.querySelector('[role="alert"]');
    expect(error?.textContent).toContain('at least 1');
    expect(input?.getAttribute('aria-describedby')).toBe(error?.id);

    fixture.componentRef.setInput('values', { ...values, labels_per_client: 1 });
    await fixture.whenStable();
    expect(form.querySelector('[role="alert"]')).toBeNull();
    expect(input?.hasAttribute('aria-describedby')).toBe(false);
  });

  it.each(['hierfl', 'spyker'] as const)('shows required fields without setting defaults for %s', async (architecture) => {
    const fixture = TestBed.createComponent(RunOptionsPanel);
    const values = defaultOptionValues(architecture);
    fixture.componentRef.setInput('options', RUN_OPTIONS[architecture]);
    fixture.componentRef.setInput('values', values);
    fixture.detectChanges();
    await fixture.whenStable();
    const form: HTMLElement = fixture.nativeElement;
    expect(form.querySelectorAll('input[placeholder="Required"]')).toHaveLength(0);

    fixture.componentRef.setInput('values', { ...values, partitioning: 'label-skew', aggregation_delay: true });
    fixture.detectChanges();
    await fixture.whenStable();
    const fields = Array.from(form.querySelectorAll('input[placeholder="Required"]'));
    expect(fields.map(field => field.closest('label')?.textContent)).toEqual([
      expect.stringContaining('Labels per client'),
      expect.stringContaining('Aggregation throughput'),
    ]);
    const request = optionRequestFields(architecture, fixture.componentInstance.values);
    expect(request.simulation_settings['partitioning']).toBe('label-skew');
    expect(request.simulation_settings['local_holdout']).toBeUndefined();
    expect(request.simulation_settings['labels_per_client']).toBeUndefined();
  });
});

describe('aggregation response-delay warning', () => {
  it.each(['hierfl', 'spyker'] as const)('shows the scale warning only when %s delay is enabled', async (architecture) => {
    const fixture = TestBed.createComponent(RunOptionsPanel);
    fixture.componentRef.setInput('options', RUN_OPTIONS[architecture].filter(o => o.requestKey === 'aggregation_delay'));
    fixture.componentRef.setInput('values', { aggregation_delay: false });
    fixture.detectChanges();
    await fixture.whenStable();
    expect(fixture.nativeElement.querySelector('[role="note"]')).toBeNull();
    fixture.componentRef.setInput('values', { aggregation_delay: true });
    fixture.detectChanges();
    await fixture.whenStable();
    expect(fixture.nativeElement.querySelector('[role="note"]').textContent).toContain('throughput');
  });
});

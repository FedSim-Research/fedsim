import { Architecture } from '../domain/topology';

/**
 * Declarative description of an optional, architecture-specific run control.
 * New controls (or architectures) are added here; the start dialog renders them
 * generically and the request mapping copies them under `requestKey`.
 */
export type RunOptionSection = 'simulation' | 'algorithm';

interface RunOptionBase {
  /** Backend field name (snake_case). */
  requestKey: string;
  label: string;
  help: string;
  /** Visible when an experimental flag is enabled, without opening a tooltip. */
  warning?: string;
  section: RunOptionSection;
  /** Request block the value belongs to. */
  target: 'simulation_settings' | 'spyker_config';
}

export interface ChoiceOption extends RunOptionBase {
  kind: 'choice';
  choices: readonly string[];
  choiceLabels?: Readonly<Record<string, string>>;
  defaultValue: string;
}

export interface NumberOption extends RunOptionBase {
  kind: 'number';
  placeholder?: string;
  /** Inclusive lower bound unless `exclusiveMin` is set. */
  min: number;
  exclusiveMin?: boolean;
  /** Exclusive upper bound. */
  maxExclusive?: number;
  integer?: boolean;
  /** `null` means unset: the backend keeps its default. */
  defaultValue: number | null;
}

export interface FlagOption extends RunOptionBase {
  kind: 'flag';
  defaultValue: boolean;
}

export type RunOption = ChoiceOption | NumberOption | FlagOption;
export type RunOptionValue = string | number | boolean | null;
export type RunOptionValues = Record<string, RunOptionValue>;

const DATA_OPTIONS: readonly RunOption[] = [
  {
    kind: 'choice', requestKey: 'event_order', label: 'Event ordering', section: 'simulation',
    target: 'simulation_settings', choices: ['completion', 'parent'], defaultValue: 'completion',
    help: 'Completion order follows the workers as they finish. Parent order waits for the current batch and queues follow-up events in the original request order. Fixed seeds alone do not guarantee identical runs.',
  },
  {
    kind: 'choice', requestKey: 'partitioning', label: 'Data partitioning', section: 'simulation',
    target: 'simulation_settings', choices: ['iid', 'label-skew'], defaultValue: 'iid',
    choiceLabels: { iid: 'IID', 'label-skew': 'Label skew' },
    help: 'IID gives each client an equal share of shuffled data. Label skew limits the number of classes per client.',
  },
  {
    kind: 'number', requestKey: 'labels_per_client', label: 'Labels per client', section: 'simulation',
    target: 'simulation_settings', min: 1, integer: true, defaultValue: null,
    placeholder: 'Only for label skew',
    help: 'Choose how many distinct classes each client receives when using label skew.',
  },
  {
    kind: 'number', requestKey: 'local_holdout', label: 'Local holdout', section: 'simulation',
    target: 'simulation_settings', min: 0, maxExclusive: 1, defaultValue: null,
    placeholder: 'Default 0.2 (20%)',
    help: 'Fraction of each client’s data held out of training. Enter 0 to train on all examples.',
  },
];

/** Optional controls per architecture; an architecture without extras maps to []. */
export const RUN_OPTIONS: Readonly<Record<Architecture, readonly RunOption[]>> = {
  hierfl: [
    ...DATA_OPTIONS,
    {
      kind: 'number', requestKey: 'edge_rounds', label: 'Edge rounds', section: 'algorithm',
      target: 'simulation_settings', min: 1, integer: true, defaultValue: null,
      placeholder: 'Default 1',
      help: 'Number of times each edge server aggregates client models per coordinator round.',
    },
    {
      kind: 'flag', requestKey: 'aggregation_delay', label: 'Aggregation delay', section: 'algorithm',
      target: 'simulation_settings', defaultValue: false,
      help: 'Delay coordinator broadcasts only. Model state updates immediately; edge work and server queues are not modeled.',
      warning: 'Enter the measured throughput in bytes/s. The delay applies to the broadcast only. The model updates immediately.',
    },
    {
      kind: 'number', requestKey: 'aggregation_bytes_per_second', label: 'Aggregation throughput (bytes/s)', section: 'algorithm',
      target: 'simulation_settings', min: 0, exclusiveMin: true, defaultValue: null,
      help: 'Required for aggregation response delay. Supply separately measured input-byte throughput; training compute factors are not used. Applied uniformly to coordinator aggregation.',
    },
  ],
  spyker: [
    ...DATA_OPTIONS,
    {
      kind: 'choice', requestKey: 'age_merge', label: 'Peer age merge', section: 'algorithm',
      target: 'spyker_config', choices: ['monotonic', 'weighted'], defaultValue: 'monotonic',
      help: 'Monotonic rounds the model age and prevents decreases. Weighted allows fractional ages and can lower the age after an exchange.',
    },
    {
      kind: 'flag', requestKey: 'sample_weighting', label: 'Sample weighting', section: 'algorithm',
      target: 'spyker_config', defaultValue: false,
      help: 'Scale each client blend by its training-set size relative to the server mean.',
    },
    {
      kind: 'flag', requestKey: 'age_announcements', label: 'Age announcements', section: 'algorithm',
      target: 'spyker_config', defaultValue: false,
      help: 'Servers without the token notify the token holder when a sync threshold is reached (RcvAge).',
    },
    {
      kind: 'flag', requestKey: 'fifo_links', label: 'FIFO server links', section: 'algorithm',
      target: 'spyker_config', defaultValue: false,
      help: 'Deliver server-to-server messages in send order per link.',
    },
    {
      kind: 'flag', requestKey: 'aggregation_delay', label: 'Aggregation delay', section: 'algorithm',
      target: 'spyker_config', defaultValue: false,
      help: 'Delay the next fit for the replying client. Model state updates immediately; no busy-server queue is modeled.',
      warning: 'Enter the measured throughput in bytes/s. The delay applies to the client’s next training task. The model updates immediately.',
    },
    {
      kind: 'number', requestKey: 'aggregation_bytes_per_second', label: 'Aggregation throughput (bytes/s)', section: 'algorithm',
      target: 'spyker_config', min: 0, exclusiveMin: true, defaultValue: null,
      help: 'Required for aggregation response delay. Supply separately measured input-byte throughput; training compute factors are not used. Applied uniformly to server aggregation.',
    },
    {
      kind: 'number', requestKey: 'sync_timeout', label: 'Sync timeout (s)', section: 'algorithm',
      target: 'spyker_config', min: 0, exclusiveMin: true, defaultValue: null,
      placeholder: 'No timeout',
      help: 'How long to wait for an incomplete exchange before releasing the token, in simulated seconds.',
    },
  ],
};

export function defaultOptionValues(architecture: Architecture): RunOptionValues {
  return Object.fromEntries(RUN_OPTIONS[architecture].map((o) => [o.requestKey, o.defaultValue]));
}

/** Returns a readable error for an invalid value, or null. */
export function validateOption(option: RunOption, value: RunOptionValue): string | null {
  if (value === null || value === undefined) return null;
  switch (option.kind) {
    case 'choice':
      return option.choices.includes(value as string) ? null : `${option.label} must be one of ${option.choices.join(', ')}`;
    case 'flag':
      return typeof value === 'boolean' ? null : `${option.label} must be true or false`;
    case 'number': {
      if (typeof value !== 'number' || !Number.isFinite(value)) return `${option.label} must be a number`;
      if (option.integer && !Number.isInteger(value)) return `${option.label} must be a whole number`;
      if (option.exclusiveMin ? value <= option.min : value < option.min) {
        return `${option.label} must be ${option.exclusiveMin ? 'greater than' : 'at least'} ${option.min}`;
      }
      if (option.maxExclusive !== undefined && value >= option.maxExclusive) {
        return `${option.label} must be less than ${option.maxExclusive}`;
      }
      return null;
    }
  }
}

/** Keep the form hints and validation in sync when a related setting changes. */
export function isOptionRequired(key: string, values: RunOptionValues): boolean {
  return (key === 'labels_per_client' && values['partitioning'] === 'label-skew')
    || (key === 'aggregation_bytes_per_second' && values['aggregation_delay'] === true);
}

export function validateOptionValues(architecture: Architecture, values: RunOptionValues): string[] {
  const errors = RUN_OPTIONS[architecture]
    .map((option) => validateOption(option, values[option.requestKey] ?? null))
    .filter((error): error is string => error !== null)
    .map((error) => `${architecture}: ${error}`);
  if (isOptionRequired('labels_per_client', values) && values['labels_per_client'] == null) {
    errors.push(`${architecture}: label-skew partitioning requires labels per client`);
  }
  if (isOptionRequired('aggregation_bytes_per_second', values) && values['aggregation_bytes_per_second'] == null) {
    errors.push(`${architecture}: aggregation response delay requires aggregation throughput (bytes/s)`);
  }
  return errors;
}

export type OptionRequestFields = Record<RunOption['target'], Record<string, RunOptionValue>>;

/** Splits set values into their request blocks; unset values are omitted. */
export function optionRequestFields(
  architecture: Architecture,
  values: RunOptionValues,
): OptionRequestFields {
  const result: OptionRequestFields = { simulation_settings: {}, spyker_config: {} };
  for (const option of RUN_OPTIONS[architecture]) {
    const value = values[option.requestKey];
    if (value !== null && value !== undefined) result[option.target][option.requestKey] = value;
  }
  return result;
}

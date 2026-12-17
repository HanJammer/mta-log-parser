/**
 * Unsaved changes of the settings panel. Kept outside the component tree so they survive switching
 * tabs or visiting another page; a reload or closing the tab asks first. Secret values typed here stay
 * in memory only and are dropped on save or discard.
 */
import { useSyncExternalStore } from 'react';
import type { SettingItem, SettingValue } from '../../api/admin';

/** What an input holds: text for str/int/float/list/enum, a boolean for switches. */
export type DraftValue = string | boolean;

export interface Draft {
  values: Readonly<Record<string, DraftValue>>;
  reset: readonly string[];
  /** messages of the last refused save, per key; editing a key drops its message */
  errors: Readonly<Record<string, string>>;
}

const EMPTY: Draft = { values: {}, reset: [], errors: {} };

function without<T>(obj: Readonly<Record<string, T>>, key: string): Record<string, T> {
  const copy = { ...obj };
  delete copy[key];
  return copy;
}
let state: Draft = EMPTY;
/** login the changes belong to: another login in the same tab starts with none */
let owner: string | null = null;
const listeners = new Set<() => void>();

function onBeforeUnload(e: BeforeUnloadEvent) {
  e.preventDefault();
}

function set(next: Draft) {
  state = next;
  if (draftCount(next) > 0) window.addEventListener('beforeunload', onBeforeUnload);
  else window.removeEventListener('beforeunload', onBeforeUnload);
  listeners.forEach((l) => l());
}

export const draftStore = {
  get: () => state,
  subscribe(listener: () => void) {
    listeners.add(listener);
    return () => listeners.delete(listener);
  },
  /** `null` drops the change of this key. */
  setValue(key: string, value: DraftValue | null) {
    const values = without(state.values, key);
    if (value !== null) values[key] = value;
    set({ values, reset: state.reset.filter((k) => k !== key), errors: without(state.errors, key) });
  },
  setReset(key: string, on: boolean) {
    set({
      values: without(state.values, key),
      reset: on ? [...new Set([...state.reset, key])] : state.reset.filter((k) => k !== key),
      errors: without(state.errors, key),
    });
  },
  setErrors(errors: Record<string, string>) {
    set({ ...state, errors });
  },
  clear() {
    set(EMPTY);
  },
  claim(login: string | null) {
    if (owner !== login) {
      owner = login;
      if (state !== EMPTY) set(EMPTY);
    }
  },
};

export function useDraft(): Draft {
  return useSyncExternalStore(draftStore.subscribe, draftStore.get);
}

export function draftCount(d: Draft): number {
  return Object.keys(d.values).length + d.reset.length;
}

// --- conversions ------------------------------------------------------------------------------------

/** The input value for a stored value. */
export function toInput(item: SettingItem): DraftValue {
  const v = item.value;
  if (item.type === 'bool') return v === true;
  if (item.secret) return '';
  if (Array.isArray(v)) return v.join('\n');
  return v === null || v === undefined ? '' : String(v);
}

/** The JSON value sent for an input; the server validates (numbers typed as text are fine). */
export function fromInput(item: SettingItem, input: DraftValue): SettingValue {
  if (typeof input === 'boolean') return input;
  if (item.type === 'list') {
    return input
      .split(/[\n,]/)
      .map((s) => s.trim())
      .filter(Boolean);
  }
  if (item.secret) return input; // a password is sent exactly as typed
  if (item.type === 'int' || item.type === 'float') {
    const text = input.trim();
    if (!text) return null;
    const n = Number(text);
    return Number.isFinite(n) ? n : text;
  }
  return item.type === 'enum' ? input : input.trim();
}

/** Display text of a value (env / default previews, read-only bootstrap values). */
export function formatValue(v: SettingValue | undefined, empty: string, on: string, off: string): string {
  if (v === null || v === undefined || v === '') return empty;
  if (typeof v === 'boolean') return v ? on : off;
  if (Array.isArray(v)) return v.length ? v.join(', ') : empty;
  return String(v);
}

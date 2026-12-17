import { useCallback, useMemo } from 'react';
import { useSearchParams } from 'react-router-dom';
import i18n from '../i18n';
import { toast } from '../ui/toast';
import { parseSearch, toSearchParams, withLogWindow, type Filters, type ListState } from './filters';
import { getPrefs, usePrefs } from './prefs';

/** List state (filters, page, sort, open message) mirrored in the URL query string. */
export function useListState() {
  const [search, setSearch] = useSearchParams();
  const { defaultRange, threads: defaultThreads } = usePrefs();
  const key = search.toString();
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const state = useMemo(() => parseSearch(search, defaultRange, defaultThreads), [key, defaultRange, defaultThreads]);

  const update = useCallback(
    (patch: Partial<ListState> | ((s: ListState) => Partial<ListState>), opts: { push?: boolean } = {}) => {
      // the preference may have changed in this same event (thread toggle): read it now, not from the render
      const threadsPref = getPrefs().threads;
      const current = parseSearch(new URLSearchParams(window.location.search), defaultRange, threadsPref);
      const delta = typeof patch === 'function' ? patch(current) : patch;
      const next = { ...current, ...delta };
      setSearch(toSearchParams(next, { defaultRange, defaultThreads: threadsPref }), { replace: !opts.push });
    },
    [setSearch, defaultRange],
  );

  /** Replaces filters and goes back to page 1. */
  const setFilters = useCallback(
    (f: Filters | ((f: Filters) => Filters)) =>
      update((s) => {
        const next = typeof f === 'function' ? f(s.filters) : f;
        const fixed = withLogWindow(next);
        if (fixed !== next) toast('info', i18n.t('logSearch.windowForced'));
        return { filters: fixed, page: 1 };
      }),
    [update],
  );

  return { state, update, setFilters };
}

/** Query string with only the filters (for links between Messages and Statistics). */
export function filtersOnlySearch(search: string, defaultRange: ListState['filters']['range']): string {
  const s = parseSearch(new URLSearchParams(search), defaultRange, getPrefs().threads);
  const qs = toSearchParams({ filters: s.filters, page: 1, order: s.order, dir: s.dir }, { defaultRange }).toString();
  return qs ? `?${qs}` : '';
}

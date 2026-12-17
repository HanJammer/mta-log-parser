/** API tokens (2.10) - see docs/DESIGN-v2.md, "REST API and MCP". */
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { api } from './client';
import type { AuthMode } from './types';

export type TokenScope = 'api' | 'mcp';

export interface ApiToken {
  id: string;
  name: string;
  /** `mlp_` and the next 6 characters: enough to recognise a token, useless to use it */
  prefix: string;
  mode: AuthMode;
  login: string;
  scopes: TokenScope[];
  /** null = every server the owner may see */
  servers: string[] | null;
  created_at: string | null;
  created_by: string | null;
  /** null = never */
  expires_at: string | null;
  last_used_at: string | null;
  last_used_ip: string | null;
  expired: boolean;
}

export interface OwnTokens {
  tokens: ApiToken[];
  may_create: boolean;
  /** API_TOKEN_MAX_DAYS, 0 = tokens may never expire */
  max_days: number;
  api_enabled: boolean;
  mcp_enabled: boolean;
}

export interface NewToken {
  name: string;
  scopes: TokenScope[];
  expires_days: number | null;
  servers: string[] | null;
}

export const tokenKeys = {
  own: ['tokens', 'own'] as const,
  all: ['tokens', 'all'] as const,
};

export function useOwnTokens() {
  return useQuery({ queryKey: tokenKeys.own, queryFn: () => api.get<OwnTokens>('/tokens'), retry: false });
}

export function useAllTokens() {
  return useQuery({ queryKey: tokenKeys.all, queryFn: () => api.get<{ tokens: ApiToken[] }>('/admin/tokens'), retry: false });
}

export function useTokenMutations() {
  const qc = useQueryClient();
  const done = () => {
    void qc.invalidateQueries({ queryKey: tokenKeys.own });
    void qc.invalidateQueries({ queryKey: tokenKeys.all });
  };
  return {
    create: useMutation({
      mutationFn: (body: NewToken) => api.post<{ token: string; entry: ApiToken }>('/tokens', body),
      onSuccess: done,
    }),
    revoke: useMutation({ mutationFn: (id: string) => api.del(`/tokens/${encodeURIComponent(id)}`), onSuccess: done }),
  };
}

/**
 * MCP connectors (连接器) — the user's remote MCP servers. The agent uses
 * them with `dra-mcp` in the sandbox; a connector's credential is write-only
 * (sent on create / update, never returned — `auth.readable` says whether the
 * stored value can still be decrypted).
 *
 * An `mcp` live event (another tab, or a test finished) re-reads the list
 * when it has been loaded.
 */
import { create } from 'zustand';
import { api } from './taskStore';

export interface McpTool {
  name: string;
  description: string;
  /** The server's own hints (MCP annotations); null/undefined = not stated. */
  read_only?: boolean | null;
  destructive?: boolean | null;
}

/** One 常用连接器 entry (backend mcp_catalog.py). */
export interface McpCatalogEntry {
  id: string;
  title: string;
  url: string;
  auth: 'oauth' | 'none' | 'token';
  category: string;
  description: string;
  sandbox_only?: boolean;
  token?: { header: string; format: string; hint: string; help_url: string };
}

export interface McpServer {
  id: string;
  name: string;
  url: string;
  host: string;
  description: string;
  enabled: boolean;
  auth: { header: string; format: string; readable: boolean } | null;
  /** OAuth sign-in (servers that answered 401 with OAuth metadata). */
  oauth: { status: 'needs_login' | 'authorized'; issuer: string; scopes: string; expires_at: number | null } | null;
  tools: McpTool[];
  /** Tool names the user switched off — hidden from the agent. */
  disabled_tools: string[];
  server_info: {
    name?: string; title?: string; version?: string; instructions?: string;
    /** 'sandbox' when the backend could not reach the server and the test ran in a sandbox. */
    checked_via?: 'backend' | 'sandbox';
  } | null;
  checked_at: string | null;
  check_error: string | null;
  created_at: string;
  updated_at: string;
}

export interface McpAuthInput {
  header?: string;
  format?: string;
  /** Omitted on update = keep the stored value. */
  value?: string;
}

export interface McpServerInput {
  name: string;
  url: string;
  description: string;
  auth?: McpAuthInput | null;
}

interface McpState {
  servers: McpServer[];
  max: number;
  enabled: boolean;
  loaded: boolean;
  /** Ids whose 测试连接 is running. */
  testing: Record<string, true>;
  catalog: McpCatalogEntry[];
  fetchCatalog: () => Promise<void>;
  /** One-click add (OAuth / no-auth entries); returns the tested row. */
  addFromCatalog: (entryId: string) => Promise<McpServer>;
  fetch: () => Promise<void>;
  refreshIfLoaded: () => void;
  create: (input: McpServerInput) => Promise<McpServer>;
  update: (id: string, patch: Partial<McpServerInput> & {
    enabled?: boolean; clear_auth?: boolean; disabled_tools?: string[];
  }) => Promise<McpServer>;
  remove: (id: string) => Promise<void>;
  test: (id: string) => Promise<McpServer>;
  /** The provider's authorization URL (the page opens it in a popup). */
  oauthStart: (id: string) => Promise<string>;
  oauthLogout: (id: string) => Promise<McpServer>;
}

export const useMcpStore = create<McpState>((set, get) => {
  const put = (row: McpServer) =>
    set(s => ({ servers: s.servers.some(x => x.id === row.id)
      ? s.servers.map(x => (x.id === row.id ? row : x))
      : [...s.servers, row].sort((a, b) => a.name.localeCompare(b.name)) }));

  return {
    servers: [],
    max: 0,
    enabled: true,
    loaded: false,
    testing: {},
    catalog: [],

    fetchCatalog: async () => {
      const out = await api<{ entries: McpCatalogEntry[] }>('/mcp-servers/catalog');
      set({ catalog: out.entries });
    },

    addFromCatalog: async (entryId) => {
      const row = await api<McpServer>(`/mcp-servers/catalog/${entryId}`, { method: 'POST' });
      put(row);
      return row;
    },

    fetch: async () => {
      const out = await api<{ servers: McpServer[]; max: number; enabled: boolean }>('/mcp-servers');
      set({ servers: out.servers, max: out.max, enabled: out.enabled, loaded: true });
    },

    refreshIfLoaded: () => {
      if (get().loaded) get().fetch().catch(() => { /* next event / visit retries */ });
    },

    create: async (input) => {
      const row = await api<McpServer>('/mcp-servers', { method: 'POST', body: JSON.stringify(input) });
      put(row);
      return row;
    },

    update: async (id, patch) => {
      const row = await api<McpServer>(`/mcp-servers/${id}`, { method: 'PATCH', body: JSON.stringify(patch) });
      put(row);
      return row;
    },

    remove: async (id) => {
      await api(`/mcp-servers/${id}`, { method: 'DELETE' });
      set(s => ({ servers: s.servers.filter(x => x.id !== id) }));
    },

    oauthStart: async (id) => {
      const out = await api<{ authorize_url: string }>(`/mcp-servers/${id}/oauth/start`, {
        method: 'POST', body: JSON.stringify({ origin: window.location.origin }),
      });
      return out.authorize_url;
    },

    oauthLogout: async (id) => {
      const row = await api<McpServer>(`/mcp-servers/${id}/oauth`, { method: 'DELETE' });
      put(row);
      return row;
    },

    test: async (id) => {
      set(s => ({ testing: { ...s.testing, [id]: true } }));
      try {
        const row = await api<McpServer>(`/mcp-servers/${id}/test`, { method: 'POST' });
        put(row);
        return row;
      } finally {
        set(s => {
          const testing = { ...s.testing };
          delete testing[id];
          return { testing };
        });
      }
    },
  };
});

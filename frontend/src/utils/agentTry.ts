import type { AgentProtocol, AgentTool, AgentToolProperty, AgentToolSchema, AgentTryResult } from '../types';

/** What one Try agent access call came to, in a line: whether the agent got an answer, and if not why. */
export type AgentTrySummary = { ok: boolean; label: string; line: string };

type McpResponse = {
  error?: { code: number; message: string };
  result?: { content?: { type: string; text: string }[]; isError?: boolean };
};

function mcpText(response: McpResponse): string | null {
  return response.result?.content?.find((item) => item.type === 'text')?.text ?? null;
}

function parsed(text: string): unknown {
  try {
    return JSON.parse(text);
  } catch {
    return text;
  }
}

/** The data the agent got: for MCP the tool's text, read as JSON; for REST the body. */
export function answerData(result: AgentTryResult): unknown {
  if (result.protocol === 'mcp') {
    const response = (result.response ?? {}) as McpResponse;
    if (response.error) return response;
    const text = mcpText(response);
    return text === null ? response : parsed(text);
  }
  return result.response;
}

function countLine(data: unknown, tool: string): string {
  if (Array.isArray(data)) return `${data.length} ${data.length === 1 ? 'item' : 'items'} came back.`;
  return `The ${tool} tool answered.`;
}

function detail(response: unknown): string | null {
  if (response && typeof response === 'object' && 'detail' in response) {
    const value = (response as { detail: unknown }).detail;
    if (typeof value === 'string') return value;
    if (Array.isArray(value)) return value.map((item) => (item && typeof item === 'object' && 'msg' in item ? String((item as { msg: unknown }).msg) : String(item))).join('; ');
  }
  return typeof response === 'string' && response ? response : null;
}

export function summarize(result: AgentTryResult): AgentTrySummary {
  if (result.protocol === 'mcp') {
    const response = (result.response ?? {}) as McpResponse;
    if (response.error) return { ok: false, label: 'Refused', line: response.error.message };
    if (response.result?.isError) return { ok: false, label: 'Tool failed', line: mcpText(response) ?? 'The tool failed.' };
    return { ok: true, label: `HTTP ${result.status}`, line: countLine(answerData(result), result.tool) };
  }
  if (result.status >= 200 && result.status < 300) return { ok: true, label: `HTTP ${result.status}`, line: countLine(result.response, result.tool) };
  return { ok: false, label: `HTTP ${result.status}`, line: detail(result.response) ?? `The request failed with HTTP ${result.status}.` };
}

export function pretty(value: unknown): string {
  return typeof value === 'string' ? value : JSON.stringify(value, null, 2);
}

/** The request as an agent sends it, with the token left as a placeholder. */
export function requestText(result: AgentTryResult, base?: string): string {
  const target = base ? `${base.replace(/\/+$/, '')}${result.request.path}` : result.request.path;
  const lines = [`${result.request.method} ${target}`, 'Authorization: Bearer <token>'];
  if (result.request.body !== null && result.request.body !== undefined) {
    lines.push('Content-Type: application/json', '', pretty(result.request.body));
  }
  return lines.join('\n');
}

export type AgentRequest = AgentTryResult['request'];

/** The request an agent would send for this tool and these arguments, before anything is sent: one
 * address for every MCP tool; for REST the tool's route with its path parameters filled in, the rest
 * as the query (GET) or the body (`payload` for the case updates). Mirrors backend/app/api/agents.py. */
export function previewRequest(protocol: AgentProtocol, tool: AgentTool, args: Record<string, unknown>, mcpPath = '/mcp'): AgentRequest {
  if (protocol === 'mcp') {
    return { method: 'POST', path: mcpPath, body: { jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: tool.name, arguments: args } } };
  }
  const rest: Record<string, unknown> = { ...args };
  const path = tool.path.replace(/\{(\w+)\}/g, (whole, name: string) => {
    const value = rest[name];
    delete rest[name];
    return value === undefined || value === null || value === '' ? whole : encodeURIComponent(String(value));
  });
  if (tool.method === 'GET') {
    const query = new URLSearchParams(Object.entries(rest).filter(([, value]) => value !== undefined && value !== null && value !== '').map(([key, value]) => [key, String(value)])).toString();
    return { method: 'GET', path: query ? `${path}?${query}` : path, body: null };
  }
  const body = 'payload' in rest ? rest.payload : Object.keys(rest).length ? rest : null;
  return { method: tool.method, path, body };
}

/** The address agents use, without a trailing slash: OPS_SIGNALS_PUBLIC_URL when set, else this page's
 * own address (the web UI passes /mcp and /api/ on to the backend). */
export function defaultAgentBase(publicUrl: string | null | undefined, origin: string): string {
  return (publicUrl || origin).replace(/\/+$/, '');
}

export function fullUrl(base: string, path: string): string {
  return `${base.replace(/\/+$/, '')}${path}`;
}

/** The request as a curl command. The browser never sees a token, so it stays <token>. */
export function curlFor(request: AgentRequest, base = 'https://<backend>'): string {
  const parts = [`curl -s -X ${request.method} "${fullUrl(base, request.path)}"`, '-H "Authorization: Bearer <token>"'];
  if (request.body !== null && request.body !== undefined) {
    parts.push('-H "Content-Type: application/json"', `-d '${JSON.stringify(request.body).replace(/'/g, "'\\''")}'`);
  }
  return parts.join(' ');
}

export type FieldKind = 'text' | 'number' | 'boolean' | 'select' | 'json';

export function fieldKind(property: AgentToolProperty): FieldKind {
  if (property.enum?.length) return 'select';
  const type = Array.isArray(property.type) ? property.type.find((item) => item !== 'null') : property.type;
  if (type === 'integer' || type === 'number') return 'number';
  if (type === 'boolean') return 'boolean';
  if (type === 'object' || type === 'array') return 'json';
  return 'text';
}

export function schemaFields(schema: AgentToolSchema): { name: string; property: AgentToolProperty; required: boolean; kind: FieldKind }[] {
  const required = new Set(schema.required ?? []);
  return Object.entries(schema.properties ?? {}).map(([name, property]) => ({ name, property, required: required.has(name), kind: fieldKind(property) }));
}

/** The tool's arguments from the form: empty fields left out, numbers and JSON read as such. Throws
 * with the field's name when a JSON field doesn't parse. */
export function argumentsFromFields(schema: AgentToolSchema, values: Record<string, string>): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const field of schemaFields(schema)) {
    const raw = (values[field.name] ?? '').trim();
    if (raw === '') continue;
    if (field.kind === 'number') {
      const number = Number(raw);
      out[field.name] = Number.isNaN(number) ? raw : number;
    } else if (field.kind === 'boolean') {
      out[field.name] = raw === 'true';
    } else if (field.kind === 'json') {
      try {
        out[field.name] = JSON.parse(raw);
      } catch {
        throw new Error(`${field.name} isn't valid JSON.`);
      }
    } else if (field.kind === 'select' && field.property.enum?.some((option) => typeof option === 'number')) {
      out[field.name] = Number(raw);
    } else {
      out[field.name] = raw;
    }
  }
  return out;
}

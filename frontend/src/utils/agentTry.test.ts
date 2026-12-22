import { describe, expect, it } from 'vitest';
import type { AgentTryResult } from '../types';
import { answerData, argumentsFromFields, curlFor, defaultAgentBase, previewRequest, requestText, schemaFields, summarize } from './agentTry';
import type { AgentTool } from '../types';

function mcp(response: unknown, tool = 'findings'): AgentTryResult {
  return { protocol: 'mcp', act_as: 'read', tool, request: { method: 'POST', path: '/mcp', body: { jsonrpc: '2.0', id: 1 } }, status: 200, duration_ms: 12, response };
}

function rest(status: number, response: unknown, tool = 'finding'): AgentTryResult {
  return { protocol: 'rest', act_as: 'read', tool, request: { method: 'GET', path: '/api/mcp/findings/7', body: null }, status, duration_ms: 5, response };
}

describe('summarize', () => {
  it('counts what an MCP tool sent back and reads its text as JSON', () => {
    const result = mcp({ jsonrpc: '2.0', id: 1, result: { content: [{ type: 'text', text: '[{"id":1},{"id":2}]' }], isError: false } });
    expect(summarize(result)).toEqual({ ok: true, label: 'HTTP 200', line: '2 items came back.' });
    expect(answerData(result)).toEqual([{ id: 1 }, { id: 2 }]);
  });

  it('says why MCP refused or the tool failed', () => {
    expect(summarize(mcp({ error: { code: -32602, message: 'update_rca changes data' } }))).toEqual({ ok: false, label: 'Refused', line: 'update_rca changes data' });
    expect(summarize(mcp({ result: { content: [{ type: 'text', text: 'Missing argument: service' }], isError: true } }))).toMatchObject({ ok: false, line: 'Missing argument: service' });
  });

  it('reads a REST answer and its error detail', () => {
    expect(summarize(rest(200, { id: 7 }))).toEqual({ ok: true, label: 'HTTP 200', line: 'The finding tool answered.' });
    expect(summarize(rest(403, { detail: 'This token opens only the read-only tools' }))).toEqual({ ok: false, label: 'HTTP 403', line: 'This token opens only the read-only tools' });
    expect(summarize(rest(422, { detail: [{ msg: 'Field required' }] })).line).toBe('Field required');
    expect(summarize(rest(500, null)).line).toBe('The request failed with HTTP 500.');
  });
});

describe('request and curl', () => {
  it('keep the token a placeholder', () => {
    const result = mcp({}, 'health');
    expect(requestText(result)).toBe('POST /mcp\nAuthorization: Bearer <token>\nContent-Type: application/json\n\n{\n  "jsonrpc": "2.0",\n  "id": 1\n}');
    expect(curlFor(result.request)).toBe(`curl -s -X POST "https://<backend>/mcp" -H "Authorization: Bearer <token>" -H "Content-Type: application/json" -d '{"jsonrpc":"2.0","id":1}'`);
    expect(curlFor(rest(200, {}).request, 'http://localhost:5184/')).toBe('curl -s -X GET "http://localhost:5184/api/mcp/findings/7" -H "Authorization: Bearer <token>"');
    expect(requestText(rest(200, {}), 'https://ops.example.com')).toMatch(/^GET https:\/\/ops\.example\.com\/api\/mcp\/findings\/7\n/);
  });

  it("escapes a quote in the body so the command still runs", () => {
    const result = { ...mcp({}), request: { method: 'POST', path: '/mcp', body: { text: "it's" } } };
    expect(curlFor(result.request)).toContain(`-d '{"text":"it'\\''s"}'`);
  });
});

describe('arguments from the form', () => {
  const schema = {
    type: 'object',
    properties: {
      finding_id: { type: 'integer' },
      service: { type: 'string' },
      same_service_only: { type: 'boolean' },
      window: { type: 'string', enum: ['6h', '24h'] },
      payload: { type: 'object' },
    },
    required: ['finding_id'],
  };

  it('turns each field into the type the tool takes and leaves empty ones out', () => {
    expect(schemaFields(schema).map((field) => [field.name, field.kind, field.required])).toEqual([
      ['finding_id', 'number', true], ['service', 'text', false], ['same_service_only', 'boolean', false], ['window', 'select', false], ['payload', 'json', false],
    ]);
    expect(argumentsFromFields(schema, { finding_id: '812', service: '', same_service_only: 'false', window: '24h', payload: '{"a":1}' }))
      .toEqual({ finding_id: 812, same_service_only: false, window: '24h', payload: { a: 1 } });
  });

  it('names a JSON field that does not parse', () => {
    expect(() => argumentsFromFields(schema, { payload: '{nope' })).toThrow("payload isn't valid JSON.");
  });
});

describe('the request before it is sent', () => {
  const tool = (name: string, method: string, path: string): AgentTool => ({ name, description: '', method, path, read_only: method === 'GET', input_schema: {} });

  it('is one address for every MCP tool', () => {
    expect(previewRequest('mcp', tool('findings', 'GET', '/api/mcp/findings'), { service: 'checkout' })).toEqual({
      method: 'POST', path: '/mcp', body: { jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: 'findings', arguments: { service: 'checkout' } } },
    });
  });

  it('is the tool route for REST, like the backend builds it', () => {
    expect(previewRequest('rest', tool('findings', 'GET', '/api/mcp/findings'), { service: 'checkout api', limit: 5, category: '' }))
      .toEqual({ method: 'GET', path: '/api/mcp/findings?service=checkout+api&limit=5', body: null });
    expect(previewRequest('rest', tool('finding', 'GET', '/api/mcp/findings/{finding_id}'), {}).path).toBe('/api/mcp/findings/{finding_id}');
    expect(previewRequest('rest', tool('update_rca', 'PATCH', '/api/mcp/cases/{case_id}/rca'), { case_id: 4, payload: { a: 1 } }))
      .toEqual({ method: 'PATCH', path: '/api/mcp/cases/4/rca', body: { a: 1 } });
    expect(previewRequest('rest', tool('assistant_chat', 'POST', '/api/mcp/assistant/chat'), { message: 'hi' }).body).toEqual({ message: 'hi' });
  });

  it('goes to OPS_SIGNALS_PUBLIC_URL when set, else this page', () => {
    expect(defaultAgentBase('https://ops.example.com/', 'http://localhost:5174')).toBe('https://ops.example.com');
    expect(defaultAgentBase(null, 'http://localhost:5174')).toBe('http://localhost:5174');
  });
});

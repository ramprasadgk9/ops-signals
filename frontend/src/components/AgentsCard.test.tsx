import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AgentsCard } from './AgentsCard';
import { api } from '../api/queries';
import type { AgentStatus } from '../types';

vi.mock('../api/queries', () => ({ api: { agentStatus: vi.fn(), tryAgentCall: vi.fn() } }));

const status: AgentStatus = {
  mcp_path: '/mcp',
  public_url: null,
  tokens: { mcp_read: true, mcp_write: false, api: true },
  open_without_token: false,
  tools: [
    { name: 'findings', description: 'Problems found in the metrics.', method: 'GET', path: '/api/mcp/findings', read_only: true,
      input_schema: { type: 'object', properties: { service: { type: 'string' } } } },
    { name: 'finding', description: 'One finding.', method: 'GET', path: '/api/mcp/findings/{finding_id}', read_only: true,
      input_schema: { type: 'object', properties: { finding_id: { type: 'integer' } }, required: ['finding_id'] } },
    { name: 'update_rca', description: "Write a case's root cause.", method: 'PATCH', path: '/api/mcp/cases/{case_id}/rca', read_only: false,
      input_schema: { type: 'object', properties: { case_id: { type: 'integer' }, payload: { type: 'object' } }, required: ['case_id', 'payload'] } },
  ],
};

function renderCard() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={queryClient}><AgentsCard /></QueryClientProvider>);
}

async function openTry() {
  renderCard();
  const button = await screen.findByRole('button', { name: 'Try it' });
  await waitFor(() => expect(button.hasAttribute('disabled')).toBe(false));
  fireEvent.click(button);
  return screen.findByRole('dialog');
}

function memoryStorage(): Storage {
  const items = new Map<string, string>();
  return {
    get length() { return items.size; },
    clear: () => items.clear(),
    getItem: (key: string) => items.get(key) ?? null,
    key: (index: number) => [...items.keys()][index] ?? null,
    removeItem: (key: string) => { items.delete(key); },
    setItem: (key: string, value: string) => { items.set(key, value); },
  };
}

describe('AgentsCard', () => {
  beforeEach(() => vi.stubGlobal('localStorage', memoryStorage()));
  afterEach(() => {
    vi.clearAllMocks();
    vi.unstubAllGlobals();
  });

  it('shows the full address before Send, and follows the protocol, tool and arguments', async () => {
    vi.mocked(api.agentStatus).mockResolvedValue({ ...status, public_url: 'https://ops.example.com' });
    const dialog = await openTry();
    const url = within(dialog).getByTestId('agent-try-url');
    expect(url.textContent).toBe('POST https://ops.example.com/mcp');
    expect(within(dialog).getByTestId('agent-try-url-note').textContent).toMatch(/one address for every tool/);
    fireEvent.click(within(dialog).getByRole('button', { name: 'REST API' }));
    expect(within(dialog).getByTestId('agent-try-url-note').textContent).toMatch(/an address for each tool\. This one is for findings/);
    fireEvent.change(within(dialog).getByLabelText('service'), { target: { value: 'checkout' } });
    expect(url.textContent).toBe('GET https://ops.example.com/api/mcp/findings?service=checkout');
  });

  it('lets the address be changed, remembers it, and goes back to the default', async () => {
    vi.mocked(api.agentStatus).mockResolvedValue(status);
    const dialog = await openTry();
    expect(within(dialog).getByTestId('agent-try-url').textContent).toBe(`POST ${window.location.origin}/mcp`);
    fireEvent.change(within(dialog).getByLabelText('Ops Signals address for agents'), { target: { value: 'http://backend.internal:8000/' } });
    expect(within(dialog).getByTestId('agent-try-url').textContent).toBe('POST http://backend.internal:8000/mcp');
    expect(window.localStorage.getItem('ops-signals:agent-base-url')).toBe('http://backend.internal:8000/');
    fireEvent.click(within(dialog).getByRole('button', { name: `Use ${window.location.origin}` }));
    expect(window.localStorage.getItem('ops-signals:agent-base-url')).toBeNull();
  });

  it('copies the curl for the request shown, before anything is sent', async () => {
    vi.mocked(api.agentStatus).mockResolvedValue({ ...status, public_url: 'https://ops.example.com' });
    const writeText = vi.fn(async (_text: string) => undefined);
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true });
    const dialog = await openTry();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Copy as curl' }));
    await waitFor(() => expect(writeText).toHaveBeenCalled());
    expect(writeText.mock.calls[0][0]).toContain('curl -s -X POST "https://ops.example.com/mcp"');
    expect(api.tryAgentCall).not.toHaveBeenCalled();
  });

  it('says which agent tokens are set, never their values', async () => {
    vi.mocked(api.agentStatus).mockResolvedValue(status);
    renderCard();
    expect(await screen.findByText(/Read-only MCP token set · write token not set\./)).toBeTruthy();
  });

  it('says when agents sign in with their own tokens', async () => {
    vi.mocked(api.agentStatus).mockResolvedValue({ ...status, agent_sign_in: true, tokens: { mcp_read: false, mcp_write: false, api: false } });
    renderCard();
    expect(await screen.findByText(/write token not set · agent sign-in on\./)).toBeTruthy();
  });

  it('warns when no token is set and /mcp is open', async () => {
    vi.mocked(api.agentStatus).mockResolvedValue({ ...status, open_without_token: true, tokens: { mcp_read: false, mcp_write: false, api: false } });
    renderCard();
    expect(await screen.findByText(/serves the read-only tools to anyone/)).toBeTruthy();
  });

  it('shows how to connect an agent next to the button', async () => {
    vi.mocked(api.agentStatus).mockResolvedValue(status);
    renderCard();
    fireEvent.click(screen.getByRole('button', { name: 'How to connect an agent' }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText(/claude mcp add --transport http/)).toBeTruthy();
  });

  it('sends the tool call over MCP and shows the answer in plain words', async () => {
    vi.mocked(api.agentStatus).mockResolvedValue(status);
    vi.mocked(api.tryAgentCall).mockResolvedValue({
      protocol: 'mcp', act_as: 'read', tool: 'findings', status: 200, duration_ms: 31,
      request: { method: 'POST', path: '/mcp', body: { jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: 'findings', arguments: { service: 'checkout' } } } },
      response: { jsonrpc: '2.0', id: 1, result: { content: [{ type: 'text', text: '[{"id":812,"service":"checkout"}]' }], isError: false } },
    });
    const dialog = await openTry();
    fireEvent.change(within(dialog).getByLabelText('service'), { target: { value: 'checkout' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Send' }));

    await waitFor(() => expect(api.tryAgentCall).toHaveBeenCalled());
    expect(vi.mocked(api.tryAgentCall).mock.calls[0][0]).toEqual({ protocol: 'mcp', act_as: 'read', tool: 'findings', arguments: { service: 'checkout' } });
    expect(await within(dialog).findByText('1 item came back.')).toBeTruthy();
    expect(within(dialog).getByTestId('agent-try-output').textContent).toContain('"id": 812');

    fireEvent.click(within(dialog).getByRole('tab', { name: 'Request sent' }));
    expect(within(dialog).getByTestId('agent-try-output').textContent).toContain(`POST ${window.location.origin}/mcp\nAuthorization: Bearer <token>`);
  });

  it('sends a REST call as a write agent and shows a refusal plainly', async () => {
    vi.mocked(api.agentStatus).mockResolvedValue(status);
    vi.mocked(api.tryAgentCall).mockResolvedValue({
      protocol: 'rest', act_as: 'read', tool: 'finding', status: 404, duration_ms: 4,
      request: { method: 'GET', path: '/api/mcp/findings/9', body: null }, response: { detail: 'finding not found' },
    });
    const dialog = await openTry();
    fireEvent.click(within(dialog).getByRole('button', { name: 'REST API' }));
    fireEvent.click(within(dialog).getByRole('button', { name: 'Write agent' }));
    expect(within(dialog).getByRole('button', { name: /A2A/ }).hasAttribute('disabled')).toBe(true);

    fireEvent.mouseDown(within(dialog).getByRole('combobox', { name: 'Tool' }));
    fireEvent.click(await screen.findByRole('option', { name: /^finding · GET/ }));
    fireEvent.change(within(dialog).getByLabelText('finding_id (needed)'), { target: { value: '9' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Send' }));

    await waitFor(() => expect(api.tryAgentCall).toHaveBeenCalledWith({ protocol: 'rest', act_as: 'write', tool: 'finding', arguments: { finding_id: 9 } }));
    expect(await within(dialog).findByText('finding not found')).toBeTruthy();
    expect(within(dialog).getByText('HTTP 404')).toBeTruthy();
  });

  it('refuses arguments that are not valid JSON before sending', async () => {
    vi.mocked(api.agentStatus).mockResolvedValue(status);
    const dialog = await openTry();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Edit as JSON' }));
    fireEvent.change(within(dialog).getByLabelText('Arguments as JSON'), { target: { value: '{broken' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Send' }));
    expect(await within(dialog).findByText("The arguments aren't valid JSON.")).toBeTruthy();
    expect(api.tryAgentCall).not.toHaveBeenCalled();
  });
});

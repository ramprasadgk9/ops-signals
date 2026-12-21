import {
  Alert,
  Box,
  Button,
  Chip,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Link,
  MenuItem,
  Stack,
  Tab,
  Tabs,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Tooltip,
  Typography,
} from '@mui/material';
import { useMutation, useQuery } from '@tanstack/react-query';
import { useMemo, useState, type ReactNode } from 'react';
import { api } from '../api/queries';
import { WorkspacePanel } from '../standalone/components';
import { ui } from '../standalone/theme';
import type { AgentAccess, AgentProtocol, AgentStatus, AgentTryRequest, AgentTryResult } from '../types';
import { answerData, argumentsFromFields, curlFor, defaultAgentBase, fullUrl, pretty, previewRequest, requestText, schemaFields, summarize } from '../utils/agentTry';

const MONO = 'ui-monospace, SFMono-Regular, Menlo, monospace';
// The chosen option filled in, so which one is on reads the same in light and dark themes.
const CHOICE_SX = {
  '& .MuiToggleButton-root': { textTransform: 'none', fontWeight: 700 },
  '& .MuiToggleButton-root.Mui-selected, & .MuiToggleButton-root.Mui-selected:hover': { bgcolor: 'primary.main', color: 'primary.contrastText' },
} as const;
// The address agents use, as last typed in Try it (this browser only).
export const AGENT_BASE_KEY = 'ops-signals:agent-base-url';

function savedBase(): string | null {
  try {
    return window.localStorage.getItem(AGENT_BASE_KEY);
  } catch {
    return null;
  }
}

function saveBase(value: string | null) {
  try {
    if (value) window.localStorage.setItem(AGENT_BASE_KEY, value);
    else window.localStorage.removeItem(AGENT_BASE_KEY);
  } catch {
    // Private mode or storage turned off: the address just isn't remembered.
  }
}

function tokenLine(status: AgentStatus): string {
  if (status.open_without_token) return 'No agent token set: /mcp serves the read-only tools to anyone who can reach the backend.';
  const read = status.tokens.mcp_read ? 'Read-only MCP token set' : 'Read-only MCP token not set';
  const write = status.tokens.mcp_write ? 'write token set' : 'write token not set';
  return `${read} · ${write}${status.agent_sign_in ? ' · agent sign-in on' : ''}.`;
}

/** Integrations-page card for AI agents and scripts: which agent tokens are set, how to connect one,
 * and Try it, which calls a tool the way an agent would (docs/mcp-server.md). */
export function AgentsCard() {
  const statusQuery = useQuery({ queryKey: ['agent-status'], queryFn: () => api.agentStatus(), retry: false });
  const [tryOpen, setTryOpen] = useState(false);
  const [helpOpen, setHelpOpen] = useState(false);
  const status = statusQuery.data;

  return (
    <WorkspacePanel sx={{ p: 2.5 }}>
      <Stack direction={{ xs: 'column', md: 'row' }} justifyContent="space-between" alignItems={{ xs: 'flex-start', md: 'center' }} spacing={2}>
        <Box>
          <Typography variant="h6" sx={{ fontSize: 18, fontWeight: 900 }}>Agents</Typography>
          <Typography sx={{ color: ui.muted, fontSize: 13 }}>
            Let AI agents and scripts read findings and cases, over MCP or the REST API.{status ? ` ${tokenLine(status)}` : ''}
          </Typography>
          {statusQuery.isError ? <Typography color="text.secondary" sx={{ fontSize: 13 }}>Agent access status could not be loaded.</Typography> : null}
        </Box>
        <Stack direction="row" spacing={1} sx={{ flexShrink: 0 }}>
          <Button variant="text" onClick={() => setHelpOpen(true)} sx={{ textTransform: 'none', fontWeight: 800 }}>How to connect an agent</Button>
          <Button variant="contained" disabled={!status} onClick={() => setTryOpen(true)} sx={{ textTransform: 'none', fontWeight: 800 }}>Try it</Button>
        </Stack>
      </Stack>
      {status ? <AgentTryDialog open={tryOpen} onClose={() => setTryOpen(false)} status={status} /> : null}
      <ConnectHelpDialog open={helpOpen} onClose={() => setHelpOpen(false)} base={savedBase() ?? defaultAgentBase(status?.public_url, window.location.origin)} />
    </WorkspacePanel>
  );
}

function ConnectHelpDialog({ open, onClose, base }: { open: boolean; onClose: () => void; base: string }) {
  return (
    <Dialog open={open} onClose={onClose} maxWidth="md" fullWidth>
      <DialogTitle sx={{ fontWeight: 900 }}>How to connect an agent</DialogTitle>
      <DialogContent>
        <Stack spacing={1.5} sx={{ fontSize: 14 }}>
          <Typography sx={{ fontSize: 14 }}>
            Point the agent at <code>{base}/mcp</code> with a bearer token. That's this web UI's address: it passes <code>/mcp</code> on to the backend, with the agent's own token. If a company sign-in page stands in front of the web UI, let <code>/mcp</code> through it, or give agents the backend's own address.
          </Typography>
          <Typography sx={{ fontSize: 14, fontWeight: 800 }}>1. Set a token on the backend and restart it</Typography>
          <Code>{'OPS_SIGNALS_MCP_TOKEN=<random>        read-only tools\nOPS_SIGNALS_MCP_WRITE_TOKEN=<random>  every tool'}</Code>
          <Typography sx={{ fontSize: 14, fontWeight: 800 }}>2. Give the agent the address and the token</Typography>
          <Typography sx={{ fontSize: 14 }}>Claude Code:</Typography>
          <Code>{`claude mcp add --transport http ops-signals ${base}/mcp --header "Authorization: Bearer <token>"`}</Code>
          <Typography sx={{ fontSize: 14 }}>Other MCP clients:</Typography>
          <Code>{`{ "mcpServers": { "ops-signals": { "type": "http", "url": "${base}/mcp",\n  "headers": { "Authorization": "Bearer <token>" } } } }`}</Code>
          <Typography sx={{ fontSize: 14 }}>
            Scripts and function-calling agents can use the REST routes under <code>{base}/api/mcp/</code> with the same token: the read-only token opens their GET routes, the write token all of them.
          </Typography>
          <Typography sx={{ fontSize: 13, color: ui.muted }}>More in docs/mcp-server.md, "Connect a remote agent over HTTP".</Typography>
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose} sx={{ textTransform: 'none', fontWeight: 800 }}>Close</Button>
      </DialogActions>
    </Dialog>
  );
}

function Code({ children }: { children: string }) {
  return (
    <Box component="pre" sx={{ m: 0, p: 1.25, borderRadius: 1, bgcolor: 'action.hover', fontFamily: MONO, fontSize: 12.5, whiteSpace: 'pre-wrap', wordBreak: 'break-word' }}>
      {children}
    </Box>
  );
}

type OutputTab = 'answer' | 'request' | 'raw';

export function AgentTryDialog({ open, onClose, status }: { open: boolean; onClose: () => void; status: AgentStatus }) {
  const [protocol, setProtocol] = useState<AgentProtocol>('mcp');
  const [access, setAccess] = useState<AgentAccess>('read');
  const [toolName, setToolName] = useState(() => status.tools.find((tool) => tool.name === 'findings')?.name ?? status.tools[0]?.name ?? '');
  const [values, setValues] = useState<Record<string, string>>({});
  const [jsonMode, setJsonMode] = useState(false);
  const [jsonText, setJsonText] = useState('{}');
  const [inputError, setInputError] = useState<string | null>(null);
  const [tab, setTab] = useState<OutputTab>('answer');
  const [copied, setCopied] = useState(false);
  const mutation = useMutation({ mutationFn: (body: AgentTryRequest) => api.tryAgentCall(body) });
  const fallbackBase = defaultAgentBase(status.public_url, window.location.origin);
  const [base, setBase] = useState(() => savedBase() ?? fallbackBase);
  const changeBase = (value: string) => {
    setBase(value);
    saveBase(value.trim() && value.trim() !== fallbackBase ? value.trim() : null);
    setCopied(false);
  };

  const tool = status.tools.find((item) => item.name === toolName);
  const fields = useMemo(() => (tool ? schemaFields(tool.input_schema) : []), [tool]);

  const pickTool = (name: string) => {
    setToolName(name);
    setValues({});
    setJsonText('{}');
    setInputError(null);
    mutation.reset();
  };

  const currentArguments = (): Record<string, unknown> => {
    if (!tool) return {};
    if (!jsonMode) return argumentsFromFields(tool.input_schema, values);
    const parsedJson = JSON.parse(jsonText || '{}');
    if (!parsedJson || typeof parsedJson !== 'object' || Array.isArray(parsedJson)) throw new Error('Arguments must be a JSON object.');
    return parsedJson as Record<string, unknown>;
  };

  const toggleJson = () => {
    try {
      if (!jsonMode) setJsonText(JSON.stringify(currentArguments(), null, 2));
      setInputError(null);
      setJsonMode(!jsonMode);
    } catch (error) {
      setInputError(error instanceof Error ? error.message : String(error));
    }
  };

  const send = () => {
    if (!tool) return;
    let args: Record<string, unknown>;
    try {
      args = currentArguments();
    } catch (error) {
      setInputError(error instanceof SyntaxError ? "The arguments aren't valid JSON." : error instanceof Error ? error.message : String(error));
      return;
    }
    setInputError(null);
    setCopied(false);
    mutation.mutate({ protocol, act_as: access, tool: tool.name, arguments: args });
  };

  const result = mutation.data;
  // What would be sent now, before Send; JSON being typed that doesn't parse yet leaves the arguments out.
  const preview = useMemo(() => {
    if (!tool) return null;
    let args: Record<string, unknown> = {};
    try {
      args = jsonMode ? (JSON.parse(jsonText || '{}') as Record<string, unknown>) : argumentsFromFields(tool.input_schema, values);
    } catch {
      args = {};
    }
    return previewRequest(protocol, tool, args && typeof args === 'object' && !Array.isArray(args) ? args : {}, status.mcp_path);
  }, [tool, jsonMode, jsonText, values, protocol, status.mcp_path]);
  const cleanBase = base.trim().replace(/\/+$/, '') || fallbackBase;
  const copyCurl = async () => {
    if (!preview) return;
    await navigator.clipboard?.writeText(curlFor(preview, cleanBase));
    setCopied(true);
  };

  return (
    <Dialog open={open} onClose={onClose} maxWidth="lg" fullWidth>
      <DialogTitle sx={{ fontWeight: 900, pb: 0.5 }}>Try agent access</DialogTitle>
      <DialogContent>
        <Typography sx={{ color: ui.muted, fontSize: 13, mb: 2 }}>
          Calls a tool on this backend the way an agent would, with the access you pick. No token is needed here, and a refusal is the one an agent with that token gets.
        </Typography>
        <Box sx={{ display: 'grid', gridTemplateColumns: { xs: '1fr', md: '360px 1fr' }, gap: 2 }}>
          <Stack spacing={2}>
            <Box>
              <TextField fullWidth size="small" label="Ops Signals address for agents" value={base} onChange={(event) => changeBase(event.target.value)}
                helperText={base.trim() && base.trim() !== fallbackBase ? <Link component="button" type="button" onClick={() => changeBase(fallbackBase)}>Use {fallbackBase}</Link> : 'What agents connect to. Change it if they reach Ops Signals at another address.'} />
            </Box>
            <Box>
              <Label>How the agent connects</Label>
              <ToggleButtonGroup exclusive size="small" color="primary" sx={CHOICE_SX} value={protocol} onChange={(_, value: AgentProtocol | null) => { if (value) { setProtocol(value); mutation.reset(); } }} aria-label="How the agent connects">
                <ToggleButton value="mcp" sx={{ textTransform: 'none' }}>MCP over HTTP</ToggleButton>
                <ToggleButton value="rest" sx={{ textTransform: 'none' }}>REST API</ToggleButton>
                <Tooltip title="Agent-to-agent (A2A) isn't built yet.">
                  <span><ToggleButton value="a2a" disabled sx={{ textTransform: 'none' }}>A2A · Coming later</ToggleButton></span>
                </Tooltip>
              </ToggleButtonGroup>
              <Hint>
                {protocol === 'mcp'
                  ? <>JSON-RPC <code>tools/call</code> to <code>POST {status.mcp_path}</code>, the way Claude, IDEs and other MCP clients call it.</>
                  : <>The tool's own route under <code>/api/mcp/</code>, the way scripts and function-calling agents call it.</>}
              </Hint>
            </Box>
            <Box>
              <Label>Act as</Label>
              <ToggleButtonGroup exclusive size="small" color="primary" sx={CHOICE_SX} value={access} onChange={(_, value: AgentAccess | null) => { if (value) setAccess(value); }} aria-label="Act as">
                <ToggleButton value="read" sx={{ textTransform: 'none' }}>Read-only agent</ToggleButton>
                <ToggleButton value="write" sx={{ textTransform: 'none' }}>Write agent</ToggleButton>
              </ToggleButtonGroup>
              <Hint>
                What an agent with <code>{access === 'read' ? 'OPS_SIGNALS_MCP_TOKEN' : 'OPS_SIGNALS_MCP_WRITE_TOKEN'}</code> can do.
              </Hint>
            </Box>
            <Box>
              <TextField select fullWidth size="small" label="Tool" value={toolName} onChange={(event) => pickTool(event.target.value)}>
                {status.tools.map((item) => (
                  <MenuItem key={item.name} value={item.name}>
                    {item.name}{protocol === 'rest' ? ` · ${item.method} ${item.path}` : ''}{item.read_only ? '' : ' (changes data)'}
                  </MenuItem>
                ))}
              </TextField>
              {tool ? (
                <Hint>
                  {tool.description}{' '}
                  <Chip size="small" label={tool.read_only ? 'Reads' : 'Changes data'} color={tool.read_only ? 'info' : 'warning'} sx={{ height: 18, fontSize: 11, fontWeight: 800 }} />
                </Hint>
              ) : null}
              {preview ? (
                <Box sx={{ mt: 1.5 }}>
                <Label>Address the agent calls</Label>
                <Typography data-testid="agent-try-url-note" sx={{ fontSize: 12.5, color: ui.muted, mb: 0.5 }}>
                  {protocol === 'mcp'
                    ? 'MCP has one address for every tool. The tool and its arguments go in the request body.'
                    : `REST has an address for each tool. This one is for ${tool?.name}; its arguments go in the address${preview.method === 'GET' ? '' : ' and the body'}.`}
                </Typography>
                <Box data-testid="agent-try-url" sx={{ p: 1, borderRadius: 1, bgcolor: 'action.hover', fontFamily: MONO, fontSize: 12.5, wordBreak: 'break-all' }}>
                  <Box component="span" sx={{ fontWeight: 800 }}>{preview.method}</Box> {fullUrl(cleanBase, preview.path)}
                </Box>
                </Box>
              ) : null}
            </Box>
            <Box>
              <Label>Arguments</Label>
              {jsonMode ? (
                <TextField multiline minRows={5} fullWidth size="small" value={jsonText} onChange={(event) => setJsonText(event.target.value)} inputProps={{ 'aria-label': 'Arguments as JSON', style: { fontFamily: MONO, fontSize: 12.5 } }} />
              ) : fields.length ? (
                <Stack spacing={1.25}>
                  {fields.map((field) => (
                    <ArgumentField key={field.name} name={field.name} kind={field.kind} required={field.required} options={field.property.enum} description={field.property.description}
                      value={values[field.name] ?? ''} onChange={(value) => setValues((current) => ({ ...current, [field.name]: value }))} />
                  ))}
                </Stack>
              ) : (
                <Hint>This tool takes no arguments.</Hint>
              )}
              <Link component="button" type="button" onClick={toggleJson} sx={{ mt: 0.75, fontSize: 13 }}>{jsonMode ? 'Edit as fields' : 'Edit as JSON'}</Link>
              {inputError ? <Alert severity="error" sx={{ mt: 1 }}>{inputError}</Alert> : null}
            </Box>
            <Stack direction="row" spacing={1}>
              <Button variant="contained" onClick={send} disabled={!tool || mutation.isPending} sx={{ textTransform: 'none', fontWeight: 800 }}>
                {mutation.isPending ? 'Sending...' : 'Send'}
              </Button>
              <Button variant="outlined" onClick={copyCurl} disabled={!preview} sx={{ textTransform: 'none', fontWeight: 800 }}>
                {copied ? 'Copied' : 'Copy as curl'}
              </Button>
            </Stack>
          </Stack>
          <Box sx={{ minWidth: 0 }}>
            <Tabs value={tab} onChange={(_, value: OutputTab) => setTab(value)} sx={{ minHeight: 36, mb: 1 }}>
              <Tab value="answer" label="Answer" sx={{ textTransform: 'none', minHeight: 36 }} />
              <Tab value="request" label="Request sent" sx={{ textTransform: 'none', minHeight: 36 }} />
              <Tab value="raw" label="Raw response" sx={{ textTransform: 'none', minHeight: 36 }} />
            </Tabs>
            {mutation.isError ? <Alert severity="error">{mutation.error.message}</Alert> : null}
            {!result && !mutation.isError ? (
              <Typography sx={{ color: ui.muted, fontSize: 14, py: 6, textAlign: 'center' }}>Pick a tool and press Send. The answer shows here.</Typography>
            ) : null}
            {result ? <TryOutput result={result} tab={tab} base={cleanBase} /> : null}
          </Box>
        </Box>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose} sx={{ textTransform: 'none', fontWeight: 800 }}>Close</Button>
      </DialogActions>
    </Dialog>
  );
}

function TryOutput({ result, tab, base }: { result: AgentTryResult; tab: OutputTab; base: string }) {
  const summary = summarize(result);
  const body = tab === 'answer' ? pretty(answerData(result)) : tab === 'request' ? requestText(result, base) : pretty(result.response);
  return (
    <Stack spacing={1}>
      <Stack direction="row" spacing={1} alignItems="center">
        <Chip size="small" label={summary.label} color={summary.ok ? 'success' : 'error'} sx={{ fontWeight: 800 }} />
        <Typography sx={{ color: ui.muted, fontSize: 13 }}>
          {result.duration_ms} ms · {result.protocol === 'mcp' ? 'MCP over HTTP' : 'REST API'} · as a {result.act_as === 'read' ? 'read-only' : 'write'} agent
        </Typography>
      </Stack>
      {tab === 'answer' ? (
        <Alert severity={summary.ok ? 'info' : 'error'} icon={false} sx={{ fontSize: 14 }}>{summary.line}</Alert>
      ) : null}
      <Box component="pre" data-testid="agent-try-output" sx={{ m: 0, p: 1.5, borderRadius: 1, border: `1px solid ${ui.border}`, bgcolor: 'action.hover', fontFamily: MONO, fontSize: 12.5, maxHeight: 420, overflow: 'auto', whiteSpace: 'pre-wrap', wordBreak: 'break-word' }}>
        {body}
      </Box>
    </Stack>
  );
}

function ArgumentField({ name, kind, required, options, description, value, onChange }: {
  name: string; kind: string; required: boolean; options?: (string | number)[]; description?: string; value: string; onChange: (value: string) => void;
}) {
  const label = required ? `${name} (needed)` : name;
  if (kind === 'select' || kind === 'boolean') {
    const choices = kind === 'boolean' ? ['true', 'false'] : (options ?? []).map(String);
    return (
      <TextField select fullWidth size="small" label={label} value={value} helperText={description} onChange={(event) => onChange(event.target.value)}>
        <MenuItem value=""><em>Not set</em></MenuItem>
        {choices.map((choice) => <MenuItem key={choice} value={choice}>{choice}</MenuItem>)}
      </TextField>
    );
  }
  return (
    <TextField fullWidth size="small" label={label} value={value} helperText={description} type={kind === 'number' ? 'number' : 'text'}
      multiline={kind === 'json'} minRows={kind === 'json' ? 3 : undefined} placeholder={kind === 'json' ? '{ }' : undefined}
      inputProps={kind === 'json' ? { style: { fontFamily: MONO, fontSize: 12.5 } } : undefined}
      onChange={(event) => onChange(event.target.value)} />
  );
}

function Label({ children }: { children: string }) {
  return <Typography sx={{ fontSize: 12, fontWeight: 800, color: ui.muted, textTransform: 'uppercase', letterSpacing: '0.04em', mb: 0.75 }}>{children}</Typography>;
}

function Hint({ children }: { children: ReactNode }) {
  return <Typography component="div" sx={{ fontSize: 12.5, color: ui.muted, mt: 0.75 }}>{children}</Typography>;
}


import { test, expect } from '@playwright/test';
import { expectWebUiPageLoadsCleanly } from '../../shared/smoke';

// Read-only on purpose: only read tools are sent, and the one write tool is tried as a read-only
// agent, which is refused before anything changes.
test('Integrations: Try agent access calls a tool over MCP and REST and shows the answer', async ({ page }) => {
  await expectWebUiPageLoadsCleanly(page, '/integrations');
  await expect(page.getByText('Agents', { exact: true })).toBeVisible();

  await page.getByRole('button', { name: 'How to connect an agent' }).click();
  const help = page.getByRole('dialog');
  await expect(help.getByText(/claude mcp add --transport http/)).toBeVisible();
  await help.getByRole('button', { name: 'Close' }).click();

  await page.getByRole('button', { name: 'Try it' }).click();
  const dialog = page.getByRole('dialog');
  await expect(dialog.getByRole('button', { name: /A2A/ })).toBeDisabled();
  // The full address shows before anything is sent: the web UI's own address passes /mcp on.
  const origin = new URL(page.url()).origin;
  await expect(dialog.getByTestId('agent-try-url')).toHaveText(`POST ${origin}/mcp`);

  // MCP, read-only agent: the health tool answers.
  await dialog.getByRole('combobox', { name: 'Tool' }).click();
  await page.getByRole('option', { name: /^health/ }).click();
  await dialog.getByRole('button', { name: 'Send' }).click();
  await expect(dialog.getByText('The health tool answered.')).toBeVisible();
  await expect(dialog.getByTestId('agent-try-output')).toContainText('"database": "ok"');
  await dialog.getByRole('tab', { name: 'Request sent' }).click();
  await expect(dialog.getByTestId('agent-try-output')).toContainText(`POST ${origin}/mcp`);

  // MCP, read-only agent: a tool that changes data is refused, as it is for an agent's read token.
  await dialog.getByRole('combobox', { name: 'Tool' }).click();
  await page.getByRole('option', { name: /^update_rca/ }).click();
  await dialog.getByLabel('case_id (needed)').fill('1');
  await dialog.getByRole('button', { name: 'Send' }).click();
  await dialog.getByRole('tab', { name: 'Answer' }).click();
  await expect(dialog.getByText('Refused')).toBeVisible();
  await expect(dialog.getByRole('alert')).toContainText('only allows the read-only tools');

  // REST, read-only agent: the findings route under /api/mcp/ answers.
  await dialog.getByRole('button', { name: 'REST API' }).click();
  await dialog.getByRole('combobox', { name: 'Tool' }).click();
  await page.getByRole('option', { name: /^findings · GET \/api\/mcp\/findings/ }).click();
  await expect(dialog.getByTestId('agent-try-url')).toHaveText(`GET ${origin}/api/mcp/findings`);
  await dialog.getByRole('button', { name: 'Send' }).click();
  await expect(dialog.getByText('HTTP 200')).toBeVisible();
  await expect(dialog.getByText(/came back\./)).toBeVisible();
  await dialog.getByRole('tab', { name: 'Request sent' }).click();
  await expect(dialog.getByTestId('agent-try-output')).toContainText(`GET ${origin}/api/mcp/findings`);

  // The address shown is one an agent can really use: /mcp answers at the web UI's address.
  const answer = await page.request.post(`${origin}/mcp`, { data: { jsonrpc: '2.0', id: 1, method: 'ping' } });
  expect(answer.status()).toBe(200);
});

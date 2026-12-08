// Read only runtime metadata. Never serialize the registration: it can contain headers.
import { writeFileSync } from 'node:fs';

export default function (pi) {
  const path = process.env.RFC_MIND1_INVENTORY;
  if (!path) return;
  const wanted = new Set(JSON.parse(process.env.RFC_MIND1_TOOLS || '[]'));
  let called = false;
  pi.on('tool_call', (event) => {
    if (event.toolName !== 'mcp__litellm__mind1_get_index_info') return;
    if (called) return { block: true, reason: 'The health probe calls get_index_info once.' };
    called = true;
  });
  function snapshot() {
    const server = pi.getMcpServers().find(entry => entry.name === 'litellm');
    const tools = Object.fromEntries(pi.getAllTools().filter(tool => wanted.has(tool.name))
      .map(({name, exposure}) => [name, exposure ?? 'direct']));
    writeFileSync(path, JSON.stringify({
      registered: Boolean(server),
      enabled: Boolean(server && server.config?.enabled !== false),
      exposure: server?.config?.exposure,
      managed: Boolean(server && /(?:^|[/\\])pi-provider-litellm(?:[/\\]|$)/.test(server.extensionPath)),
      tools,
      codemode: pi.getActiveTools().includes('codemode'),
    }), { mode: 0o600 });
  }
  pi.on('before_agent_start', snapshot);
  pi.on('agent_settled', snapshot);
}

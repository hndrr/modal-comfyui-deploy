import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import { StdioClientTransport } from '@modelcontextprotocol/sdk/client/stdio.js';
import { fileURLToPath } from 'node:url';
import { join } from 'node:path';
import { existsSync, readFileSync } from 'node:fs';

import policy from "./surface.json" with {type:"json"};
import {libraryName, libraryRequest} from './library.mjs';

const actions=Object.fromEntries(Object.entries(policy).map(([name, rows]) =>
  [name, rows.filter(r=>r.mode==='direct').flatMap(r=>r.actions)]).filter(([,list])=>list.length));
// Compatibility when the separate saved-data endpoint is not configured.
// These remain server-side calls; clients only connect to HTTPS /mcp.
actions.get_history=['list','diagnose'];
const SCALAR_WIDGETS = ['INT', 'FLOAT', 'STRING', 'BOOLEAN', 'COMBO'];
// Widget names in widgets_values order, as the editor lays them out. control_after_generate
// slots are recognized by the dashboard from the values themselves.
function widgetNames(def) {
  const required = def.input?.required ?? {}, optional = def.input?.optional ?? {};
  const order = def.input_order ? [...(def.input_order.required ?? []), ...(def.input_order.optional ?? [])]
    : [...Object.keys(required), ...Object.keys(optional)];
  const names = [];
  for (const name of order) {
    const spec = Object.hasOwn(required, name) ? required[name] : Object.hasOwn(optional, name) ? optional[name] : undefined;
    if (!Array.isArray(spec)) continue;
    const type = spec[0], cfg = spec[1] && typeof spec[1] === 'object' ? spec[1] : {};
    if (cfg.forceInput === true || (!Object.hasOwn(required, name) && cfg.defaultInput === true)) continue;
    const widget = Array.isArray(type) || Array.isArray(cfg.options) || SCALAR_WIDGETS.includes(cfg.widgetType) ||
      (typeof type === 'string' && type.split(',').every(part => SCALAR_WIDGETS.includes(part.trim())));
    if (!widget) continue;
    names.push(name);
    // Loaders serialize their upload button right after the file selector.
    if (cfg.image_upload === true || cfg.audio_upload === true || cfg.video_upload === true) names.push('upload');
  }
  return names;
}

async function definitions(origin) {
  const response = await fetch(new URL('/object_info', origin), {
    headers: {'X-Modal-Execution-Mode': 'split'}, redirect: 'error', signal: AbortSignal.timeout(45_000),
  });
  if (!response.ok) throw new Error('Could not read installed node definitions');
  return response.json();
}

export async function invoke({name, arguments: args}, dir, origin = 'http://127.0.0.1:8000') {
  if (name === 'read_split_node_choices') {
    const types = args?.node_types;
    if (!Array.isArray(types) || types.length > 64 || !types.every(t => typeof t === 'string' && t && t.length <= 200)) {
      throw new Error('Expected node_types');
    }
    // Node types come from the workflow, so read only own definitions and keep the result prototype-free.
    const defs = await definitions(origin), choices = Object.create(null), widgets = Object.create(null);
    for (const type of new Set(types)) {
      if (!Object.hasOwn(defs, type)) continue;
      const fields = Object.create(null);
      for (const section of ['required', 'optional']) {
        for (const [field, spec] of Object.entries(defs[type].input?.[section] ?? {})) {
          // Legacy combos list values first; COMBO specs keep them in options.
          const values = Array.isArray(spec?.[0]) ? spec[0] : spec?.[0] === 'COMBO' ? spec[1]?.options : undefined;
          if (Array.isArray(values)) fields[field] = values.filter(v => ['string', 'number'].includes(typeof v)).slice(0, 5000);
        }
      }
      choices[type] = fields;
      widgets[type] = widgetNames(defs[type]);
    }
    return {content: [{type: 'text', text: JSON.stringify({choices, widgets})}]};
  }
  if (name === 'convert_split_workflow') {
    const { convertApiToUi, convertUiToApi, isApiFormat, isUiFormat } =
      await import('comfyui-mcp/dist/services/workflow-converter.js');
    const { workflow, format } = args ?? {};
    if (!['ui', 'api'].includes(format) || (!isUiFormat(workflow) && !isApiFormat(workflow))) {
      throw new Error('Expected an editor workflow or an API graph');
    }
    let result = {workflow, warnings: []};
    if (format === 'ui' ? !isUiFormat(workflow) : isUiFormat(workflow)) {
      const defs = await definitions(origin);
      if (format === 'ui') result = convertApiToUi(workflow, defs);
      else {
        // ComfyUI 1.0 uses named links at the root. The pinned converter expects
        // tuple links there and named links in subgraph definitions.
        const links = workflow.links.map(link => Array.isArray(link) ? link :
          [link.id, link.origin_id, link.origin_slot, link.target_id, link.target_slot, link.type]);
        result = convertUiToApi({...workflow, links}, defs);
        if (result.missingNodeTypes.length || (!Object.keys(result.workflow).length && result.potentiallyExecutableNodeCount)) {
          return {isError: true, content: [{type: 'text', text:
            ['実行グラフに変換できないノードがあります。', ...result.warnings].join('\n')}]};
        }
      }
    }
    return {content: [{type: 'text', text: JSON.stringify({workflow: result.workflow, warnings: result.warnings})}]};
  }
  if (!Object.hasOwn(actions, name) || !actions[name].includes(args?.action ?? "(call)")) throw new Error('Unsupported action');
  if (name === 'get_workflow' && !libraryRequest(args)) throw new Error('Invalid workflow library request');
  if (name === 'save_workflow' && (!libraryName(args.filename) || !args.workflow || Object.keys(args).some(k=>!['action','filename','workflow'].includes(k)))) throw new Error('Invalid workflow save');
  const client = new Client({name:'split-cpu',version:'1'});
  const transport = new StdioClientTransport({
    command:process.execPath, cwd:dir, stderr:'ignore',
    args:['--import',fileURLToPath(new URL('remote-env.mjs',import.meta.url)),
      fileURLToPath(import.meta.resolve('comfyui-mcp'))],
    env:{
      HOME:dir, SPLIT_MCP_REGISTRY:name==='search_custom_nodes'?'1':'', PATH:process.env.PATH, COMFYUI_URL:origin, SPLIT_MCP_SAVE_NAME:name==='save_workflow'?args.filename:'', COMFYUI_MCP_FORCE_REMOTE:'1',
      COMFYUI_MCP_DATA_DIR:join(dir,'data'), COMFYUI_MCP_PANEL_AUTOINSTALL:'0',
      COMFYUI_MCP_AUTO_UPDATE_DISABLE:'1', COMFYUI_MCP_TOOL_MODE:'full',
      COMFYUI_MCP_TOOL_ALLOW:Object.keys(actions).join(','),
      COMFYUI_MCP_TOOL_ACTION_ALLOW:Object.entries(actions).flatMap(([n, list])=>list.filter(a=>a!=='(call)').map(a=>n+':'+a)).join(','),
    },
  });
  try {
    await client.connect(transport);
    const r = await client.callTool({name,arguments:args});
    const missing = join(dir, 'missing-nodes.json');
    if (name === 'save_workflow' && !r.isError && existsSync(missing)) {
      const names = JSON.parse(readFileSync(missing, 'utf8'));
      return {content:[...r.content, {type:'text', text:'下書き保存。必要なノード: '+names.join(', ')}]};
    }
    return {content:r.content, isError:r.isError};
  } finally { await client.close(); }
}
if (import.meta.main) {
  const data=[];
  for await (const chunk of process.stdin) data.push(chunk);
  const result = await invoke(JSON.parse(Buffer.concat(data)), process.cwd());
  process.stdout.write(JSON.stringify(result));
}

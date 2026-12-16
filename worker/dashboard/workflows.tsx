import { useEffect, useMemo, useRef, useState } from 'react'
import {
  ReactFlow, Background, Controls, MiniMap, Handle, Position, useNodesState, useEdgesState,
  type Node, type Edge, type Connection, type NodeProps, type ReactFlowInstance,
} from '@xyflow/react'
import '@xyflow/react/dist/style.css'
import './workflows.css'
import { UPSCALE_MODELS } from '../src/h3-options.ts'
import { call, openLink, expand, getLaunch } from './host'

type Id = number | string
type Slot = { name: string; label?: string; type?: unknown; link?: number | null; links?: number[] | null; widget?: { name: string } }
type UNode = {
  id: Id; type: string; title?: string; pos?: Record<number, number>; mode?: number
  inputs?: Slot[]; outputs?: Slot[]; widgets_values?: unknown[] | Record<string, unknown>
}
type LinkArr = [number, Id, number, Id, number, unknown]
type LinkObj = { id: number; origin_id: Id; origin_slot: number; target_id: Id; target_slot: number; type?: unknown }
type Group = { id?: number; title?: string; color?: string; bounding: number[] }
type IO = { name: string; label?: string; type?: unknown; linkIds?: number[] }
type Graph = {
  id?: string; name?: string; nodes: UNode[]; links: (LinkArr | LinkObj)[]; groups?: Group[]
  inputs?: IO[]; outputs?: IO[]; inputNode?: { bounding: number[] }; outputNode?: { bounding: number[] }
}
type Workflow = Graph & {
  version?: number; last_node_id?: number; last_link_id?: number
  state?: { lastNodeId?: number; lastLinkId?: number; lastGroupId?: number }
  definitions?: { subgraphs?: Graph[] }
}
type Link = { id: number; o: Id; os: number; t: Id; ts: number }
type Gpu = (typeof GPUS)[number]
type Frozen = { request_id: string; workflow: unknown; gpu: Gpu }
// Saved filenames and job IDs can be reopened; each unnamed draft has its own identity.
type WorkflowSource = string | symbol
type PendingRun = Frozen & { doc: WorkflowSource }
type NodeData = { n: UNode; sub: boolean }
type IoData = { label: string; slots: IO[]; kind: 'in' | 'out' }
type GroupData = { title: string; color: string }

const GPUS = ['auto', 'auto-speed', 'CPU', 'L4', 'L40S', 'RTX-PRO-6000'] as const
const MODES: [number, string][] = [[0, '通常'], [2, 'ミュート'], [4, 'バイパス']]
const SUB_IN = -10
const SUB_OUT = -20
const CONTROL = ['fixed', 'increment', 'decrement', 'randomize']
const EMPTY: Workflow = { version: 0.4, last_node_id: 0, last_link_id: 0, nodes: [], links: [], groups: [] }

const obj = (x: unknown): Record<string, unknown> => (x && typeof x === 'object' ? (x as Record<string, unknown>) : {})
const strs = (x: unknown): string[] => (Array.isArray(x) ? x.map(String) : [])
const errText = (e: unknown) => (e instanceof Error ? e.message : String(e))
const same = (a: Id, b: Id) => String(a) === String(b)
const readLink = (l: LinkArr | LinkObj): Link => Array.isArray(l)
  ? { id: l[0], o: l[1], os: l[2], t: l[3], ts: l[4] }
  : { id: l.id, o: l.origin_id, os: l.origin_slot, t: l.target_id, ts: l.target_slot }
const subgraphs = (w: Workflow) => w.definitions?.subgraphs ?? []
const graphAt = (w: Workflow, path: string[]): Graph => (path.length && subgraphs(w).find(s => s.id === path[path.length - 1])) || w
const findN = (g: Graph, id: Id) => g.nodes.find(n => same(n.id, id))
const xy = (n: UNode) => [n.pos?.[0] ?? 0, n.pos?.[1] ?? 0]
const inside = (b: number[], x: number, y: number) => x >= b[0] && y >= b[1] && x <= b[0] + b[2] && y <= b[1] + b[3]
const short = (v: unknown) => { const s = typeof v === 'string' ? v : String(JSON.stringify(v)); return s.length > 40 ? `${s.slice(0, 40)}…` : s }

function setXY(n: UNode, x: number, y: number) {
  if (n.pos) { n.pos[0] = x; n.pos[1] = y } else n.pos = [x, y]
}

/** 外部から受け取ったワークフローの検証はここだけで行う。UI 形式でなければ null を返す。 */
function asUi(w: unknown): Workflow | null {
  const o = obj(w)
  if (!Array.isArray(o.nodes) || !o.nodes.every(n => n && typeof n.type === 'string' && (typeof n.id === 'number' || typeof n.id === 'string'))) return null
  const d = structuredClone(o) as unknown as Workflow
  d.links ??= []
  return d
}

function describe(e: unknown): string {
  if (typeof e === 'string') return e
  const o = obj(e)
  return o.message ? [o.message, o.details].filter(Boolean).map(String).join(': ') : JSON.stringify(e)
}

/** 構造化されたツール応答からエラーを取り出す。 */
function problems(r: unknown): string[] {
  const o = obj(r)
  const out = [o.error, ...(Array.isArray(o.errors) ? o.errors : [o.errors])].filter(Boolean).map(describe)
  for (const [id, e] of Object.entries(obj(o.node_errors))) {
    const ne = obj(e)
    const list = Array.isArray(ne.errors) ? ne.errors : [e]
    out.push(`ノード ${id}${ne.class_type ? ` (${String(ne.class_type)})` : ''}: ${list.map(describe).join(' / ')}`)
  }
  if (o.valid === false && !out.length) out.push('検証に失敗しました')
  return out
}

/** 承認 URL は、絶対 URL の http(s) で browserOrigin と同一オリジンの場合だけ受け付ける。 */
function approvalUrl(raw: string): string | null {
  const base = (window as unknown as { splitDashboardConfig?: { browserOrigin?: string } }).splitDashboardConfig?.browserOrigin
  if (!base || !URL.canParse(raw) || !URL.canParse(base)) return null
  const u = new URL(raw)
  const ok = (u.protocol === 'https:' || u.protocol === 'http:') && !u.username && !u.password && u.origin === new URL(base).origin && u.pathname.startsWith('/mcp-approvals/')
  return ok ? u.href : null
}

function nextId(d: Workflow, kind: 'node' | 'link'): number {
  const node = kind === 'node'
  let max = (node ? d.last_node_id ?? d.state?.lastNodeId : d.last_link_id ?? d.state?.lastLinkId) ?? 0
  for (const g of [d, ...subgraphs(d)]) {
    for (const v of node ? g.nodes.map(n => Number(n.id)) : g.links.map(l => readLink(l).id)) if (v > max) max = v
  }
  const id = max + 1
  if (node) { if (d.last_node_id !== undefined) d.last_node_id = id; if (d.state) d.state.lastNodeId = id }
  else { if (d.last_link_id !== undefined) d.last_link_id = id; if (d.state) d.state.lastLinkId = id }
  return id
}

function removeLink(g: Graph, id: number) {
  const i = g.links.findIndex(l => readLink(l).id === id)
  if (i < 0) return
  const l = readLink(g.links[i])
  g.links.splice(i, 1)
  const dst = findN(g, l.t)?.inputs?.[l.ts]
  if (dst && dst.link === id) dst.link = null
  const src = findN(g, l.o)?.outputs?.[l.os]
  if (src?.links) src.links = src.links.filter(x => x !== id)
  for (const io of [...(g.inputs ?? []), ...(g.outputs ?? [])]) if (io.linkIds) io.linkIds = io.linkIds.filter(x => x !== id)
}

function addLink(d: Workflow, g: Graph, root: boolean, o: Id, os: number, t: Id, ts: number) {
  const arrays = g.links.length ? Array.isArray(g.links[0]) : root && Number(d.version ?? 0) < 1
  for (const l of g.links.map(readLink)) if (same(l.t, t) && l.ts === ts) removeLink(g, l.id)
  const src = findN(g, o)?.outputs?.[os]
  const dst = findN(g, t)?.inputs?.[ts]
  const type = src?.type ?? (same(o, SUB_IN) ? g.inputs?.[os]?.type : undefined) ?? dst?.type ?? '*'
  const id = nextId(d, 'link')
  g.links.push(arrays ? [id, o, os, t, ts, type] : { id, origin_id: o, origin_slot: os, target_id: t, target_slot: ts, type })
  if (dst) dst.link = id
  if (src) src.links = [...(src.links ?? []), id]
  const io = same(o, SUB_IN) ? g.inputs?.[os] : same(t, SUB_OUT) ? g.outputs?.[ts] : undefined
  if (io) io.linkIds = [...(io.linkIds ?? []), id]
}

function toFlow(w: Workflow, g: Graph): { nodes: Node[]; edges: Edge[] } {
  const subIds = new Set(subgraphs(w).map(s => s.id))
  const nodes: Node[] = (g.groups ?? []).map((gr, i) => ({
    id: `grp:${i}`, type: 'wfGroup', position: { x: gr.bounding[0], y: gr.bounding[1] },
    width: gr.bounding[2], height: gr.bounding[3], zIndex: -1,
    data: { title: gr.title ?? '', color: gr.color ?? '#3f789e' },
  }))
  const io = (id: number, at: { bounding: number[] } | undefined, label: string, slots: IO[], kind: 'in' | 'out'): Node => ({
    id: String(id), type: 'wfIo', deletable: false, position: { x: at?.bounding[0] ?? 0, y: at?.bounding[1] ?? 0 }, data: { label, slots, kind },
  })
  if (g.inputs) nodes.push(io(SUB_IN, g.inputNode, 'サブグラフ入力', g.inputs, 'in'))
  if (g.outputs) nodes.push(io(SUB_OUT, g.outputNode, 'サブグラフ出力', g.outputs, 'out'))
  for (const n of g.nodes) {
    const [x, y] = xy(n)
    nodes.push({ id: String(n.id), type: 'wfNode', position: { x, y }, data: { n, sub: subIds.has(n.type) } })
  }
  const ids = new Set(nodes.map(n => n.id))
  const edges: Edge[] = g.links.map(readLink).filter(l => ids.has(String(l.o)) && ids.has(String(l.t))).map(l => ({
    id: `lnk:${l.id}`, source: String(l.o), sourceHandle: `o${l.os}`, target: String(l.t), targetHandle: `i${l.ts}`,
  }))
  return { nodes, edges }
}

/** widgets_values の各値にラベルを付ける。seed の直後にある control_after_generate はウィジェット名の順番から外す。 */
function widgetEntries(n: UNode, order?: unknown): [string | number, string, unknown][] {
  const w = n.widgets_values
  if (!w) return []
  if (!Array.isArray(w)) return Object.entries(w).map(([k, v]) => [k, k, v])
  const control = (i: number) => i > 0 && typeof w[i - 1] === 'number' && CONTROL.includes(w[i] as string)
  // The document's own widget entries win when they cover every slot. Graphs converted from API JSON
  // or saved by older editors list only linked inputs, so the current node definition names the rest.
  const own = (n.inputs ?? []).flatMap(s => (s.widget ? [s.widget.name] : []))
  const slots = w.filter((_, i) => !control(i)).length
  // Graphs converted from API JSON carry no upload-button slot, so drop it when the values are short of the definition.
  const defined = !Array.isArray(order) ? undefined : slots < order.length ? (order as string[]).filter(x => x !== 'upload') : order as string[]
  const names = own.length >= slots || !defined ? own : defined
  let k = 0
  return w.map((v, i) => [i, control(i) ? 'control_after_generate' : names[k++] ?? `#${i}`, v])
}

function NodeView({ data, selected }: NodeProps<Node<NodeData>>) {
  const { n, sub } = data
  const vals = Array.isArray(n.widgets_values) ? n.widgets_values : Object.values(n.widgets_values ?? {})
  return (
    <div className={`wf-node${selected ? ' sel' : ''}${n.mode === 4 ? ' bypass' : n.mode === 2 ? ' muted' : ''}`}>
      <div className="wf-title">{n.title || n.type}{sub && ' ⧉'}</div>
      <div className="wf-io">
        <div>{n.inputs?.map((s, i) => (
          <div key={i} className="wf-slot"><Handle type="target" position={Position.Left} id={`i${i}`} />{s.label || s.name}</div>
        ))}</div>
        <div className="right">{n.outputs?.map((s, i) => (
          <div key={i} className="wf-slot"><Handle type="source" position={Position.Right} id={`o${i}`} />{s.label || s.name}</div>
        ))}</div>
      </div>
      {vals.length > 0 && <div className="wf-vals">{vals.map((v, i) => <div key={i}>{short(v)}</div>)}</div>}
    </div>
  )
}

function IoView({ data }: NodeProps<Node<IoData>>) {
  return (
    <div className="wf-node io">
      <div className="wf-title">{data.label}</div>
      {data.slots.map((s, i) => (
        <div key={i} className={`wf-slot${data.kind === 'in' ? ' right' : ''}`}>
          {data.kind === 'in'
            ? <Handle type="source" position={Position.Right} id={`o${i}`} />
            : <Handle type="target" position={Position.Left} id={`i${i}`} />}
          {s.label || s.name}
        </div>
      ))}
    </div>
  )
}

function GroupView({ data, selected }: NodeProps<Node<GroupData>>) {
  return (
    <div className={`wf-group${selected ? ' sel' : ''}`} style={{ borderColor: data.color, background: `color-mix(in srgb, ${data.color} 15%, transparent)` }}>
      <div className="wf-gtitle" style={{ background: data.color }}>{data.title}</div>
    </div>
  )
}

const nodeTypes = { wfNode: NodeView, wfIo: IoView, wfGroup: GroupView }

type Choice = string | number
type Choices = Record<string, Record<string, Choice[]>>
type Order = Record<string, string[]>
const GPU_LABEL: Record<Gpu, string> = { auto: '自動', 'auto-speed': '自動（速度優先）', CPU: 'CPU', L4: 'L4', L40S: 'L40S', 'RTX-PRO-6000': 'RTX PRO 6000' }
const CONTROL_LABEL: Record<string, string> = { fixed: '固定', increment: '1ずつ増やす', decrement: '1ずつ減らす', randomize: 'ランダム' }
const MEDIA_FIELDS = new Set(['image', 'audio', 'video'])
const NEW = '\u0000new'
const JOB = '\u0000job:'
const randomSeed = () => Math.floor(Math.random() * 2 ** 32)

/** ComfyUI changes seeds after each queued run according to control_after_generate. */
/** Number widgets followed by control_after_generate, as [widgets_values, seed index]. */
function seedSlots(d: Workflow): [unknown[], number][] {
  return [d, ...subgraphs(d)].flatMap(g => g.nodes.flatMap(n => {
    const w = n.widgets_values
    return Array.isArray(w) ? w.flatMap((v, i): [unknown[], number][] => typeof v === 'number' && CONTROL.includes(w[i + 1] as string) ? [[w, i]] : []) : []
  }))
}
const nextSeed = (v: number, c: unknown) => c === 'randomize' ? randomSeed() : c === 'increment' ? v + 1 : c === 'decrement' ? Math.max(0, v - 1) : v

function Field({ label, value, choices, onCommit }: { label: string; value: unknown; choices?: Choice[]; onCommit: (v: unknown) => void }) {
  const [bad, setBad] = useState(false)
  // Choices can arrive while someone is typing; keep the text box until it is left and committed.
  const [focused, setFocused] = useState(false)
  if (typeof value === 'boolean') {
    return <label className="field check"><input type="checkbox" checked={value} onChange={e => onCommit(e.target.checked)} />{label}</label>
  }
  if (Array.isArray(choices) && choices.length && !focused && (typeof value === 'string' || typeof value === 'number')) {
    return (
      <label className="field">
        <span>{label}</span>
        <select value={String(choices.findIndex(c => c === value))} onChange={e => { const i = Number(e.target.value); if (i >= 0) onCommit(choices[i]) }}>
          {!choices.includes(value) && <option value="-1">{String(value)}（一覧にありません）</option>}
          {choices.map((c, i) => <option key={i} value={i}>{String(c)}</option>)}
        </select>
      </label>
    )
  }
  const text = typeof value === 'string' ? value : JSON.stringify(value) ?? 'null'
  const parse = (s: string): unknown => {
    if (typeof value === 'string') return s
    if (typeof value !== 'number') return JSON.parse(s)
    const v = Number(s)
    if (s.trim() === '' || !Number.isFinite(v)) throw new Error('数値ではありません')
    return v
  }
  const commit = (s: string) => {
    try {
      const v = parse(s)
      setBad(false)
      if (JSON.stringify(v) !== JSON.stringify(value)) onCommit(v)
    } catch {
      setBad(true)
    }
  }
  // Prompts and other prose get a textarea; short names stay on one line.
  const multi = typeof value === 'string' ? /\s/.test(value) || value.length > 60 : typeof value !== 'number' && (text.length > 40 || text.includes('\n'))
  const rows = Math.min(10, Math.max(2, text.split('\n').length + Math.floor(text.length / 90)))
  return (
    <label className="field">
      <span>{label}</span>
      {multi
        ? <textarea key={text} rows={rows} defaultValue={text} className={bad ? 'bad' : ''} onFocus={() => setFocused(true)} onBlur={e => { commit(e.target.value); setFocused(false) }} />
        : <input key={text} type={typeof value === 'number' ? 'number' : 'text'} step="any" defaultValue={text}
            className={bad ? 'bad' : ''} onFocus={() => setFocused(true)} onBlur={e => { commit(e.target.value); setFocused(false) }} />}
      {bad && <small className="err">{typeof value === 'number' ? '数値を入力してください' : 'JSONとして読み取れません'}</small>}
    </label>
  )
}

function MediaPicker({ kind, onPick, onClose }: { kind: string; onPick: (filename: string) => void; onClose: () => void }) {
  const [query, setQuery] = useState('')
  const [term, setTerm] = useState('')
  const [rows, setRows] = useState<string[] | null>(null)
  const [error, setError] = useState('')
  useEffect(() => {
    let alive = true
    setRows(null); setError('')
    call('list_inputs', { kind, limit: 100, ...(term ? { query: term } : {}) })
      .then(r => { if (alive) setRows((Array.isArray(obj(r).items) ? obj(r).items as unknown[] : []).map(i => String(obj(i).filename ?? '')).filter(Boolean)) })
      .catch(e => { if (alive) setError(errText(e)) })
    return () => { alive = false }
  }, [kind, term])
  return (
    <div className="wf-picker">
      <form onSubmit={e => { e.preventDefault(); setTerm(query.trim()) }}>
        <input type="search" placeholder="素材名で絞り込む" value={query} onChange={e => setQuery(e.target.value)} />
        <button>検索</button>
        <button type="button" onClick={onClose}>閉じる</button>
      </form>
      {error && <div className="msg" data-tone="error">{error}</div>}
      {rows === null ? !error && <p className="muted">読み込み中…</p>
        : rows.length ? <div className="wf-picker-list">{rows.map(f => <button type="button" key={f} onClick={() => onPick(f)}>{f}</button>)}</div>
        : <p className="muted">該当する素材がありません。「素材・出力」タブからアップロードできます。</p>}
    </div>
  )
}

/** Groups first (top to bottom), then nodes outside any group. */
function sections(g: Graph, show: (n: UNode) => boolean) {
  const nodes = g.nodes.filter(show).sort((a, b) => xy(a)[1] - xy(b)[1] || xy(a)[0] - xy(b)[0])
  const groups = [...(g.groups ?? [])].sort((a, b) => a.bounding[1] - b.bounding[1] || a.bounding[0] - b.bounding[0])
  const used = new Set<UNode>()
  const out = groups.map((gr, i) => {
    const list = nodes.filter(n => { const [x, y] = xy(n); return !used.has(n) && inside(gr.bounding, x, y) })
    list.forEach(n => used.add(n))
    return { key: `g${i}`, title: gr.title || 'グループ', color: gr.color, nodes: list }
  }).filter(s => s.nodes.length)
  const rest = nodes.filter(n => !used.has(n))
  if (rest.length) out.push({ key: 'rest', title: out.length ? 'グループ外' : '', color: undefined, nodes: rest })
  return out
}

function ParamsView({ g, choices, order, filter, isSub, setProp, enter }: {
  g: Graph; choices: Choices; order: Order; filter: string; isSub: (type: string) => boolean
  setProp: (id: Id, f: (n: UNode) => void) => void; enter: (type: string) => void
}) {
  const [picking, setPicking] = useState<string>()
  const q = filter.trim().toLowerCase()
  const list = sections(g, n => widgetEntries(n, order[n.type]).some(([, label]) => label !== 'upload') || isSub(n.type))
  if (!g.nodes.length) return <p className="empty">ノードがありません。「グラフ」でノードを追加してください。</p>
  const setW = (id: Id, k: string | number, v: unknown) => setProp(id, n => { (n.widgets_values as Record<string | number, unknown>)[k] = v })

  const card = (n: UNode) => {
    // "upload" is ComfyUI's file button, not a value to edit.
    const entries = widgetEntries(n, order[n.type]).filter(([, label]) => label !== 'upload')
    const name = n.title || n.type
    const hit = !q || `${name} ${n.type}`.toLowerCase().includes(q)
    const shown = hit ? entries : entries.filter(([, label]) => label.toLowerCase().includes(q))
    if (!hit && !shown.length) return null
    const off = n.mode === 2 || n.mode === 4
    const fields = shown.map(([k, label, v]) => {
      const key = `${String(n.id)}:${k}`
      if (label === 'control_after_generate') {
        return (
          <label key={key} className="field">
            <span>実行後の seed</span>
            <select value={String(v)} onChange={e => setW(n.id, k, e.target.value)}>
              {CONTROL.map(c => <option key={c} value={c}>{CONTROL_LABEL[c]}</option>)}
            </select>
          </label>
        )
      }
      const next = entries[entries.findIndex(e => e[0] === k) + 1]
      const seed = typeof v === 'number' && next?.[1] === 'control_after_generate'
      const media = MEDIA_FIELDS.has(label) && typeof v === 'string'
      return (
        <div key={key} className="wf-row">
          <Field label={label} value={v} choices={choices[n.type]?.[label]} onCommit={nv => setW(n.id, k, nv)} />
          {seed && <button type="button" onClick={() => setW(n.id, k, randomSeed())}>ランダム</button>}
          {media && <button type="button" onClick={() => setPicking(picking === key ? undefined : key)}>素材から選ぶ</button>}
          {picking === key && <MediaPicker kind={label} onPick={f => { setW(n.id, k, f); setPicking(undefined) }} onClose={() => setPicking(undefined)} />}
        </div>
      )
    })
    const head = (
      <>
        <strong>{name}</strong>
        {n.title && n.title !== n.type && <span className="muted"> {n.type}</span>}
        {off && <span className="badge">{n.mode === 4 ? 'バイパス' : 'ミュート'}</span>}
        <select className="wf-mode" aria-label={`${name} のモード`} value={n.mode ?? 0}
          onClick={e => e.stopPropagation()} onChange={e => setProp(n.id, x => { x.mode = Number(e.target.value) })}>
          {MODES.map(([v, l]) => <option key={v} value={v}>{l}</option>)}
          {!MODES.some(([v]) => v === (n.mode ?? 0)) && <option value={n.mode}>その他 ({n.mode})</option>}
        </select>
      </>
    )
    const body = (
      <>
        {isSub(n.type) && <div><button type="button" onClick={() => enter(n.type)}>サブグラフを開く</button></div>}
        {fields}
      </>
    )
    return off && !q
      ? <details key={String(n.id)} className="wf-card off"><summary>{head}</summary>{body}</details>
      : <section key={String(n.id)} className={`wf-card${off ? ' off' : ''}`}><header>{head}</header>{body}</section>
  }

  return (
    <div className="wf-params">
      {list.map(s => {
        const cards = s.nodes.map(card).filter(Boolean)
        return cards.length > 0 && (
          <section key={s.key} className="wf-section">
            {s.title && <h3 style={s.color ? { borderColor: s.color } : undefined}>{s.title}</h3>}
            {cards}
          </section>
        )
      })}
    </div>
  )
}

const asDedicatedJob = (raw: unknown): { tool: string; note: string; arguments: Record<string, unknown> } | null => {
  const r = obj(raw)
  if ((r.backend !== 'sdcpp' && r.backend !== 'tela' && r.backend !== 'music' && r.backend !== 'seedvr2' && !UPSCALE_MODELS.some(model => model === r.backend)) || !r.arguments || typeof r.arguments !== 'object' || Array.isArray(r.arguments)) return null
  return {
    tool: typeof r.tool === 'string' && r.tool ? r.tool : (r.backend === 'sdcpp' ? 'generate_sdcpp' : r.backend === 'tela' ? 'generate_h3' : r.backend === 'music' ? 'generate_music' : 'upscale_video'),
    note: typeof r.note === 'string' && r.note ? r.note : '下の引数を使って専用ツールから再実行できます。',
    arguments: r.arguments as Record<string, unknown>,
  }
}

// request changes on every "edit workflow" click, so choosing the same job again re-runs the load (or the unsaved-changes prompt).
export function Workflows({ promptId, initial, filename, request, onJob }: { promptId?: string; initial?: unknown; filename?: string; request: number; onJob: (id: string) => void }) {
  const [wf, setWf] = useState<Workflow | null>(null)
  const [path, setPath] = useState<string[]>([])
  const [files, setFiles] = useState<string[]>([])
  const [source, setSource] = useState<WorkflowSource>('')
  const current = typeof source === 'string' && !source.startsWith(JOB) ? source : ''
  const [dirty, setDirty] = useState(false)
  const [discard, setDiscard] = useState<string | null>(null)
  const [view, setView] = useState<'params' | 'graph'>('params')
  const [filter, setFilter] = useState('')
  const [saving, setSaving] = useState(false)
  const [saveName, setSaveName] = useState('')
  const [gpu, setGpu] = useState<Gpu>('auto')
  const [pending, setPending] = useState<PendingRun | null>(null)
  // Bumped on every edit and on opening a document. Saves and queued runs compare it before touching state.
  const revision = useRef(0)
  const sentAt = useRef(0)
  // The latest load wins; an older file or job load finishing later is dropped.
  const loads = useRef(0)
  const dirtyRef = useRef(false)
  dirtyRef.current = dirty
  const [query, setQuery] = useState('')
  const [found, setFound] = useState<{ type: string; label: string }[]>([])
  const [choices, setChoices] = useState<Choices>({})
  const [order, setOrder] = useState<Order>({})
  const asked = useRef(new Set<string>())
  const [approvals, setApprovals] = useState(() => new Map<WorkflowSource, string>())
  const approval = approvals.get(source)
  const [operating, setOperating] = useState(false)
  const [stage, setStage] = useState('')
  const [loadingSource, setLoadingSource] = useState(true)
  const operation = useRef(false)
  const busy = operating || loadingSource
  const [note, setNote] = useState('')
  const [dedicatedJob, setDedicatedJob] = useState<{ tool: string; note: string; arguments: Record<string, unknown> } | null>(null)
  const [errors, setErrors] = useState<string[]>([])
  const [warnings, setWarnings] = useState<string[]>([])
  const [rf, setRf] = useState<ReactFlowInstance | null>(null)
  const [fitKey, setFitKey] = useState(0)
  const pane = useRef<HTMLDivElement>(null)

  const flow = useMemo(() => (wf ? toFlow(wf, graphAt(wf, path)) : { nodes: [], edges: [] }), [wf, path])
  const [nodes, setNodes, onNodesChange] = useNodesState<Node>([])
  const [edges, setEdges, onEdgesChange] = useEdgesState<Edge>([])
  useEffect(() => {
    setNodes(prev => {
      const sel = new Set(prev.filter(n => n.selected).map(n => n.id))
      return flow.nodes.map(n => ({ ...n, selected: sel.has(n.id) }))
    })
    setEdges(flow.edges)
  }, [flow, setNodes, setEdges])
  useEffect(() => {
    if (!fitKey) return
    const t = setTimeout(() => void rf?.fitView(), 60)
    return () => clearTimeout(t)
  }, [fitKey, rf])

  // Dropdown choices come from the live node definitions. Without them the fields stay free text.
  const typesKey = useMemo(() => {
    if (!wf) return ''
    const subs = new Set(subgraphs(wf).map(s => s.id))
    return [...new Set([wf, ...subgraphs(wf)].flatMap(g => g.nodes.map(n => n.type)))].filter(t => !subs.has(t)).sort().join('\n')
  }, [wf])
  useEffect(() => {
    const missing = typesKey.split('\n').filter(t => t && !asked.current.has(t))
    missing.forEach(t => asked.current.add(t))
    for (let i = 0; i < missing.length; i += 64) {
      const batch = missing.slice(i, i + 64)
      call('read_split_node_choices', { node_types: batch })
        .then(r => { setChoices(c => ({ ...c, ...(obj(obj(r).choices) as Choices) })); setOrder(o => ({ ...o, ...(obj(obj(r).widgets) as Order) })) })
        .catch(() => batch.forEach(t => asked.current.delete(t)))
    }
  }, [typesKey])

  const run = async (f: () => Promise<void>) => {
    if (loadingSource || operation.current) return
    operation.current = true
    setOperating(true); setErrors([]); setNote('')
    try { await f() } catch (e) { setErrors([errText(e)]) } finally { operation.current = false; setOperating(false); setStage('') }
  }
  const edit = (f: (d: Workflow, g: Graph) => void) => {
    revision.current++
    setDirty(true)
    setWf(w => {
      if (!w) return w
      const d = structuredClone(w)
      f(d, graphAt(d, path))
      return d
    })
  }
  const setProp = (id: Id, f: (n: UNode) => void) => edit((_, g) => { const n = findN(g, id); if (n) f(n) })
  const navigate = (p: string[]) => { setPath(p); setNodes([]); setFitKey(k => k + 1) }
  const open = (w: Workflow, doc: WorkflowSource = Symbol()) => { revision.current++; setSource(doc); setDedicatedJob(null); setWf(w); setDirty(false); setSaving(false); navigate([]) }
  const openDedicatedJob = (t: NonNullable<ReturnType<typeof asDedicatedJob>>) => { revision.current++; setSource(''); setWf(null); setDirty(false); setSaving(false); setWarnings([]); setDedicatedJob(t); navigate([]) }
  const toUi = async (w: unknown) => {
    const ui = asUi(w)
    if (ui) return { workflow: ui, warnings: [] as string[] }
    const r = obj(await call('convert_split_workflow', { workflow: w, format: 'ui' }))
    const c = asUi(r.workflow)
    if (!c) throw new Error('UI形式のワークフローを取得できませんでした')
    return { workflow: c, warnings: strs(r.warnings) }
  }
  const listFiles = async () => strs(obj(await call('get_workflow', { action: 'list' })).workflows)

  useEffect(() => {
    if (dirtyRef.current && promptId) { setDiscard(JOB + promptId); return }
    let active = true
    const seq = ++loads.current
    setLoadingSource(true); setSource(''); setErrors([]); setWarnings([]); setNote(''); setWf(null); setDedicatedJob(null)
    async function loadSource() {
      const init = obj(initial)
      if (Array.isArray(init.workflows)) { setFiles(strs(init.workflows)); return }
      let dedicated = asDedicatedJob(init)
      let w: unknown = dedicated ? undefined : (init.workflow ?? initial)
      if (!dedicated && w === undefined && promptId) {
        const jobRes = obj(await call('get_job_workflow', { prompt_id: promptId }))
        dedicated = asDedicatedJob(jobRes)
        if (!dedicated) w = jobRes.workflow
      } else if (!dedicated && !promptId && filename && !asUi(w)) {
        w = await call('get_workflow', { action: 'get', filename, format: 'ui' })
      }
      if (!active) return
      if (dedicated) {
        openDedicatedJob(dedicated)
      } else if (w !== undefined) {
        const converted = await toUi(w)
        if (!active || seq !== loads.current) return
        setWarnings(converted.warnings); open(converted.workflow, promptId ? JOB + promptId : filename || undefined)
      }
      const files = await listFiles()
      if (active) setFiles(files)
    }
    void loadSource().catch(e => { if (active) setErrors([errText(e)]) }).finally(() => { if (active) setLoadingSource(false) })
    return () => { active = false }
  }, [initial, promptId, filename, request])

  const loadFile = (name: string) => run(async () => {
    const seq = ++loads.current
    setStage('読み込み中…')
    const converted = await toUi(await call('get_workflow', { action: 'get', filename: name, format: 'ui' }))
    if (seq !== loads.current) return
    setWarnings(converted.warnings); open(converted.workflow, name)
  })
  const loadJob = (id: string) => run(async () => {
    const seq = ++loads.current
    setStage('読み込み中…')
    const jobRes = obj(await call('get_job_workflow', { prompt_id: id }))
    if (seq !== loads.current) return
    const dedicated = asDedicatedJob(jobRes)
    if (dedicated) {
      openDedicatedJob(dedicated)
      return
    }
    const converted = await toUi(jobRes.workflow)
    if (seq !== loads.current) return
    setWarnings(converted.warnings); open(converted.workflow, JOB + id)
  })
  const choose = (target: string) => {
    if (!target) return
    if (dirty) { setDiscard(target); return }
    if (target === NEW) open(structuredClone(EMPTY))
    else if (target) void loadFile(target)
  }

  const openSave = () => {
    setSaveName(current ? `${current.replace(/\.json$/i, '')}（編集）.json` : '新しいワークフロー.json')
    setSaving(true)
  }
  const save = () => run(async () => {
    const raw = saveName.trim()
    if (!wf || !raw) throw new Error('保存するファイル名を入力してください')
    const savedAt = revision.current
    const name = /\.json$/i.test(raw) ? raw : `${raw}.json`
    setStage('API形式に変換中…')
    const api = await toApi()
    setStage('検証中…')
    if (!await validate(api)) return
    setStage('保存中…')
    const p = problems(await call('save_workflow', { filename: name, workflow: wf }))
    if (p.length) { setErrors(p); return }
    setNote(`保存しました: ${name}`)
    if (!current) {
      // First save of a draft or job workflow moves its pending run and approval to the file.
      setPending(p => p?.doc === source ? { ...p, doc: name } : p)
      if (approval) setApprovals(previous => {
        const next = new Map(previous)
        next.delete(source)
        return next.set(name, approval)
      })
    }
    setSource(active => active === source ? name : active); setSaving(false)
    if (revision.current === savedAt) setDirty(false)
    setFiles(await listFiles())
  })

  const toApi = async () => {
    const r = obj(await call('convert_split_workflow', { workflow: wf, format: 'api' }))
    setWarnings(strs(r.warnings))
    if (!r.workflow) throw new Error('API形式に変換できませんでした')
    return r.workflow
  }
  const validate = async (api: unknown) => {
    const result = await call('create_workflow', { action: 'validate', workflow: api })
    // comfyui-mcp puts its verdict in the report heading. Warning text can mention errors.
    const p = typeof result === 'string' && !/^## Workflow is valid(?: with \d+ warning\(s\))?\s*$/i.test(result.trim().split('\n', 1)[0])
      ? [result || '検証結果を取得できませんでした'] : problems(result)
    setErrors(p)
    if (!p.length) setNote('検証に成功しました')
    return p.length === 0
  }

  /** 送信内容は凍結しておく。結果が確定しない場合は、同じ request_id・workflow・gpu のまま再送できる。 */
  const send = async (req: Frozen, doc: WorkflowSource) => {
    const payload: Frozen = { request_id: req.request_id, workflow: req.workflow, gpu: req.gpu }
    setPending({ ...payload, doc })
    setStage('送信中…')
    let r: Record<string, unknown>
    try {
      r = obj(await call('enqueue_workflow', payload))
    } catch (e) {
      setErrors([`送信結果を確認できませんでした。同じリクエストで再送できます: ${errText(e)}`])
      return
    }
    if (typeof r.prompt_id === 'string') {
      setPending(null); setNote(`キューに登録しました: ${r.prompt_id}`)
      // Compute the next seeds once; only a seed that actually changes marks the document as changed.
      const slots = wf && revision.current === sentAt.current ? seedSlots(wf) : []
      const next = slots.map(([w, i]) => nextSeed(w[i] as number, w[i + 1]))
      if (next.some((v, k) => v !== slots[k][0][slots[k][1]])) edit(d => seedSlots(d).forEach(([w, i], k) => { w[i] = next[k] }))
      onJob(r.prompt_id)
      return
    }
    if (typeof r.approval_url === 'string') {
      const url = approvalUrl(r.approval_url)
      if (!url) throw new Error('承認URLが不正なため開けません')
      setPending(null)
      setApprovals(previous => new Map(previous).set(doc, url))
      return
    }
    throw new Error(problems(r).join('\n') || '不明な応答です')
  }
  const submit = () => run(async () => {
    // Record before converting: edits made while converting are not part of this run.
    const doc = source
    setApprovals(previous => {
      if (!previous.has(doc)) return previous
      const next = new Map(previous)
      next.delete(doc)
      return next
    })
    sentAt.current = revision.current
    setStage('API形式に変換中…')
    const api = await toApi()
    setStage('検証中…')
    if (await validate(api)) await send({ request_id: crypto.randomUUID(), workflow: api, gpu }, doc)
  })

  const search = () => run(async () => {
    const r = await call('list_nodes', { query })
    const o = obj(r)
    const list: unknown[] = Array.isArray(r) ? r
      : [o.nodes, o.results, o.items].find(Array.isArray) ?? (o.nodes && typeof o.nodes === 'object' ? Object.keys(o.nodes) : [])
    setFound(list.map(x => {
      const e = obj(x)
      const type = typeof x === 'string' ? x : String(e.name ?? e.type ?? e.class_type ?? '')
      return { type, label: String(e.display_name ?? type) }
    }).filter(x => x.type))
  })

  const addNode = (type: string) => run(async () => {
    const r = obj(await call('convert_split_workflow', { workflow: { '1': { class_type: type, inputs: {} } }, format: 'ui' }))
    setWarnings(strs(r.warnings))
    const tmpl = asUi(r.workflow)?.nodes[0]
    if (!tmpl) throw new Error(`ノードを作成できませんでした: ${type}`)
    const box = pane.current?.getBoundingClientRect()
    const at = rf && box ? rf.screenToFlowPosition({ x: box.left + box.width / 2, y: box.top + box.height / 2 }) : { x: 0, y: 0 }
    edit((d, g) => {
      const n = structuredClone(tmpl)
      const id = nextId(d, 'node')
      n.id = g.nodes.length && g.nodes.every(x => typeof x.id === 'string') ? String(id) : id
      n.pos = [at.x, at.y]
      n.mode = 0
      n.inputs?.forEach(s => { s.link = null })
      n.outputs?.forEach(s => { s.links = [] })
      g.nodes.push(n)
    })
  })

  const connect = (c: Connection) => edit((d, g) => {
    const real = (s: string) => findN(g, s)?.id ?? Number(s)
    addLink(d, g, path.length === 0, real(c.source), Number(c.sourceHandle?.slice(1)), real(c.target), Number(c.targetHandle?.slice(1)))
  })

  const removeItems = (ids: string[], edgeIds: string[]) => edit((_, g) => {
    for (const e of edgeIds) removeLink(g, Number(e.slice(4)))
    for (const id of ids.filter(i => !i.startsWith('grp:') && i !== String(SUB_IN) && i !== String(SUB_OUT))) {
      for (const l of g.links.map(readLink).filter(l => same(l.o, id) || same(l.t, id))) removeLink(g, l.id)
      g.nodes = g.nodes.filter(n => !same(n.id, id))
    }
    const gi = new Set(ids.filter(i => i.startsWith('grp:')).map(i => Number(i.slice(4))))
    if (g.groups && gi.size) g.groups = g.groups.filter((_, i) => !gi.has(i))
  })

  const dragStop = (_: unknown, __: Node, moved: Node[]) => edit((_d, g) => {
    const ids = new Set(moved.map(m => m.id))
    for (const m of moved) {
      const { x, y } = m.position
      if (m.id.startsWith('grp:')) {
        const gr = g.groups?.[Number(m.id.slice(4))]
        if (!gr) continue
        const [dx, dy] = [x - gr.bounding[0], y - gr.bounding[1]]
        for (const n of g.nodes) {
          const [nx, ny] = xy(n)
          if (!ids.has(String(n.id)) && inside(gr.bounding, nx, ny)) {
            setXY(n, nx + dx, ny + dy)
            ids.add(String(n.id))
          }
        }
        gr.bounding[0] = x; gr.bounding[1] = y
      } else if (m.type === 'wfIo') {
        const b = (m.id === String(SUB_IN) ? g.inputNode : g.outputNode)?.bounding
        if (b) { b[0] = x; b[1] = y }
      } else {
        const n = findN(g, m.id)
        if (n) setXY(n, x, y)
      }
    }
  })

  const selNodes = nodes.filter(n => n.selected)
  const selNodeIds = selNodes.filter(n => n.type === 'wfNode').map(n => n.id)
  const cur = wf ? graphAt(wf, path) : null
  const first = selNodes[0]
  const selN = first?.type === 'wfNode' && cur ? findN(cur, first.id) : undefined
  const selGi = first?.type === 'wfGroup' ? Number(first.id.slice(4)) : -1
  const selG = cur?.groups?.[selGi]
  const isSub = (type: string) => !!wf && subgraphs(wf).some(s => s.id === type)
  const enter = (type: string) => navigate([...path, type])

  const bypass = () => edit((_, g) => {
    const ns = g.nodes.filter(n => selNodeIds.includes(String(n.id)))
    const on = ns.every(n => n.mode === 4)
    ns.forEach(n => { n.mode = on ? 0 : 4 })
  })

  const makeGroup = () => {
    const sel = selNodes.filter(n => n.type === 'wfNode')
    if (!sel.length) return
    const xs = sel.flatMap(n => [n.position.x, n.position.x + (n.measured?.width ?? 200)])
    const ys = sel.flatMap(n => [n.position.y, n.position.y + (n.measured?.height ?? 100)])
    const [x, y] = [Math.min(...xs) - 20, Math.min(...ys) - 50]
    const bounding = [x, y, Math.max(...xs) + 20 - x, Math.max(...ys) + 20 - y]
    edit((d, g) => {
      const groups = (g.groups ??= [])
      const gr: Group = { title: 'グループ', bounding, color: '#3f789e' }
      if (groups.some(v => v.id !== undefined) || Number(d.version ?? 0) >= 1) {
        const all = [d, ...subgraphs(d)].flatMap(v => v.groups ?? []).map(v => v.id ?? 0)
        gr.id = Math.max(d.state?.lastGroupId ?? 0, ...all) + 1
        if (d.state) d.state.lastGroupId = gr.id
      }
      groups.push(gr)
    })
  }

  const off = busy || !wf
  return (
    <div className="wf-root">
      <div className="wf-bar">
        <label className="wf-label">ワークフロー
          <select value={current} disabled={busy} onChange={e => choose(e.target.value)}>
            <option value="" disabled>{wf ? '未保存のワークフロー' : '選択してください'}</option>
            {files.map(f => <option key={f} value={f}>{f}</option>)}
          </select>
        </label>
        <button disabled={busy} onClick={() => choose(NEW)}>新規</button>
        {dirty && <span className="muted">未保存の変更があります</span>}
        <span className="spacer" />
        <button disabled={off} onClick={openSave}>名前を付けて保存…</button>
        <button disabled={off} onClick={() => run(async () => { setStage('API形式に変換中…'); const api = await toApi(); setStage('検証中…'); await validate(api) })}>検証</button>
        <label className="wf-label">実行先
          <select value={gpu} onChange={e => setGpu(e.target.value as Gpu)}>
            {GPUS.map(g => <option key={g} value={g}>{GPU_LABEL[g]}</option>)}
          </select>
        </label>
        <button data-variant="primary" disabled={off || !!pending} onClick={submit}>実行</button>
      </div>
      {saving && (
        <form className="wf-bar" onSubmit={e => { e.preventDefault(); void save() }}>
          <label className="wf-label">保存名<input autoFocus value={saveName} onChange={e => setSaveName(e.target.value)} /></label>
          <button data-variant="primary" disabled={busy || !saveName.trim()}>保存</button>
          <button type="button" onClick={() => setSaving(false)}>キャンセル</button>
          <span className="muted">保存前に検証します。同じ名前のファイルは上書きしません。</span>
        </form>
      )}
      {discard !== null && (
        <div className="msg" data-tone="warn">
          編集中の内容は保存されていません。破棄して{discard === NEW ? '新規作成し' : discard.startsWith(JOB) ? 'ジョブのワークフローを開き' : `「${discard}」を開き`}ますか？
          <button disabled={busy} onClick={() => {
            const d = discard; setDiscard(null)
            if (d === NEW) open(structuredClone(EMPTY)); else if (d.startsWith(JOB)) void loadJob(d.slice(JOB.length)); else void loadFile(d)
          }}>破棄して続ける</button>
          <button onClick={() => setDiscard(null)}>やめる</button>
        </div>
      )}
      {approval && <div className="msg" data-tone="warn">外部サービスへの送信は本人の承認待ちです。<button onClick={() => void openLink(approval)}>承認内容を確認</button></div>}
      {pending && !busy && (
        <div className="msg" data-tone="warn">
          送信結果を確認できていない実行があります（実行先: {GPU_LABEL[pending.gpu]}）。
          <button onClick={() => run(() => send(pending, pending.doc))}>同じ内容で再送</button>
          <button onClick={() => setPending(null)}>破棄</button>
        </div>
      )}
      {busy && <div className="msg" data-tone="info" role="status">{stage || (loadingSource ? '読み込み中…' : '処理中…')}</div>}
      {note && <div className="msg" data-tone="ok">{note}</div>}
      {errors.map((e, i) => <div key={`e${i}`} className="msg" data-tone="error" role="alert">{e}</div>)}
      {warnings.map((w, i) => <div key={`w${i}`} className="msg" data-tone="warn">警告: {w}</div>)}
      {dedicatedJob && (
        <div className="wf-card">
          <div className="msg" data-tone="info">
            実行に使ったツールは <code>{dedicatedJob.tool}</code> です。
          </div>
          <p className="muted">{dedicatedJob.note}</p>
          <pre className="wf-json">{JSON.stringify(dedicatedJob.arguments, null, 2)}</pre>
        </div>
      )}
      {wf && (
        <div className="wf-bar">
          <div className="segmented" role="group" aria-label="表示">
            <button aria-pressed={view === 'params'} onClick={() => setView('params')}>パラメータ</button>
            <button aria-pressed={view === 'graph'} onClick={() => { setView('graph'); setFitKey(k => k + 1) }}>グラフ</button>
          </div>
          {path.length > 0 && (
            <nav className="crumbs" aria-label="階層">
              <button onClick={() => navigate([])}>ルート</button>
              {path.map((id, i) => (
                <button key={i} disabled={i === path.length - 1} onClick={() => navigate(path.slice(0, i + 1))}>› {subgraphs(wf).find(s => s.id === id)?.name || id}</button>
              ))}
            </nav>
          )}
          <span className="spacer" />
          {view === 'params'
            ? <input type="search" aria-label="項目を絞り込む" placeholder="項目を絞り込む" value={filter} onChange={e => setFilter(e.target.value)} />
            : <>
                <button disabled={!selNodeIds.length} onClick={bypass}>バイパス切替</button>
                <button disabled={!selNodeIds.length} onClick={makeGroup}>グループ化</button>
                <button disabled={!selNodes.length && !edges.some(e => e.selected)}
                  onClick={() => removeItems(selNodes.map(n => n.id), edges.filter(e => e.selected).map(e => e.id))}>選択を削除</button>
              </>}
          {getLaunch().fullscreen && <button onClick={() => void expand()}>{view === 'graph' ? '全画面で編集' : '全画面'}</button>}
        </div>
      )}
      {!wf ? !loadingSource && (
        <div className="wf-empty">
          <h3>ワークフローを開く</h3>
          {files.length
            ? <div className="wf-files">{files.map(f => <button key={f} disabled={busy} onClick={() => void loadFile(f)}>{f}</button>)}</div>
            : <p className="muted">保存済みのワークフローはありません。</p>}
          <button onClick={() => open(structuredClone(EMPTY))}>新規作成</button>
        </div>
      ) : view === 'params' ? (
        // Locked while running or saving, so an edit can never land between what was sent and the seed update.
        cur && <fieldset className="wf-lock" disabled={busy}><ParamsView g={cur} choices={choices} order={order} filter={filter} isSub={isSub} setProp={setProp} enter={enter} /></fieldset>
      ) : (
        <div className="wf-main">
          <div className="wf-canvas" ref={pane}>
            <ReactFlow nodes={nodes} edges={edges} nodeTypes={nodeTypes} onNodesChange={onNodesChange} onEdgesChange={onEdgesChange}
              onConnect={connect} onNodeDragStop={dragStop} onInit={setRf} minZoom={0.05} deleteKeyCode={['Delete', 'Backspace']}
              onDelete={({ nodes: ns, edges: es }) => removeItems(ns.map(n => n.id), es.map(e => e.id))}
              onNodeDoubleClick={(_, n) => { const d = n.data as NodeData; if (n.type === 'wfNode' && d.sub) enter(d.n.type) }}>
              <Background />
              <Controls />
              <MiniMap pannable zoomable />
            </ReactFlow>
          </div>
          <fieldset className="panel" disabled={busy}>
            <h4>ノードを追加</h4>
            <div className="toolbar">
              <input placeholder="ノード種別を検索" value={query} onChange={e => setQuery(e.target.value)}
                onKeyDown={e => { if (e.key === 'Enter' && query.trim()) void search() }} />
              <button disabled={busy || !query.trim()} onClick={search}>検索</button>
            </div>
            <div className="found">
              {found.map(f => <button key={f.type} disabled={off} onClick={() => addNode(f.type)}>{f.label}{f.label !== f.type && ` (${f.type})`}</button>)}
            </div>
            {selN && (
              <div className="field">
                <h4>{selN.title || selN.type} <span className="muted">#{String(selN.id)}</span></h4>
                <Field key={`t${String(selN.id)}`} label="タイトル" value={selN.title ?? ''} onCommit={v => setProp(selN.id, n => { n.title = String(v) })} />
                <label className="field">
                  <span>モード</span>
                  <select value={selN.mode ?? 0} onChange={e => setProp(selN.id, n => { n.mode = Number(e.target.value) })}>
                    {MODES.map(([v, l]) => <option key={v} value={v}>{l}</option>)}
                    {!MODES.some(([v]) => v === (selN.mode ?? 0)) && <option value={selN.mode}>その他 ({selN.mode})</option>}
                  </select>
                </label>
                {isSub(selN.type) && <button onClick={() => enter(selN.type)}>サブグラフを開く</button>}
                {widgetEntries(selN, order[selN.type]).map(([k, label, v]) => (
                  <Field key={`${String(selN.id)}:${k}`} label={label} value={v} choices={choices[selN.type]?.[label]}
                    onCommit={nv => setProp(selN.id, n => { (n.widgets_values as Record<string | number, unknown>)[k] = nv })} />
                ))}
              </div>
            )}
            {selG && (
              <div className="field">
                <h4>グループ</h4>
                <Field key={`gt${selGi}`} label="タイトル" value={selG.title ?? ''}
                  onCommit={v => edit((_, g) => { const gr = g.groups?.[selGi]; if (gr) gr.title = String(v) })} />
                <Field key={`gc${selGi}`} label="色" value={selG.color ?? '#3f789e'}
                  onCommit={v => edit((_, g) => { const gr = g.groups?.[selGi]; if (gr) gr.color = String(v) })} />
              </div>
            )}
            {!selN && !selG && <p className="muted">ノードかグループを選択すると、ここで編集できます。</p>}
          </fieldset>
        </div>
      )}
    </div>
  )
}

import { Fragment, useEffect, useRef, useState, type ReactNode } from 'react';
import { call, callRaw, payload, type Result } from './host';

type Obj = Record<string, unknown>;
type Phase = 'submitting' | 'running' | 'done' | 'failed' | 'unknown' | 'error';
type OpRef = { id: string; tool: string; args: Obj };
type Op = OpRef & { phase: Phase; accepted: boolean; result?: unknown; error?: string };
type Confirm = { title: string; tool: string; args: Obj; body: ReactNode };
type Entry = { name: string; path?: string; size?: number };
type Tab = 'models' | 'env' | 'nodes' | 'billing';
type Listed = { args: Obj; result: unknown };

const MODEL_TOOLS = ['list_models', 'inspect_model', 'remove_model', 'restore_model', 'add_model'];
const ENV_TOOLS = ['get_split_status', 'prepare_environment', 'change_node', 'apply_environment', 'discard_environment'];
const NODE_TOOLS = ['list_nodes', 'search_custom_nodes'];
const ENV_WRITES = new Set(ENV_TOOLS.slice(1));
const WRITES = new Set(['inspect_model', 'remove_model', 'restore_model', 'add_model', ...ENV_WRITES]);
const SHA256 = /^[0-9a-f]{64}$/i;
const POLL_MS = 2000;

const PHASE_LABEL: Record<Phase, string> = {
  submitting: '送信中',
  running: '実行中',
  done: '完了',
  failed: '失敗',
  unknown: '結果不明。対象のモデルまたは環境の状態を確認してください。',
  error: 'エラー',
};

const isObj = (v: unknown): v is Obj => typeof v === 'object' && v !== null && !Array.isArray(v);
const str = (v: unknown) => (typeof v === 'string' && v !== '' ? v : undefined);
const num = (v: unknown) => (typeof v === 'number' && Number.isFinite(v) ? v : undefined);
const show = (v: unknown) => (v === undefined || v === null ? '—' : typeof v === 'object' ? JSON.stringify(v) : String(v));
const pretty = (v: unknown) => (typeof v === 'string' ? v : JSON.stringify(v, null, 2));
const errText = (e: unknown) =>
  e instanceof Error ? e.message : isObj(e) && typeof e.message === 'string' ? e.message : String(e);

function fmtBytes(n: number) {
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0;
  while (n >= 1024 && i < units.length - 1) {
    n /= 1024;
    i++;
  }
  return `${n.toFixed(i ? 1 : 0)} ${units[i]}`;
}

function fmt(key: string, v: unknown) {
  if (typeof v === 'number' && /usd/i.test(key)) return `$${v.toFixed(2)}`;
  if (typeof v === 'number' && /bytes/i.test(key)) return fmtBytes(v);
  return show(v);
}

// 操作の状態。status が無い同期応答は完了とみなし、未知の status は get_admin_operation で追跡する。
function phaseOf(r: unknown): Phase {
  const o = isObj(r) ? r : {};
  const s = String(o.status ?? (isObj(o.result) ? o.result.status : undefined) ?? '').toLowerCase();
  if (s === 'unknown') return 'unknown';
  if (s === '' || ['completed', 'complete', 'succeeded', 'success', 'done', 'ok'].includes(s)) return 'done';
  if (['failed', 'error', 'cancelled', 'canceled', 'rejected'].includes(s)) return 'failed';
  return 'running';
}

function operationResult(result: Result, id?: string) {
  const data = payload(result);
  const receipt = isObj(data) && !!id && data.request_id === id;
  if (result.isError && !(receipt && (data.status === 'failed' || data.status === 'unknown'))) {
    throw Error(typeof data === 'string' ? data : JSON.stringify(data) ?? '操作の応答を取得できませんでした。');
  }
  if (id && isObj(data) && data.request_id !== undefined && !receipt) throw Error('別の操作の応答です。');
  return data;
}

function field(r: unknown, key: string) {
  const o = isObj(r) ? r : {};
  return str(o[key]) ?? (isObj(o.result) ? str(o.result[key]) : undefined);
}

// storage のカテゴリ内一覧は filename / name の場合がある。path が無ければ category/name で補う。
function toEntries(list: unknown, category?: string): Entry[] {
  if (!Array.isArray(list)) return [];
  return list.map((item) => {
    if (typeof item === 'string') return { name: item, path: category ? `${category}/${item}` : item };
    const o = isObj(item) ? item : {};
    const name = str(o.name) ?? str(o.filename) ?? str(o.path) ?? show(item);
    return { name, path: str(o.path) ?? (category ? `${category}/${name}` : undefined), size: num(o.size_bytes) };
  });
}

function rowsOf(r: unknown): unknown[] {
  if (Array.isArray(r)) return r;
  if (!isObj(r)) return [];
  for (const k of ['nodes', 'results', 'items']) if (Array.isArray(r[k])) return r[k] as unknown[];
  return [];
}

function Fields({ value, skip = [] }: { value: unknown; skip?: string[] }) {
  if (!isObj(value)) return value === undefined ? null : <pre>{pretty(value)}</pre>;
  const entries = Object.entries(value).filter(([k]) => !skip.includes(k));
  const flat = entries.filter(([, v]) => v === null || typeof v !== 'object');
  const nested = entries.filter(([, v]) => v !== null && typeof v === 'object');
  return (
    <>
      {flat.length > 0 && (
        <dl className="field">
          {flat.map(([k, v]) => (
            <Fragment key={k}>
              <dt>{k}</dt>
              <dd>{fmt(k, v)}</dd>
            </Fragment>
          ))}
        </dl>
      )}
      {nested.length > 0 && (
        <details>
          <summary>詳細（{nested.map(([k]) => k).join(', ')}）</summary>
          <pre>{JSON.stringify(Object.fromEntries(nested), null, 2)}</pre>
        </details>
      )}
    </>
  );
}

function Rows({ items }: { items: unknown[] }) {
  if (items.length === 0) return <p>該当なし</p>;
  return (
    <ul>
      {items.map((it) => {
        const o = isObj(it) ? it : {};
        const name = typeof it === 'string' ? it : str(o.name) ?? str(o.id) ?? str(o.title) ?? show(it);
        const version = str(o.version) ?? str(o.latest_version);
        const desc = str(o.description);
        return (
          <li key={str(o.id) ?? name}>
            <strong>{name}</strong>
            {version && <> <code>{version}</code></>}
            {desc && <div>{desc}</div>}
            {isObj(it) && (
              <details>
                <summary>詳細</summary>
                <pre>{JSON.stringify(it, null, 2)}</pre>
              </details>
            )}
          </li>
        );
      })}
    </ul>
  );
}

function ConfirmDialog({ c, disabled, onCancel, onOk }: { c: Confirm; disabled: boolean; onCancel: () => void; onOk: () => void }) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const d = ref.current;
    if (d && !d.open) d.showModal();
  }, []);
  return (
    <dialog
      ref={ref}
      aria-labelledby="admin-confirm-title"
      onCancel={(e) => {
        e.preventDefault();
        onCancel();
      }}
    >
      <h2 id="admin-confirm-title">{c.title}</h2>
      {c.body}
      <details>
        <summary>送信内容（{c.tool}）</summary>
        <pre>{JSON.stringify(c.args, null, 2)}</pre>
      </details>
      <div className="toolbar">
        <button type="button" onClick={onCancel} autoFocus>
          キャンセル
        </button>
        <button type="button" onClick={onOk} disabled={disabled}>
          実行
        </button>
      </div>
    </dialog>
  );
}

export function Admin({ tool, args, result }: { tool: string; args: Record<string, unknown>; result?: Result }) {
  const initial = result && !result.isError ? payload(result) : undefined;
  const [tab, setTab] = useState<Tab>(
    MODEL_TOOLS.includes(tool) ? 'models' : ENV_TOOLS.includes(tool) ? 'env' : NODE_TOOLS.includes(tool) ? 'nodes' : tool === 'get_modal_billing' ? 'billing' : 'models',
  );
  const [ops, setOps] = useState<Op[]>([]);
  const [confirm, setConfirm] = useState<Confirm | null>(null);
  const [loading, setLoading] = useState<string | null>(null);
  const [readErr, setReadErr] = useState<string>();
  const alive = useRef(true);
  const reads = useRef(new Map<string, symbol>());
  const started = useRef(false);

  // モデル
  const [mq, setMq] = useState(() => ({
    source: tool === 'list_models' && args.source === 'runtime' ? 'runtime' : 'storage',
    category: tool === 'list_models' ? str(args.category) ?? '' : '',
    query: tool === 'list_models' ? str(args.query) ?? '' : '',
    limit: (tool === 'list_models' && num(args.limit)) || 50,
  }));
  const [mres, setMres] = useState<Listed | null>(tool === 'list_models' && initial !== undefined ? { args, result: initial } : null);
  const [inspected, setInspected] = useState<{ path: string; version: string } | null>(null);
  const [removalId, setRemovalId] = useState(tool === 'restore_model' ? str(args.removal_id) ?? '' : '');
  const [add, setAdd] = useState({ repo: '', file: '', category: '', revision: '', sha256: '' });

  // 環境
  const [split, setSplit] = useState<unknown>(tool === 'get_split_status' ? initial : undefined);
  const [nc, setNc] = useState<{ action: 'install' | 'update'; node: string; version: string }>({ action: 'install', node: '', version: '' });

  // ノード・請求
  const [nq, setNq] = useState({
    query: tool === 'list_nodes' ? str(args.query) ?? '' : '',
    limit: (tool === 'list_nodes' && num(args.limit)) || 50,
  });
  const [nres, setNres] = useState<Listed | null>(tool === 'list_nodes' && initial !== undefined ? { args, result: initial } : null);
  const [sq, setSq] = useState(tool === 'search_custom_nodes' ? str(args.query) ?? '' : '');
  const [sres, setSres] = useState<unknown>(tool === 'search_custom_nodes' ? initial : undefined);
  const [billing, setBilling] = useState<unknown>(tool === 'get_modal_billing' ? initial : undefined);

  const mutating = ops.some((o) => o.phase === 'submitting' || o.phase === 'running');

  const upsert = (op: Op) => setOps((list) => [op, ...list.filter((o) => o.id !== op.id)]);
  const patch = (id: string, p: Partial<Op>) => setOps((list) => list.map((o) => (o.id === id ? { ...o, ...p } : o)));

  async function read(name: string, a: Obj, apply: (r: unknown) => void) {
    const token = Symbol(name);
    reads.current.set(name, token);
    setLoading([...reads.current.keys()].join(', '));
    setReadErr(undefined);
    try {
      const data = await call(name, a);
      if (reads.current.get(name) === token) apply(data);
    } catch (e) {
      if (reads.current.get(name) === token) setReadErr(name + ': ' + errText(e));
    } finally {
      if (reads.current.get(name) === token) {
        reads.current.delete(name);
        setLoading([...reads.current.keys()].join(', ') || null);
      }
    }
  }

  function finish(op: OpRef, r: unknown, p: Phase) {
    if (ENV_WRITES.has(op.tool)) {
      setSplit(undefined);
      void read('get_split_status', {}, setSplit);
    }
    if (p !== 'done') return;
    if (op.tool === 'inspect_model') {
      const path = str(op.args.path);
      const version = field(r, 'version');
      if (path && version) setInspected({ path, version });
    }
    if (op.tool === 'remove_model') {
      setInspected((cur) => (cur && cur.path === op.args.path ? null : cur));
      const rid = field(r, 'removal_id');
      if (rid) setRemovalId(current => current || rid);
    }
  }

  async function track(op: OpRef) {
    for (;;) {
      await new Promise((resolve) => setTimeout(resolve, POLL_MS));
      if (!alive.current) return;
      let r: unknown;
      try {
        r = operationResult(await callRaw('get_admin_operation', { request_id: op.id }), op.id);
      } catch (e) {
        patch(op.id, { phase: 'error', error: errText(e) });
        return;
      }
      const p = phaseOf(r);
      patch(op.id, { phase: p, result: r, error: undefined });
      if (p !== 'running') {
        finish(op, r, p);
        return;
      }
    }
  }

  function settle(op: OpRef, r: unknown) {
    const p = phaseOf(r);
    patch(op.id, { phase: p, result: r, accepted: true, error: undefined });
    if (p === 'running') void track(op);
    else finish(op, r, p);
  }

  async function send(op: OpRef) {
    let r: unknown;
    try {
      r = operationResult(await callRaw(op.tool, op.args), op.id);
    } catch (e) {
      patch(op.id, { phase: 'error', error: errText(e) });
      return;
    }
    settle(op, r);
  }

  function submit(t: string, a: Obj) {
    const id = str(a.request_id) ?? crypto.randomUUID();
    const op: OpRef = { id, tool: t, args: { ...a, request_id: id } };
    upsert({ ...op, phase: 'submitting', accepted: false });
    void send(op);
  }

  // 同じ request_id・同じ引数で再試行。受理済みなら再送せず追跡だけ再開する。
  function retry(op: Op) {
    if (op.accepted) {
      patch(op.id, { phase: 'running', error: undefined });
      void track(op);
    } else {
      patch(op.id, { phase: 'submitting', error: undefined });
      void send(op);
    }
  }

  function ask(title: string, t: string, a: Obj, body: ReactNode) {
    const previous = t === 'add_model' && ops.find(op => op.tool === t &&
      ['repo', 'file', 'category', 'revision', 'sha256'].every(key => op.args[key] === a[key]));
    const args = previous && (previous.phase === 'error' || previous.phase === 'unknown')
      ? previous.args : { ...a, request_id: crypto.randomUUID() };
    setConfirm({ title, tool: t, args, body });
  }

  // 直接呼び出された書き込みの応答は再実行せず表示し、request_id があれば追跡する。
  useEffect(() => {
    alive.current = true;
    if (!started.current && result && (WRITES.has(tool) || tool === 'get_admin_operation')) {
      started.current = true;
      const data = payload(result);
      const id = str(args.request_id) ?? field(data, 'request_id');
      const op = { id: id ?? 'initial', tool, args };
      try {
        const value = operationResult(result, id);
        const phase = phaseOf(value);
        if (phase === 'running' && !id) throw Error('request_id が無いため追跡できません');
        upsert({ ...op, phase, accepted: true, result: value });
        if (phase === 'running') void track(op);
        else finish(op, value, phase);
      } catch (e) {
        const original = str(args.request_id);
        const hasWriteArgs = WRITES.has(tool) && !!original && /^[a-zA-Z0-9_-]{1,96}$/.test(original) &&
          Object.keys(args).some(key => key !== 'request_id');
        const hasReceipt = isObj(data) && data.request_id === id && typeof data.status === 'string';
        upsert({ ...op, phase: 'error', accepted: !hasWriteArgs || hasReceipt, result: data, error: errText(e) });
      }
    }
    return () => {
      alive.current = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- 初回応答の表示のみ。再実行しない。
  }, []);

  // --- モデル一覧 ---
  const modelFormArgs = (): Obj => {
    const a: Obj = { source: mq.source, limit: mq.limit };
    if (mq.category) a.category = mq.category;
    if (mq.query) a.query = mq.query;
    return a;
  };
  const listModels = (base: Obj, offset: number) => {
    const a = { ...base, offset };
    void read('list_models', a, (r) => setMres({ args: a, result: r }));
  };
  const mr = isObj(mres?.result) ? mres.result : {};
  const mArgs = mres?.args ?? {};
  const mOffset = num(mArgs.offset) ?? 0;
  const mLimit = num(mArgs.limit) ?? 100;
  const mNext = num(mr.next_offset);
  const modelSource = str(mr.source) ?? str(mArgs.source) ?? 'storage';
  const isStorage = modelSource === 'storage';
  const categories = Array.isArray(mr.categories)
    ? mr.categories.map((c) => (typeof c === 'string' ? c : isObj(c) ? str(c.name) ?? show(c) : show(c)))
    : [];
  const models = toEntries(mr.entries ?? mr.models, str(mArgs.category));

  // --- 環境 ---
  const so = isObj(split) ? split : null;
  const active = so?.active;
  const candidate = isObj(so?.candidate) ? str(so.candidate.version) : str(so?.candidate);
  const envBusy = Boolean(so?.busy);
  const candidateStatus = isObj(so?.candidate) ? so.candidate.status : undefined;
  const editable = !!candidate && candidateStatus === 'editing';
  const discardable = editable || (!!candidate && candidateStatus === 'failed');
  const envLocked = mutating || envBusy || loading !== null;
  const candidateBlock = (
    <>
      <h3>候補環境</h3>
      <pre>{pretty(candidate)}</pre>
    </>
  );

  // --- ノード ---
  const listNodes = (base: Obj, offset: number) => {
    const a = { ...base, offset };
    void read('list_nodes', a, (r) => setNres({ args: a, result: r }));
  };
  const nArgs = nres?.args ?? {};
  const nOffset = num(nArgs.offset) ?? 0;
  const nLimit = num(nArgs.limit) ?? 50;
  const nNext = isObj(nres?.result) ? num(nres.result.next_offset) : undefined;

  const addValid =
    add.repo.trim() !== '' && add.file.trim() !== '' && add.category.trim() !== '' && (add.sha256 === '' || SHA256.test(add.sha256.trim()));

  return (
    <div className="management">
      <div className="toolbar" role="toolbar" aria-label="管理メニュー">
        {(
          [
            ['models', 'モデル'],
            ['env', '環境'],
            ['nodes', 'ノード'],
            ['billing', '請求'],
          ] as const
        ).map(([k, label]) => (
          <button key={k} type="button" aria-pressed={tab === k} onClick={() => setTab(k)}>
            {label}
          </button>
        ))}
        {loading && <span aria-live="polite">読み込み中: {loading}</span>}
      </div>

      {readErr && (
        <p role="alert" className="panel">
          {readErr}
        </p>
      )}

      {tab === 'models' && (
        <>
          <section className="panel" aria-label="モデル一覧">
            <form
              className="toolbar"
              onSubmit={(e) => {
                e.preventDefault();
                listModels(modelFormArgs(), 0);
              }}
            >
              <label className="field">
                ソース
                <select value={mq.source} onChange={(e) => setMq({ ...mq, source: e.target.value })}>
                  <option value="storage">保存済み (storage)</option>
                  <option value="runtime">実行環境 (runtime)</option>
                </select>
              </label>
              <label className="field">
                カテゴリ
                <input value={mq.category} onChange={(e) => setMq({ ...mq, category: e.target.value })} placeholder="空欄でカテゴリ一覧" />
              </label>
              <label className="field">
                検索
                <input value={mq.query} onChange={(e) => setMq({ ...mq, query: e.target.value })} />
              </label>
              <label className="field">
                件数
                <input type="number" min={1} value={mq.limit} onChange={(e) => setMq({ ...mq, limit: Math.max(1, Number(e.target.value) || 1) })} />
              </label>
              <button type="submit" disabled={loading !== null}>
                一覧
              </button>
            </form>

            {mres && (
              <>
                <p>
                  {modelSource}
                  {str(mArgs.category) && ` / ${str(mArgs.category)}`}
                  {str(mArgs.query) && ` / 「${str(mArgs.query)}」`} ・ offset {mOffset}
                </p>
                {!isStorage && mArgs.source !== 'runtime' && <p>保存済みモデルの一覧を取得できなかったため、実行環境の一覧を表示しています。</p>}

                {categories.length > 0 && (
                  <ul>
                    {categories.map((c) => (
                      <li key={c}>
                        <button
                          type="button"
                          disabled={loading !== null}
                          onClick={() => {
                            setMq({ source: modelSource, category: c, query: '', limit: mLimit });
                            listModels({ source: modelSource, category: c, limit: mLimit }, 0);
                          }}
                        >
                          {c}
                        </button>
                      </li>
                    ))}
                  </ul>
                )}

                {models.length > 0 && (
                  <table>
                    <thead>
                      <tr>
                        <th scope="col">名前</th>
                        <th scope="col">パス</th>
                        <th scope="col">サイズ</th>
                        <th scope="col">操作</th>
                      </tr>
                    </thead>
                    <tbody>
                      {models.map((m, i) => (
                        <tr key={`${m.path ?? m.name}-${i}`}>
                          <td>{m.name}</td>
                          <td>
                            <code>{m.path ?? '—'}</code>
                          </td>
                          <td>{m.size !== undefined ? fmtBytes(m.size) : '—'}</td>
                          <td>
                            {isStorage && m.path && (
                              <button
                                type="button"
                                disabled={mutating}
                                onClick={() => {
                                  setInspected(null);
                                  submit('inspect_model', { path: m.path });
                                }}
                              >
                                検査
                              </button>
                            )}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                )}
                {categories.length === 0 && models.length === 0 && <p>該当なし</p>}

                <div className="toolbar">
                  <button type="button" disabled={loading !== null || mOffset === 0} onClick={() => listModels(mArgs, Math.max(0, mOffset - mLimit))}>
                    前へ
                  </button>
                  <button type="button" disabled={loading !== null || mNext === undefined} onClick={() => mNext !== undefined && listModels(mArgs, mNext)}>
                    次へ
                  </button>
                </div>
                <Fields value={mres.result} skip={['categories', 'models', 'next_offset']} />
              </>
            )}
          </section>

          <section className="panel" aria-label="検査済みモデル">
            <h3>検査済みモデル</h3>
            {inspected ? (
              <dl className="field">
                <dt>パス</dt>
                <dd>
                  <code>{inspected.path}</code>
                </dd>
                <dt>SHA256</dt>
                <dd>
                  <code>{inspected.version}</code>
                </dd>
              </dl>
            ) : (
              <p>未検査です。退避するには一覧から「検査」を実行してください。</p>
            )}
            {inspected && !SHA256.test(inspected.version) && <p role="alert">検査結果のバージョンが SHA256 形式ではないため退避できません。</p>}
            <div className="toolbar">
              <button
                type="button"
                disabled={!inspected || !SHA256.test(inspected.version) || mutating}
                onClick={() =>
                  inspected &&
                  ask(
                    'モデルを退避',
                    'remove_model',
                    { path: inspected.path, version: inspected.version },
                    <dl className="field">
                      <dt>パス</dt>
                      <dd>
                        <code>{inspected.path}</code>
                      </dd>
                      <dt>SHA256</dt>
                      <dd>
                        <code>{inspected.version}</code>
                      </dd>
                    </dl>,
                  )
                }
              >
                退避…
              </button>
            </div>
          </section>

          <section className="panel" aria-label="モデルの復元">
            <h3>復元</h3>
            <div className="toolbar">
              <label className="field">
                removal_id
                <input value={removalId} onChange={(e) => setRemovalId(e.target.value)} />
              </label>
              <button
                type="button"
                disabled={removalId.trim() === '' || mutating}
                onClick={() =>
                  ask(
                    'モデルを復元',
                    'restore_model',
                    { removal_id: removalId.trim() },
                    <p>
                      removal_id <code>{removalId.trim()}</code> を復元します。
                    </p>,
                  )
                }
              >
                復元…
              </button>
            </div>
          </section>

          <section className="panel" aria-label="モデルの追加">
            <h3>追加</h3>
            <div className="toolbar">
              {(
                [
                  ['repo', 'リポジトリ *'],
                  ['file', 'ファイル *'],
                  ['category', 'カテゴリ *'],
                  ['revision', 'リビジョン'],
                  ['sha256', 'SHA256'],
                ] as const
              ).map(([k, label]) => (
                <label key={k} className="field">
                  {label}
                  <input value={add[k]} onChange={(e) => setAdd({ ...add, [k]: e.target.value })} />
                </label>
              ))}
              <button
                type="button"
                disabled={!addValid || mutating}
                onClick={() => {
                  const a: Obj = { repo: add.repo.trim(), file: add.file.trim(), category: add.category.trim() };
                  if (add.revision.trim()) a.revision = add.revision.trim();
                  if (add.sha256.trim()) a.sha256 = add.sha256.trim().toLowerCase();
                  ask('モデルを追加', 'add_model', a, <Fields value={a} />);
                }}
              >
                追加…
              </button>
            </div>
            {add.sha256 !== '' && !SHA256.test(add.sha256.trim()) && <p role="alert">SHA256 は64桁の16進数で入力してください。</p>}
          </section>
        </>
      )}

      {tab === 'env' && (
        <section className="panel" aria-label="分離構成の環境">
          <div className="toolbar">
            <button type="button" disabled={loading !== null || mutating} onClick={() => void read('get_split_status', {}, setSplit)}>
              状態取得
            </button>
          </div>
          {so ? (
            <>
              <dl className="field">
                <dt>稼働中の版</dt>
                <dd>
                  <code>{show(active)}</code>
                </dd>
                <dt>候補版</dt>
                <dd>
                  <code>{show(candidate)}</code>
                </dd>
                <dt>処理状態</dt>
                <dd>{envBusy ? '処理中' : 'なし'}</dd>
              </dl>
              <Fields value={so} skip={['active', 'candidate', 'busy']} />

              <div className="toolbar">
                <button
                  type="button"
                  disabled={envLocked || active === undefined || active === null}
                  onClick={() =>
                    ask(
                      '候補環境を準備',
                      'prepare_environment',
                      { active },
                      <>
                        <h3>稼働中の版</h3>
                        <pre>{pretty(active)}</pre>
                      </>,
                    )
                  }
                >
                  準備…
                </button>
                <button
                  type="button"
                  disabled={envLocked || !editable}
                  onClick={() =>
                    ask(
                      '候補環境を適用',
                      'apply_environment',
                      { candidate },
                      <>
                        {candidateBlock}
                        <h3>GPU検証</h3>
                        <p>この版をGPUで検証します。検証に成功すると稼働中の環境を切り替えます。</p>
                      </>,
                    )
                  }
                >
                  適用…
                </button>
                <button
                  type="button"
                  disabled={envLocked || !discardable}
                  onClick={() => ask('候補環境を破棄', 'discard_environment', { candidate }, candidateBlock)}
                >
                  破棄…
                </button>
              </div>

              <h3>カスタムノード変更（候補環境）</h3>
              <div className="toolbar">
                <label className="field">
                  操作
                  <select value={nc.action} onChange={(e) => setNc({ ...nc, action: e.target.value as 'install' | 'update' })}>
                    <option value="install">install</option>
                    <option value="update">update</option>
                  </select>
                </label>
                <label className="field">
                  ノード *
                  <input value={nc.node} onChange={(e) => setNc({ ...nc, node: e.target.value })} />
                </label>
                <label className="field">
                  バージョン
                  <input disabled={nc.action !== 'install'} value={nc.version} onChange={(e) => setNc({ ...nc, version: e.target.value })} />
                </label>
                <button
                  type="button"
                  disabled={envLocked || !editable || nc.node.trim() === ''}
                  onClick={() => {
                    const a: Obj = { candidate, action: nc.action, node: nc.node.trim() };
                    if (nc.action === 'install' && nc.version.trim()) a.version = nc.version.trim();
                    ask(
                      'カスタムノードを変更',
                      'change_node',
                      a,
                      <>
                        {candidateBlock}
                        <Fields value={{ action: a.action, node: a.node, version: a.version }} />
                      </>,
                    );
                  }}
                >
                  変更…
                </button>
              </div>
              {envBusy && <p>環境が処理中のため変更できません。</p>}
            </>
          ) : (
            <p>「状態取得」で現在の環境を表示します。</p>
          )}
        </section>
      )}

      {tab === 'nodes' && (
        <>
          <section className="panel" aria-label="導入済みノード">
            <form
              className="toolbar"
              onSubmit={(e) => {
                e.preventDefault();
                listNodes({ query: nq.query, limit: nq.limit }, 0);
              }}
            >
              <label className="field">
                検索
                <input value={nq.query} onChange={(e) => setNq({ ...nq, query: e.target.value })} />
              </label>
              <label className="field">
                件数
                <input type="number" min={1} value={nq.limit} onChange={(e) => setNq({ ...nq, limit: Math.max(1, Number(e.target.value) || 1) })} />
              </label>
              <button type="submit" disabled={loading !== null}>
                一覧
              </button>
            </form>
            {nres && (
              <>
                <p>offset {nOffset}</p>
                <Rows items={rowsOf(nres.result)} />
                <div className="toolbar">
                  <button type="button" disabled={loading !== null || nOffset === 0} onClick={() => listNodes(nArgs, Math.max(0, nOffset - nLimit))}>
                    前へ
                  </button>
                  <button type="button" disabled={loading !== null || nNext === undefined} onClick={() => nNext !== undefined && listNodes(nArgs, nNext)}>
                    次へ
                  </button>
                </div>
                <Fields value={nres.result} skip={['nodes', 'results', 'items', 'next_offset']} />
              </>
            )}
          </section>

          <section className="panel" aria-label="カスタムノード検索">
            <form
              className="toolbar"
              onSubmit={(e) => {
                e.preventDefault();
                void read('search_custom_nodes', { action: 'search', query: sq }, setSres);
              }}
            >
              <label className="field">
                カスタムノード検索
                <input value={sq} onChange={(e) => setSq(e.target.value)} />
              </label>
              <button type="submit" disabled={loading !== null || sq.trim() === ''}>
                検索
              </button>
            </form>
            {sres !== undefined && (
              <>
                <Rows items={rowsOf(sres)} />
                <Fields value={sres} skip={['nodes', 'results', 'items']} />
              </>
            )}
          </section>
        </>
      )}

      {tab === 'billing' && (
        <section className="panel" aria-label="Modal請求">
          <div className="toolbar">
            <button type="button" disabled={loading !== null} onClick={() => void read('get_modal_billing', {}, setBilling)}>
              取得
            </button>
          </div>
          <h3>現在の請求サイクル（UTC・ワークスペース・USD）</h3>
          {billing !== undefined ? <Fields value={billing} /> : <p>「取得」で請求情報を表示します。</p>}
        </section>
      )}

      {ops.length > 0 && (
        <section className="panel" aria-label="操作の状態" aria-live="polite">
          <h3>操作</h3>
          <ul>
            {ops.map((op) => (
              <li key={op.id}>
                <strong>{op.tool}</strong> <span>{PHASE_LABEL[op.phase]}</span> <code>{op.id}</code>
                {op.error && <div role="alert">{op.error}</div>}
                {(op.phase === 'failed' || op.phase === 'unknown') && isObj(op.result) && op.result.error != null &&
                  <div role="alert">{show(op.result.error)}</div>}
                {op.phase === 'error' && op.id !== 'initial' && (
                  <button type="button" disabled={mutating} onClick={() => retry(op)}>
                    {op.accepted ? '状態確認を再試行' : '同じ request_id で再試行'}
                  </button>
                )}
                <details>
                  <summary>引数と応答</summary>
                  <pre>{JSON.stringify({ args: op.args, result: op.result }, null, 2)}</pre>
                </details>
              </li>
            ))}
          </ul>
        </section>
      )}

      {confirm && (
        <ConfirmDialog
          c={confirm}
          disabled={mutating}
          onCancel={() => setConfirm(null)}
          onOk={() => {
            const c = confirm;
            setConfirm(null);
            const previous = ops.find(op => op.id === c.args.request_id);
            if (previous) retry(previous);
            else submit(c.tool, c.args);
          }}
        />
      )}
    </div>
  );
}

import { useEffect, useRef, useState, type ReactNode } from 'react';
import { Tabs, TabsList, TabsTab } from '@ui-sdk/react/tabs';
import { call, callRaw, payload, type Result } from './host';
import { Facts, bytes, errorText } from './facts';

type Obj = Record<string, unknown>;
type Phase = 'submitting' | 'running' | 'done' | 'failed' | 'unknown' | 'error';
type OpRef = { id: string; tool: string; args: Obj };
type Op = OpRef & { phase: Phase; accepted: boolean; result?: unknown; error?: string };
type Confirm = { title: string; tool: string; args: Obj; body: ReactNode };
type Entry = { name: string; path?: string; size?: number };
type Tab = 'models' | 'env' | 'nodes' | 'billing';
type Listed = { args: Obj; result: unknown; categories: string[]; models: Entry[] };
type NodeRow = { id: string; name: string; sub?: string; desc?: string; version?: string };

const MODEL_TOOLS = ['list_models', 'inspect_model', 'remove_model', 'restore_model', 'add_model'];
const ENV_TOOLS = ['get_split_status', 'prepare_environment', 'change_node', 'apply_environment', 'discard_environment'];
const NODE_TOOLS = ['list_nodes', 'search_custom_nodes'];
const ENV_WRITES = new Set(ENV_TOOLS.slice(1));
const WRITES = new Set(['inspect_model', 'remove_model', 'restore_model', 'add_model', ...ENV_WRITES]);
const SHA256 = /^[0-9a-f]{64}$/i;
const POLL_MS = 2000;
const PAGE = 50;

const PHASE_LABEL: Record<Phase, string> = {
  submitting: '送信中', running: '実行中', done: '完了', failed: '失敗',
  unknown: '結果不明。対象のモデルまたは環境の状態を確認してください。', error: 'エラー',
};
const PHASE_TONE: Record<Phase, string> = { submitting: 'run', running: 'run', done: 'ok', failed: 'bad', unknown: 'wait', error: 'bad' };
const OP_LABEL: Record<string, string> = {
  inspect_model: 'モデルの検査', remove_model: 'モデルの退避', restore_model: 'モデルの復元', add_model: 'モデルの追加',
  prepare_environment: '候補環境の準備', change_node: 'カスタムノードの変更', apply_environment: '候補環境の適用',
  discard_environment: '候補環境の破棄', get_admin_operation: '操作の状態確認',
};
const OP_VERB: Record<string, string> = {
  remove_model: '退避する', restore_model: '復元する', add_model: '追加する', prepare_environment: '準備する',
  change_node: '変更する', apply_environment: '検証して適用する', discard_environment: '破棄する',
};
const CANDIDATE_LABEL: Record<string, string> = { creating: '作成中', editing: '編集中', validating: 'GPUで検証中', failed: '失敗' };

const isObj = (v: unknown): v is Obj => typeof v === 'object' && v !== null && !Array.isArray(v);
const str = (v: unknown) => (typeof v === 'string' && v !== '' ? v : undefined);
const num = (v: unknown) => (typeof v === 'number' && Number.isFinite(v) ? v : undefined);
const show = (v: unknown) => (v === undefined || v === null ? '—' : typeof v === 'object' ? JSON.stringify(v) : String(v));
const target = (a: Obj) => str(a.path) ?? str(a.node) ?? (str(a.repo) && `${a.repo}/${a.file}`) ?? str(a.removal_id) ?? str(a.candidate);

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

/** Installed nodes and registry packs share one compact row shape. */
function nodeRows(r: unknown): NodeRow[] {
  const list = Array.isArray(r) ? r : isObj(r) ? [r.nodes, r.results, r.items].find(Array.isArray) ?? [] : [];
  return list.map((it) => {
    const o = isObj(it) ? it : {};
    const id = typeof it === 'string' ? it : str(o.id) ?? str(o.name) ?? show(it);
    const name = str(o.display_name) ?? str(o.name) ?? id;
    return { id, name, sub: str(o.category), desc: str(o.description), version: str(o.version) ?? str(o.latest_version) };
  });
}

function ConfirmDialog({ c, disabled, onCancel, onOk }: { c: Confirm; disabled: boolean; onCancel: () => void; onOk: () => void }) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const d = ref.current;
    if (d && !d.open) d.showModal();
  }, []);
  return (
    <dialog ref={ref} aria-labelledby="admin-confirm-title" onCancel={(e) => { e.preventDefault(); onCancel(); }}>
      <h2 id="admin-confirm-title">{c.title}</h2>
      {c.body}
      <details>
        <summary>送信内容</summary>
        <pre>{JSON.stringify({ tool: c.tool, arguments: c.args }, null, 2)}</pre>
      </details>
      <div className="toolbar">
        <button type="button" onClick={onCancel} autoFocus>キャンセル</button>
        <button type="button" data-variant="primary" onClick={onOk} disabled={disabled}>{OP_VERB[c.tool] ?? '実行する'}</button>
      </div>
    </dialog>
  );
}

function Empty({ text, label, disabled, onClick }: { text: string; label: string; disabled: boolean; onClick: () => void }) {
  return (
    <div className="empty">
      <p>{text}</p>
      <button type="button" data-variant="primary" disabled={disabled} onClick={onClick}>{label}</button>
    </div>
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
  const listed = (a: Obj, r: unknown, prev?: Listed | null): Listed => {
    const o = isObj(r) ? r : {};
    const categories = Array.isArray(o.categories) ? o.categories.map((c) => (typeof c === 'string' ? c : isObj(c) ? str(c.name) ?? show(c) : show(c))) : [];
    const models = toEntries(o.entries ?? o.models, str(a.category));
    return num(a.offset) && prev
      ? { args: a, result: r, categories: [...prev.categories, ...categories], models: [...prev.models, ...models] }
      : { args: a, result: r, categories, models };
  };
  const [mq, setMq] = useState(() => ({
    source: tool === 'list_models' && args.source === 'runtime' ? 'runtime' : 'storage',
    query: tool === 'list_models' ? str(args.query) ?? '' : '',
  }));
  const [mres, setMres] = useState<Listed | null>(tool === 'list_models' && initial !== undefined ? listed(args, initial) : null);
  const [allCategories, setAllCategories] = useState<string[]>([]);
  // A list opened from chat reloads with the same filters after add/restore/remove.
  const listBase = useRef<Obj | undefined>(tool === 'list_models' && initial !== undefined
    ? Object.fromEntries(Object.entries(args).filter(([k]) => k !== 'offset' && k !== 'limit')) : undefined);
  const [inspected, setInspected] = useState<Record<string, string>>({});
  const [removed, setRemoved] = useState<{ path: string; removal_id: string }[]>([]);
  const [removalId, setRemovalId] = useState(tool === 'restore_model' ? str(args.removal_id) ?? '' : '');
  const [add, setAdd] = useState({ repo: '', file: '', category: '', revision: '', sha256: '' });

  // 環境
  const [split, setSplit] = useState<unknown>(tool === 'get_split_status' ? initial : undefined);
  const [nc, setNc] = useState<{ action: 'install' | 'update'; node: string; version: string }>({ action: 'install', node: '', version: '' });

  // ノード・請求
  const [nq, setNq] = useState(tool === 'list_nodes' ? str(args.query) ?? '' : '');
  const [nres, setNres] = useState<{ args: Obj; rows: NodeRow[]; next?: number } | null>(
    tool === 'list_nodes' && initial !== undefined ? { args, rows: nodeRows(initial), next: isObj(initial) ? num(initial.next_offset) : undefined } : null);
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
      if (reads.current.get(name) === token) setReadErr(errorText(e));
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
    const path = str(op.args.path);
    // A rejected removal usually means the file changed, so its SHA256 must be checked again.
    if (op.tool === 'remove_model' && path && p !== 'done') setInspected(({ [path]: _, ...rest }) => rest);
    if (p !== 'done') return;
    if (['add_model', 'restore_model', 'remove_model'].includes(op.tool) && listBase.current) listModels(listBase.current);
    if (op.tool === 'inspect_model') {
      const version = field(r, 'version');
      if (path && version) setInspected((cur) => ({ ...cur, [path]: version }));
    }
    if (op.tool === 'remove_model' && path) {
      setInspected(({ [path]: _, ...rest }) => rest);
      const rid = field(r, 'removal_id');
      if (rid) {
        setRemovalId((current) => current || rid);
        setRemoved((list) => [{ path, removal_id: rid }, ...list]);
      }
    }
    if (op.tool === 'restore_model') setRemoved((list) => list.filter((x) => x.removal_id !== op.args.removal_id));
  }

  async function track(op: OpRef) {
    for (;;) {
      await new Promise((resolve) => setTimeout(resolve, POLL_MS));
      if (!alive.current) return;
      let r: unknown;
      try {
        r = operationResult(await callRaw('get_admin_operation', { request_id: op.id }), op.id);
      } catch (e) {
        patch(op.id, { phase: 'error', error: errorText(e) });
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
      patch(op.id, { phase: 'error', error: errorText(e) });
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
        upsert({ ...op, phase: 'error', accepted: !hasWriteArgs || hasReceipt, result: data, error: errorText(e) });
      }
    }
    return () => {
      alive.current = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- 初回応答の表示のみ。再実行しない。
  }, []);

  // --- モデル一覧 ---
  const listModels = (base: Obj, offset = 0) => {
    const { offset: _, limit: __, ...kept } = base;
    listBase.current = kept;
    const a: Obj = { ...kept, limit: PAGE, offset };
    void read('list_models', a, (r) => {
      setMres((prev) => listed(a, r, prev));
      if (!str(a.category) && !str(a.query) && !offset && isObj(r) && Array.isArray(r.categories)) setAllCategories(listed(a, r).categories);
    });
  };
  // 保存済みのカテゴリは配信用CPUから読むだけなので、タブを開いたときに取得する。
  useEffect(() => {
    if (tab === 'models' && !mres) listModels({ source: 'storage' });
    // eslint-disable-next-line react-hooks/exhaustive-deps -- タブを初めて開いたときだけ。
  }, [tab]);
  const mArgs = mres?.args ?? {};
  const mr = isObj(mres?.result) ? mres.result : {};
  const mNext = num(mr.next_offset);
  const modelSource = str(mr.source) ?? str(mArgs.source) ?? mq.source;
  const isStorage = modelSource === 'storage';
  const category = str(mArgs.category);
  const opFor = (t: string, path?: string) => ops.find((o) => o.tool === t && o.args.path === path);

  // --- 環境 ---
  const so = isObj(split) ? split : null;
  const active = so?.active;
  const candidate = isObj(so?.candidate) ? str(so.candidate.version) : str(so?.candidate);
  const envBusy = Boolean(so?.busy);
  const candidateStatus = isObj(so?.candidate) ? str(so.candidate.status) : undefined;
  const editable = !!candidate && candidateStatus === 'editing';
  const discardable = editable || (!!candidate && candidateStatus === 'failed');
  const envLocked = mutating || envBusy || loading !== null;
  const lockReason = envBusy ? '環境が処理中です。' : mutating ? 'ほかの操作が進行中です。' : '';
  const candidateBlock = <dl className="facts"><dt>候補の版</dt><dd><code>{show(candidate)}</code></dd></dl>;

  // --- ノード ---
  const listNodes = (base: Obj, offset = 0) => {
    const a = { ...base, limit: PAGE, offset };
    void read('list_nodes', a, (r) => setNres((prev) => {
      const rows = nodeRows(r);
      return { args: a, rows: offset && prev ? [...prev.rows, ...rows] : rows, next: isObj(r) ? num(r.next_offset) : undefined };
    }));
  };

  const addValid =
    add.repo.trim() !== '' && add.file.trim() !== '' && add.category.trim() !== '' && (add.sha256 === '' || SHA256.test(add.sha256.trim()));

  return (
    <div className="management">
      <Tabs value={tab} onValueChange={(v) => { if (v) setTab(v as Tab); }}>
        <TabsList aria-label="管理メニュー">
          <TabsTab value="models">モデル</TabsTab>
          <TabsTab value="env">環境</TabsTab>
          <TabsTab value="nodes">ノード</TabsTab>
          <TabsTab value="billing">請求</TabsTab>
        </TabsList>
      </Tabs>
      {loading && <p className="muted" aria-live="polite">読み込み中…</p>}
      {readErr && <p role="alert" className="msg" data-tone="error">{readErr}</p>}

      {tab === 'models' && (
        <>
          {removed.map((x) => (
            <div key={x.removal_id} className="msg" data-tone="ok">
              退避しました: <code>{x.path}</code>
              <button type="button" disabled={mutating} onClick={() => ask('モデルを元に戻す', 'restore_model', { removal_id: x.removal_id },
                <p><code>{x.path}</code> を退避前の場所に戻します。</p>)}>元に戻す…</button>
            </div>
          ))}
          <section className="panel" aria-label="モデル一覧">
            <div className="toolbar">
              <div className="segmented" role="group" aria-label="一覧の取得元">
                {([['storage', '保存済み'], ['runtime', 'ComfyUIが認識']] as const).map(([s, label]) => (
                  <button key={s} type="button" aria-pressed={mq.source === s} disabled={loading !== null}
                    onClick={() => { setMq({ source: s, query: '' }); listModels({ source: s }); }}>{label}</button>
                ))}
              </div>
              <form className="toolbar" onSubmit={(e) => {
                e.preventDefault();
                listModels({ source: mq.source, ...(category ? { category } : {}), ...(mq.query.trim() ? { query: mq.query.trim() } : {}) });
              }}>
                <input type="search" aria-label="モデルを検索" placeholder={category ? `${category} 内のモデル名で検索` : 'カテゴリ名で検索（モデル名はカテゴリを選んでから）'}
                  value={mq.query} onChange={(e) => setMq({ ...mq, query: e.target.value })} />
                <button type="submit" disabled={loading !== null}>検索</button>
              </form>
            </div>
            {mres && (
              <>
                <nav className="crumbs" aria-label="カテゴリ">
                  <button type="button" disabled={!category || loading !== null} onClick={() => { setMq({ ...mq, query: '' }); listModels({ source: modelSource }); }}>すべてのカテゴリ</button>
                  {category && <><span>›</span><button type="button" disabled>{category}</button></>}
                  {str(mArgs.query) && <span className="muted">「{str(mArgs.query)}」の検索結果</span>}
                </nav>
                {!isStorage && mArgs.source !== 'runtime' && <p className="msg" data-tone="warn">保存済みモデルの一覧を取得できなかったため、ComfyUIが認識している一覧を表示しています。</p>}
                {mres.categories.length > 0 && (
                  <div className="chips">
                    {mres.categories.map((c) => (
                      <button key={c} type="button" disabled={loading !== null}
                        onClick={() => { setMq({ ...mq, query: '' }); listModels({ source: modelSource, category: c }); }}>{c}</button>
                    ))}
                  </div>
                )}
                {mres.models.length > 0 && (
                  <table>
                    <thead><tr><th scope="col">モデル</th><th scope="col">サイズ</th><th scope="col">操作</th></tr></thead>
                    <tbody>
                      {mres.models.map((m, i) => {
                        const version = m.path ? inspected[m.path] : undefined;
                        const check = opFor('inspect_model', m.path);
                        const removing = opFor('remove_model', m.path);
                        return (
                          <tr key={`${m.path ?? m.name}-${i}`}>
                            <td>{m.name}{m.path && m.path !== m.name && <div className="muted small"><code>{m.path}</code></div>}</td>
                            <td>{m.size !== undefined ? bytes(m.size) : '—'}</td>
                            <td>
                              {isStorage && m.path && (
                                removing && (removing.phase === 'submitting' || removing.phase === 'running') ? <span className="muted">退避中…</span>
                                : removing?.phase === 'done' && removed.some((x) => x.path === m.path) ? <span className="muted">退避済み</span>
                                : check?.phase === 'submitting' || check?.phase === 'running' ? <span className="muted">検査中…</span>
                                : version ? (
                                  <span className="row-actions">
                                    <code title={version}>SHA256 {version.slice(0, 8)}…</code>
                                    <button type="button" data-variant="danger" disabled={!SHA256.test(version) || mutating}
                                      onClick={() => ask('モデルを退避', 'remove_model', { path: m.path, version },
                                        <>
                                          <p>このモデルを保存場所から退避します。退避後に表示される「元に戻す」で復元できます。</p>
                                          <dl className="facts"><dt>パス</dt><dd><code>{m.path}</code></dd><dt>SHA256</dt><dd><code>{version}</code></dd></dl>
                                        </>)}>退避…</button>
                                  </span>
                                ) : (
                                  <button type="button" disabled={mutating} title="退避の前に、ファイルの内容（SHA256）を確認します"
                                    onClick={() => submit('inspect_model', { path: m.path })}>{check && check.phase !== 'done' ? '再検査' : '検査'}</button>
                                )
                              )}
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                )}
                {mres.categories.length === 0 && mres.models.length === 0 && <p className="empty">該当するモデルはありません。</p>}
                {mNext !== undefined && <button type="button" className="more" disabled={loading !== null} onClick={() => listModels(mArgs, mNext)}>さらに表示</button>}
              </>
            )}
          </section>

          <section className="panel" aria-label="モデルの追加">
            <h3>Hugging Face からモデルを追加</h3>
            <form className="form-grid" onSubmit={(e) => {
              e.preventDefault();
              const a: Obj = { repo: add.repo.trim(), file: add.file.trim(), category: add.category.trim() };
              if (add.revision.trim()) a.revision = add.revision.trim();
              if (add.sha256.trim()) a.sha256 = add.sha256.trim().toLowerCase();
              ask('モデルを追加', 'add_model', a, <Facts value={a} labels={{ repo: 'リポジトリ', file: 'ファイル', category: 'カテゴリ', revision: 'リビジョン' }} />);
            }}>
              <label className="field">リポジトリ<input required placeholder="owner/name" value={add.repo} onChange={(e) => setAdd({ ...add, repo: e.target.value })} /></label>
              <label className="field">ファイル<input required placeholder="path/in/repo.safetensors" value={add.file} onChange={(e) => setAdd({ ...add, file: e.target.value })} /></label>
              <label className="field">保存先カテゴリ<input required list="admin-categories" placeholder="checkpoints など" value={add.category} onChange={(e) => setAdd({ ...add, category: e.target.value })} /></label>
              <datalist id="admin-categories">{allCategories.map((c) => <option key={c} value={c} />)}</datalist>
              <details className="field">
                <summary>詳細設定（リビジョン・SHA256）</summary>
                <label className="field">リビジョン<input placeholder="main" value={add.revision} onChange={(e) => setAdd({ ...add, revision: e.target.value })} /></label>
                <label className="field">SHA256（分かる場合）<input value={add.sha256} onChange={(e) => setAdd({ ...add, sha256: e.target.value })} /></label>
                {add.sha256 !== '' && !SHA256.test(add.sha256.trim()) && <p className="msg" data-tone="error" role="alert">SHA256 は64桁の16進数で入力してください。</p>}
              </details>
              <div><button type="submit" data-variant="primary" disabled={!addValid || mutating}>追加…</button></div>
            </form>
          </section>

          <details className="panel">
            <summary>退避したモデルを退避IDで復元</summary>
            <div className="toolbar">
              <label className="field">退避ID（removal_id）<input value={removalId} onChange={(e) => setRemovalId(e.target.value)} /></label>
              <button type="button" disabled={removalId.trim() === '' || mutating}
                onClick={() => ask('モデルを復元', 'restore_model', { removal_id: removalId.trim() }, <p>退避ID <code>{removalId.trim()}</code> のモデルを元の場所に戻します。</p>)}>復元…</button>
            </div>
          </details>
        </>
      )}

      {tab === 'env' && (
        <section className="panel" aria-label="分離構成の環境">
          {so ? (
            <>
              <div className="toolbar">
                <h3>現在の環境</h3>
                <button type="button" disabled={loading !== null || mutating} onClick={() => void read('get_split_status', {}, setSplit)}>再読み込み</button>
              </div>
              <dl className="facts">
                <dt>稼働中の版</dt><dd><code>{show(active)}</code></dd>
                <dt>候補の版</dt><dd>{candidate || candidateStatus ? <>{candidate && <code>{candidate}</code>} <span className="status-chip">{CANDIDATE_LABEL[candidateStatus ?? ''] ?? candidateStatus ?? '—'}</span></> : 'なし'}</dd>
                <dt>処理</dt><dd>{envBusy ? '処理中' : '待機中'}</dd>
              </dl>
              <Facts value={so} skip={['active', 'candidate', 'busy']} />

              <ol className="steps">
                <li>
                  <h4>候補環境を準備</h4>
                  <p className="muted">稼働中の環境を複製して、変更用の候補を作ります。</p>
                  <button type="button" disabled={envLocked || active === undefined || active === null || (!!candidateStatus && candidateStatus !== 'editing')}
                    onClick={() => ask('候補環境を準備', 'prepare_environment', { active }, <dl className="facts"><dt>元にする版</dt><dd><code>{show(active)}</code></dd></dl>)}>準備…</button>
                  <span className="muted small">{lockReason || (candidateStatus === 'failed' ? '失敗した候補があります。先に下の「破棄…」で破棄してください。'
                    : candidateStatus === 'creating' ? '候補を作成中です。完了してから操作してください。'
                    : candidateStatus === 'validating' ? '候補をGPUで検証中です。完了してから操作してください。'
                    : candidateStatus && candidateStatus !== 'editing' ? '候補が操作できる状態ではありません。「再読み込み」で状態を確認してください。'
                    : candidate ? '候補がすでにあります。準備しても今の候補をそのまま使います。' : '')}</span>
                </li>
                <li>
                  <h4>カスタムノードを追加・更新</h4>
                  <div className="toolbar">
                    <div className="segmented" role="group" aria-label="操作">
                      <button type="button" aria-pressed={nc.action === 'install'} onClick={() => setNc({ ...nc, action: 'install' })}>追加</button>
                      <button type="button" aria-pressed={nc.action === 'update'} onClick={() => setNc({ ...nc, action: 'update' })}>更新</button>
                    </div>
                    <label className="field">ノードパックID<input placeholder="comfyui-impact-pack など" value={nc.node} onChange={(e) => setNc({ ...nc, node: e.target.value })} /></label>
                    {nc.action === 'install' && <label className="field">バージョン（省略で最新）<input value={nc.version} onChange={(e) => setNc({ ...nc, version: e.target.value })} /></label>}
                    <button type="button" disabled={envLocked || !editable || nc.node.trim() === ''}
                      onClick={() => {
                        const a: Obj = { candidate, action: nc.action, node: nc.node.trim() };
                        if (nc.action === 'install' && nc.version.trim()) a.version = nc.version.trim();
                        ask('カスタムノードを変更', 'change_node', a, <>{candidateBlock}<Facts value={{ action: a.action === 'install' ? '追加' : '更新', node: a.node, version: a.version }} labels={{ action: '操作', node: 'ノードパック', version: 'バージョン' }} /></>);
                      }}>変更…</button>
                  </div>
                  <span className="muted small">{lockReason || (!candidate ? '先に候補環境を準備してください。' : !editable ? '候補が編集できる状態ではありません。' : 'ノードパックIDは「ノード」タブの検索で確認できます。')}</span>
                </li>
                <li>
                  <h4>GPUで検証して適用、または破棄</h4>
                  <p className="muted">検証に成功すると稼働中の環境が切り替わります。</p>
                  <div className="toolbar">
                    <button type="button" data-variant="primary" disabled={envLocked || !editable}
                      onClick={() => ask('候補環境を適用', 'apply_environment', { candidate }, <>{candidateBlock}<p>この版をGPUで検証します。検証に成功すると稼働中の環境を切り替えます。</p></>)}>検証して適用…</button>
                    <button type="button" data-variant="danger" disabled={envLocked || !discardable}
                      onClick={() => ask('候補環境を破棄', 'discard_environment', { candidate }, <>{candidateBlock}<p>候補での変更はすべて失われます。</p></>)}>破棄…</button>
                  </div>
                  <span className="muted small">{lockReason || (!candidate ? '候補がありません。' : '')}</span>
                </li>
              </ol>
            </>
          ) : (
            <Empty text="ComfyUIの稼働中の版と候補環境を表示します。CPUが停止中なら起動します。" label="状態を読み込む"
              disabled={loading !== null || mutating} onClick={() => void read('get_split_status', {}, setSplit)} />
          )}
        </section>
      )}

      {tab === 'nodes' && (
        <>
          <section className="panel" aria-label="導入済みノード">
            <h3>導入済みのノード</h3>
            <form className="toolbar" onSubmit={(e) => { e.preventDefault(); listNodes({ query: nq }); }}>
              <input type="search" aria-label="導入済みノードを検索" placeholder="ノード名・カテゴリで検索" value={nq} onChange={(e) => setNq(e.target.value)} />
              <button type="submit" disabled={loading !== null}>{nres ? '検索' : '一覧を表示'}</button>
            </form>
            {nres && (
              <>
                {nres.rows.length ? (
                  <ul className="rows">{nres.rows.map((r) => <li key={r.id}><strong>{r.name}</strong>{r.name !== r.id && <> <code>{r.id}</code></>}{r.sub && <span className="muted"> {r.sub}</span>}</li>)}</ul>
                ) : <p className="empty">該当するノードはありません。</p>}
                {nres.next !== undefined && <button type="button" className="more" disabled={loading !== null} onClick={() => listNodes(nres.args, nres.next)}>さらに表示</button>}
              </>
            )}
          </section>

          <section className="panel" aria-label="カスタムノード検索">
            <h3>Comfy Registry でノードパックを探す</h3>
            <form className="toolbar" onSubmit={(e) => { e.preventDefault(); void read('search_custom_nodes', { action: 'search', query: sq }, setSres); }}>
              <input type="search" aria-label="ノードパックを検索" placeholder="キーワード" value={sq} onChange={(e) => setSq(e.target.value)} />
              <button type="submit" disabled={loading !== null || sq.trim() === ''}>検索</button>
            </form>
            {sres !== undefined && (
              nodeRows(sres).length ? (
                <ul className="rows">
                  {nodeRows(sres).map((r) => (
                    <li key={r.id}>
                      <strong>{r.name}</strong>{r.version && <span className="muted"> v{r.version}</span>} <code>{r.id}</code>
                      {r.desc && <div className="muted small">{r.desc}</div>}
                      <button type="button" onClick={() => { setNc({ action: 'install', node: r.id, version: '' }); setTab('env'); }}>候補環境に追加…</button>
                    </li>
                  ))}
                </ul>
              ) : <p className="empty">該当するノードパックはありません。</p>
            )}
          </section>
        </>
      )}

      {tab === 'billing' && (
        <section className="panel" aria-label="Modal請求">
          <h3>現在の請求サイクル（UTC・ワークスペース全体・USD）</h3>
          {billing !== undefined ? (
            <>
              <Facts value={billing} />
              <button type="button" disabled={loading !== null} onClick={() => void read('get_modal_billing', {}, setBilling)}>再読み込み</button>
            </>
          ) : <Empty text="Modalの請求額を表示します。" label="請求を読み込む" disabled={loading !== null} onClick={() => void read('get_modal_billing', {}, setBilling)} />}
        </section>
      )}

      {ops.length > 0 && (
        <section className="panel" aria-label="操作の状態" aria-live="polite">
          <h3>操作の履歴</h3>
          <ul className="rows">
            {ops.map((op) => (
              <li key={op.id}>
                <span className="status-chip" data-tone={PHASE_TONE[op.phase]}>{PHASE_LABEL[op.phase]}</span>{' '}
                <strong>{OP_LABEL[op.tool] ?? op.tool}</strong>
                {target(op.args) && <> <code>{target(op.args)}</code></>}
                {op.error && <div className="msg" data-tone="error" role="alert">{op.error}</div>}
                {(op.phase === 'failed' || op.phase === 'unknown') && isObj(op.result) && op.result.error != null &&
                  <div className="msg" data-tone="error" role="alert">{show(op.result.error)}</div>}
                {op.phase === 'error' && op.id !== 'initial' && (
                  <button type="button" disabled={mutating} onClick={() => retry(op)}>
                    {op.accepted ? '状態確認をやり直す' : '同じ内容で再送'}
                  </button>
                )}
                <details>
                  <summary>詳細（request_id・引数・応答）</summary>
                  <pre>{JSON.stringify({ request_id: op.id, tool: op.tool, args: op.args, result: op.result }, null, 2)}</pre>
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

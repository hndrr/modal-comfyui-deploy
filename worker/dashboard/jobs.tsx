import {useEffect, useId, useRef, useState, type KeyboardEvent, type RefObject} from "react";
import {Progress, ProgressIndicator, ProgressLabel, ProgressTrack} from "@ui-sdk/react/progress";
import {
  AlertDialog, AlertDialogBackdrop, AlertDialogClose, AlertDialogContent, AlertDialogDescription, AlertDialogTitle,
} from "@ui-sdk/react/alert-dialog";
import "./jobs.css";

// One row of read_split_dashboard_jobs: job_progress.snapshot + number + progress.node_type.
export type JobStatus = "queued" | "dispatching" | "running" | "completed" | "cancelled" | "not_found" | "unknown" | "failed";
export type JobPhase =
  | "queued" | "dispatching" | "waiting_for_gpu" | "initializing" | "executing" | "saving" | "finished" | "unknown";
export type Job = {
  prompt_id: string;
  number?: number | null;
  status: JobStatus;
  phase: JobPhase;
  gpu?: string | null;
  gpu_reason?: string | null;
  cancel_requested?: boolean;
  progress?: {node: string; value?: number; max?: number; unit?: "percent"; node_type?: string} | null;
  elapsed_seconds?: number | null;
  execution_seconds?: number | null;
  worker_seconds?: number | null;
  error?: {node_id?: string; node_type?: string; exception_type?: string; exception_message?: string} | null;
  title?: string;
};
export type JobsData = {jobs: Job[]; gpu: {containers: number | null; phase?: string; checked_at?: number | null}};
export type JobsProps = {
  data: JobsData;
  receivedAt: number;
  initialId?: string;
  onOutputs: (id: string) => void;
  onEdit: (id: string) => void;
  call: (name: string, args: Record<string, unknown>) => Promise<unknown>;
  refresh: () => void;
};

const TERMINAL = new Set<string>(["completed", "failed", "cancelled","not_found"]);
export const STATUS_LABEL: Record<string, string> = {
  unknown: "状態不明", not_found: "保存期間終了・不明", queued: "待機", dispatching: "割り当て中", running: "実行中", completed: "完了", failed: "失敗", cancelled: "中止",
};
export const PHASE_LABEL: Record<string, string> = {
  queued: "キュー待ち", dispatching: "割り当て", waiting_for_gpu: "GPU確保待ち", initializing: "初期化",
  executing: "実行", saving: "保存", finished: "終了", unknown: "状態不明",
};
const GPU_PHASE: Record<string, string> = {
  stopped: "停止中", starting: "起動中", active: "稼働中", stopping: "停止処理中",
  maintenance: "メンテナンス中", legacy: "旧方式で稼働", unknown: "状態を確認できません",
};
const STEPS: JobPhase[] = ["queued", "dispatching", "waiting_for_gpu", "initializing", "executing", "saving"];

export function duration(seconds: number | null | undefined) {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return "—";
  const s = Math.floor(seconds);
  if (s < 60) return `${s}秒`;
  if (s < 3600) return `${Math.floor(s / 60)}分${String(s % 60).padStart(2, "0")}秒`;
  return `${Math.floor(s / 3600)}時間${String(Math.floor(s / 60) % 60).padStart(2, "0")}分`;
}

// A bar is shown only for a running node that reported value/max.
export function determinate(job: Job) {
  const p = job.progress;
  if (job.status !== "running" || job.phase !== "executing" || !p) return null;
  const {value, max} = p;
  if (typeof value !== "number" || typeof max !== "number" || !Number.isFinite(value) || !Number.isFinite(max) ||
      max <= 0 || value < 0 || value > max) return null;
  return {value, max, percent: p.unit === "percent" && max === 100};
}

function nodeLabel(p: NonNullable<Job["progress"]>) {
  return p.node_type ? `${p.node_type}（#${p.node}）` : `#${p.node}`;
}

export function tone(job: Job) {
  if (job.status === "failed") return "bad";
  if (job.status === "cancelled") return "off";
  if (job.status === "completed") return "ok";
  if (job.phase === "waiting_for_gpu") return "wait";
  if (job.phase === "queued" || job.phase === "dispatching") return "queue";
  return "run";
}

function rowState(job: Job) {
  if (TERMINAL.has(job.status)) return STATUS_LABEL[job.status] ?? job.status;
  const phase = PHASE_LABEL[job.phase] ?? job.phase;
  return job.cancel_requested ? `${phase}・中断要求済み` : phase;
}

export function Jobs({data, receivedAt, initialId, onOutputs, onEdit, call, refresh}: JobsProps) {
  const uid = useId();
  const rootRef = useRef<HTMLDivElement>(null);
  const listRef = useRef<HTMLDivElement>(null);
  const detailFocus = useRef<HTMLElement>(null);
  const listScroll = useRef(0);
  const lastPane = useRef<"list" | "detail">("list");
  const [selectedId, setSelectedId] = useState<string | undefined>(initialId);
  const [pane, setPane] = useState<"list" | "detail">(initialId ? "detail" : "list");
  const [narrow, setNarrow] = useState(false);
  const [now, setNow] = useState(() => Date.now());

  const active = data.jobs.filter(job => !TERMINAL.has(job.status));
  const finished = data.jobs.filter(job => TERMINAL.has(job.status));
  const ordered = [...active, ...finished];
  const effectiveId = selectedId ?? ordered[0]?.prompt_id;
  const selected = ordered.find(job => job.prompt_id === effectiveId);

  useEffect(() => {
    if (!initialId) return;
    setSelectedId(initialId);
    setPane("detail");
  }, [initialId]);

  useEffect(() => {
    const el = rootRef.current;
    if (!el) return;
    const observer = new ResizeObserver(() => setNarrow(el.clientWidth < 720));
    observer.observe(el);
    return () => observer.disconnect();
  }, []);

  // Advance elapsed time between polls only while an unfinished job exists.
  const hasActive = active.length > 0;
  useEffect(() => {
    if (!hasActive) return;
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [hasActive]);

  // Narrow layout: focus the detail on open; restore list scroll and the row on return.
  useEffect(() => {
    if (narrow && pane === "detail" && lastPane.current !== "detail") detailFocus.current?.focus();
    if (narrow && pane === "list" && lastPane.current === "detail") {
      const list = listRef.current;
      if (list) {
        list.scrollTop = listScroll.current;
        if (effectiveId) list.querySelector<HTMLElement>(`[data-id="${CSS.escape(effectiveId)}"]`)?.focus();
      }
    }
    lastPane.current = pane;
  }, [pane, narrow, effectiveId]);

  function elapsed(job: Job) {
    const base = job.elapsed_seconds;
    if (base == null || TERMINAL.has(job.status)) return base;
    return base + Math.max(0, (now - receivedAt) / 1000);
  }

  function open(id: string) {
    setSelectedId(id);
    if (!narrow) return;
    listScroll.current = listRef.current?.scrollTop ?? 0;
    setPane("detail");
  }

  function back() {
    setPane("list");
  }

  function onListKey(event: KeyboardEvent<HTMLDivElement>) {
    const focusedId = (event.target as HTMLElement).closest<HTMLElement>("[data-id]")?.dataset.id;
    const index = ordered.findIndex(job => job.prompt_id === focusedId);
    let next: number;
    if (event.key === "ArrowDown") next = Math.min(ordered.length - 1, index + 1);
    else if (event.key === "ArrowUp") next = Math.max(0, index - 1);
    else if (event.key === "Home") next = 0;
    else if (event.key === "End") next = ordered.length - 1;
    else if ((event.key === "Enter" || event.key === " ") && focusedId) {
      event.preventDefault();
      open(focusedId);
      return;
    } else return;
    event.preventDefault();
    const id = ordered[next]?.prompt_id;
    if (!id) return;
    setSelectedId(id);
    listRef.current?.querySelector<HTMLElement>(`[data-id="${CSS.escape(id)}"]`)?.focus();
  }

  function group(key: string, title: string, jobs: Job[]) {
    if (!jobs.length) return null;
    const headingId = `${uid}-${key}`;
    return (
      <div role="group" aria-labelledby={headingId} className="jobs-group">
        <div role="presentation" id={headingId} className="jobs-group-title">
          {title}<span className="jobs-count">{jobs.length}件</span>
        </div>
        {jobs.map(job => {
          const isSelected = job.prompt_id === effectiveId;
          const det = determinate(job);
          return (
            <div
              key={job.prompt_id}
              id={`${uid}-row-${job.prompt_id}`}
              role="option"
              aria-selected={isSelected}
              tabIndex={(selected ? isSelected : job === ordered[0]) ? 0 : -1}
              data-id={job.prompt_id}
              data-tone={tone(job)}
              className="jobs-row"
              onClick={() => open(job.prompt_id)}
            >
              <span className="jobs-row-num">{job.number != null ? `#${job.number}` : "番号なし"}</span>
              <span className="jobs-row-state">
                {rowState(job)}
                {det && <span className="jobs-row-step">{det.percent ? `${det.value}%` : `${det.value}/${det.max}`}</span>}
              </span>
              <span className="jobs-row-time">{duration(elapsed(job))}</span>
              <span className="jobs-row-id">{job.title ?? job.prompt_id.slice(0, 8)}</span>
              <span className="jobs-chip" data-kind={job.gpu === "CPU" ? "cpu" : job.gpu ? "gpu" : "none"}>
                {job.gpu ?? "未定"}
              </span>
            </div>
          );
        })}
      </div>
    );
  }

  const gpuPhase = data.gpu.phase ?? "unknown";

  return (
    <div className="jobs" ref={rootRef} data-narrow={narrow || undefined} data-pane={pane}>
      <header className="jobs-bar">
        <h2 className="jobs-title">ジョブ</h2>
        <p className="jobs-gpu" data-phase={gpuPhase}>
          <span className="jobs-gpu-count">
            {data.gpu.containers === null ? "GPU台数不明" : `GPUコンテナ ${data.gpu.containers}台`}
          </span>
          <span>{GPU_PHASE[gpuPhase] ?? gpuPhase}</span>
        </p>
        <button type="button" className="jobs-btn" onClick={refresh}>更新</button>
      </header>
      <div className="jobs-body">
        <section className="jobs-list" aria-label="ジョブ一覧">
          {ordered.length ? (
            <div
              ref={listRef}
              className="jobs-scroll"
              role="listbox"
              aria-label="ジョブ"
              aria-activedescendant={undefined}
              onKeyDown={onListKey}
            >
              {group("active", "実行中・待機", active)}
              {group("finished", "終了", finished)}
            </div>
          ) : (
            <p className="jobs-empty">追跡中のジョブはありません。ワークフローを実行すると、ここに表示されます。</p>
          )}
        </section>
        <section
          className="jobs-detail"
          aria-label="ジョブの詳細"
          onKeyDown={event => {
            if (narrow && event.key === "Escape" && !event.defaultPrevented) {
              event.preventDefault();
              back();
            }
          }}
        >
          {narrow && <button type="button" className="jobs-btn jobs-back" onClick={back}>一覧に戻る</button>}
          {selected ? (
            <Detail
              key={selected.prompt_id}
              job={selected}
              elapsed={elapsed(selected)}
              focusRef={detailFocus}
              call={call}
              refresh={refresh}
              onOutputs={onOutputs}
              onEdit={onEdit}
            />
          ) : (
            <p className="jobs-empty" tabIndex={-1} ref={detailFocus as RefObject<HTMLParagraphElement>}>
              {effectiveId
                ? "このジョブの状態はまだ届いていません。「更新」を押してください。"
                : "一覧からジョブを選んでください。"}
            </p>
          )}
        </section>
      </div>
    </div>
  );
}

type Diagnostics = {
  split_status?: string; phase?: string; allocation_wait_reason?: string | null; call_id?: string | null;
  modal_input_status?: string | null; logs_status?: string;
  logs: {timestamp?: string; source?: string; message: string}[];
};

// Validate the diagnostics reply once at this boundary.
function readDiagnostics(value: unknown): Diagnostics {
  const o = value && typeof value === "object" ? value as Record<string, unknown> : {};
  const text = (v: unknown) => typeof v === "string" ? v : undefined;
  const logs = Array.isArray(o.logs) ? o.logs.flatMap(entry => {
    const e = entry && typeof entry === "object" ? entry as Record<string, unknown> : null;
    return e && typeof e.message === "string"
      ? [{timestamp: text(e.timestamp), source: text(e.source), message: e.message}] : [];
  }) : [];
  return {
    split_status: text(o.split_status), phase: text(o.phase), allocation_wait_reason: text(o.allocation_wait_reason),
    call_id: text(o.call_id), modal_input_status: text(o.modal_input_status), logs_status: text(o.logs_status), logs,
  };
}

function message(error: unknown, fallback: string) {
  return error instanceof Error && error.message ? error.message : fallback;
}

function Detail({job, elapsed, focusRef, call, refresh, onOutputs, onEdit}: {
  job: Job; elapsed: number | null | undefined; focusRef: RefObject<HTMLElement | null>;
  call: JobsProps["call"]; refresh: () => void; onOutputs: (id: string) => void; onEdit: (id: string) => void;
}) {
  const ids = useId();
  const id = job.prompt_id;
  const terminal = TERMINAL.has(job.status);
  const det = determinate(job);
  const cancelButton = useRef<HTMLButtonElement>(null);
  const [cancelOpen, setCancelOpen] = useState(false);
  const [cancelStatus, setCancelStatus] = useState("");
  const cancelNote = cancelStatus === "cancel_requested" ? "中断を要求しました。実行中のノードが終わるまで処理が続くことがあります。"
    : cancelStatus === "cancelled" ? "ジョブを中止しました。"
    : cancelStatus && "中止の応答時のジョブ状態は「" + (STATUS_LABEL[cancelStatus] ?? "状態不明") + "」です。";
  const [cancelError, setCancelError] = useState("");
  const [source, setSource] = useState("");
  const [diag, setDiag] = useState<{state: "idle" | "loading" | "ready" | "error"; data?: Diagnostics; error?: string}>(
    {state: "idle"});
  const diagRun = useRef(0);

  const steps = STEPS.filter(step => step !== "waiting_for_gpu" || job.gpu !== "CPU");
  const current = steps.indexOf(job.phase);
  const canCancel = !terminal && job.status !== "unknown" && !job.cancel_requested && !cancelNote;

  async function confirmCancel() {
    setCancelError("");
    try {
      const result = await call("cancel_job", {prompt_id: id});
      const r = result && typeof result === "object" ? result as Record<string, unknown> : {};
      setCancelStatus(typeof r.status === "string" ? r.status : "unknown");
      refresh();
    } catch (error) {
      setCancelError(message(error, "中止できませんでした。状態を更新してから、もう一度お試しください。"));
      throw error;
    }
  }

  async function readLogs() {
    const run = ++diagRun.current;
    setDiag(previous => ({state: "loading", data: previous.data}));
    try {
      const result = await call("get_modal_job_diagnostics",
        {prompt_id: id, limit: 30, ...(source ? {source} : {})});
      if (run === diagRun.current) setDiag({state: "ready", data: readDiagnostics(result)});
    } catch (error) {
      if (run === diagRun.current)
        setDiag({state: "error", error: message(error, "診断情報を読み込めませんでした。")});
    }
  }

  let note: string | null = null;
  let noteTone = "line";
  if (!terminal) {
    if (job.phase === "waiting_for_gpu") {
      note = "GPUの割り当てを待っています。Modalから待機理由は取得できません。呼び出しの状態は診断で確認できます。";
      noteTone = "wait";
    } else if (job.phase === "queued") note = "先に受け付けたジョブの処理を待っています。";
    else if (job.phase === "dispatching") note = "実行先のCPUまたはGPUに割り当てています。";
    else if (job.phase === "initializing") note = "実行環境でComfyUIを初期化しています。";
    else if (job.phase === "saving") note = "出力ファイルを保存しています。";
    else if (job.phase === "executing" && !det)
      note = job.progress
        ? `ノード ${nodeLabel(job.progress)} を実行中です。このノードは進み具合を報告していません。`
        : "実行中です。";
    else if (job.phase === "unknown") note = "実行中ですが、現在の段階を特定できません。";
  } else if (job.status === "completed") {
    note = "完了しました。出力を確認できます。";
    noteTone = "ok";
  } else if (job.status === "cancelled") note = "中止されました。完了済みの出力は保持されています。";

  return (
    <article className="jobs-card" aria-labelledby={`${ids}-h`}>
      <header className="jobs-card-head">
        <h3 id={`${ids}-h`} tabIndex={-1} ref={focusRef as RefObject<HTMLHeadingElement>}>
          {job.title ?? (job.number != null ? `ジョブ #${job.number}` : "ジョブ")}
        </h3>
        <span className="jobs-status" data-tone={tone(job)}>{STATUS_LABEL[job.status] ?? job.status}</span>
      </header>
      <p className="jobs-id"><span className="jobs-muted">prompt_id</span> <code>{id}</code></p>

      {!terminal && (
        <ol className="jobs-steps" aria-label="進行段階">
          {steps.map((step, i) => (
            <li
              key={step}
              data-step={step}
              data-state={current < 0 ? "todo" : i < current ? "done" : i === current ? "current" : "todo"}
              aria-current={i === current ? "step" : undefined}
            >
              {PHASE_LABEL[step]}
            </li>
          ))}
        </ol>
      )}

      {det && job.progress && (
        <Progress
          className="jobs-progress"
          min={0}
          max={det.max}
          value={det.value}
          locale="ja-JP"
          getValueLabel={value => det.percent ? `${value}%` : `${det.max}単位中 ${value ?? 0}単位`}
        >
          <ProgressLabel className="jobs-progress-label">{det.percent ? "動画生成" : `ノード ${nodeLabel(job.progress)}`}</ProgressLabel>
          <span className="jobs-progress-value" aria-hidden="true">{det.percent ? `${det.value}%` : `${det.value} / ${det.max}`}</span>
          <ProgressTrack className="jobs-progress-track">
            <ProgressIndicator className="jobs-progress-indicator" style={{width: `${det.value / det.max * 100}%`}} />
          </ProgressTrack>
        </Progress>
      )}

      {note && <p className="jobs-note" data-tone={noteTone}>{note}</p>}

      {job.error && (
        <div className="jobs-error" role="group" aria-label="エラーの内容">
          <p className="jobs-error-head">
            {job.error.exception_type ?? "エラー"}
            {(job.error.node_type || job.error.node_id) &&
              <span>（{[job.error.node_type, job.error.node_id && `#${job.error.node_id}`].filter(Boolean).join(" ")}）</span>}
          </p>
          {job.error.exception_message && <p className="jobs-error-text">{job.error.exception_message}</p>}
        </div>
      )}

      <dl className="jobs-facts">
        <dt>状態</dt>
        <dd>{STATUS_LABEL[job.status] ?? job.status}{!terminal && job.cancel_requested ? "（中断要求済み）" : ""}</dd>
        <dt>実行先</dt>
        <dd>
          <span className="jobs-chip" data-kind={job.gpu === "CPU" ? "cpu" : job.gpu ? "gpu" : "none"}>{job.gpu ?? "未定"}</span>
          {job.gpu_reason && <span className="jobs-muted jobs-reason">{job.gpu_reason}</span>}
        </dd>
        <dt>{terminal ? "所要時間" : "経過時間"}</dt>
        <dd>{duration(elapsed)}</dd>
        <dt>実行時間</dt>
        <dd>{duration(job.execution_seconds)}</dd>
        {job.worker_seconds != null && <><dt>ワーカー時間</dt><dd>{duration(job.worker_seconds)}</dd></>}
      </dl>

      <div className="jobs-actions">
        <button type="button" className="jobs-btn" data-variant="primary" disabled={job.status !== "completed" && job.status !== "cancelled"}
          onClick={() => onOutputs(id)}>
          出力を開く
        </button>
        <button type="button" className="jobs-btn" onClick={() => onEdit(id)}>ワークフローを編集</button>
        {!terminal && (
          <button type="button" className="jobs-btn" data-variant="danger" ref={cancelButton} disabled={!canCancel}
            onClick={() => { setCancelError(""); setCancelOpen(true); }}>
            {job.cancel_requested || cancelStatus === "cancel_requested" ? "中断要求済み" : "中止…"}
          </button>
        )}
      </div>
      {cancelNote && <p className="jobs-note" role="status">{cancelNote}</p>}

      <AlertDialog
        open={cancelOpen}
        onOpenChange={open => setCancelOpen(open)}
        onOpenChangeComplete={open => { if (!open) cancelButton.current?.focus(); }}
        pendingAnnouncement="中止を要求しています"
      >
        <AlertDialogBackdrop className="jobs-dialog-backdrop" />
        <AlertDialogContent className="jobs-dialog">
          <AlertDialogTitle className="jobs-dialog-title">
            {job.number != null ? `ジョブ #${job.number}` : "このジョブ"}を中止しますか？
          </AlertDialogTitle>
          <AlertDialogDescription className="jobs-dialog-text">
            対象は <code>{id}</code> の1件だけです。実行中のノードが終わるまで処理が続くことがあります。完了済みの出力は残ります。
          </AlertDialogDescription>
          {cancelError && <p className="jobs-dialog-error" role="alert">{cancelError}</p>}
          <div className="jobs-dialog-actions">
            <AlertDialogClose className="jobs-btn" value="cancel">中止しない</AlertDialogClose>
            <AlertDialogClose className="jobs-btn" data-variant="danger-solid" value="confirm" action={confirmCancel}>
              中止する
            </AlertDialogClose>
          </div>
        </AlertDialogContent>
      </AlertDialog>

      <section className="jobs-diag" aria-labelledby={`${ids}-d`}>
        <h4 id={`${ids}-d`}>診断</h4>
        <div className="jobs-diag-controls">
          <label htmlFor={`${ids}-src`}>ログの種類</label>
          <select id={`${ids}-src`} className="jobs-select" value={source} onChange={e => setSource(e.target.value)}>
            <option value="">すべて</option>
            <option value="system">system</option>
            <option value="stderr">stderr</option>
            <option value="stdout">stdout</option>
          </select>
          <button type="button" className="jobs-btn" onClick={readLogs} disabled={diag.state === "loading"}>
            {diag.state === "loading" ? "読み込み中…" : diag.data ? "診断を再読み込み" : "診断を読む"}
          </button>
        </div>
        <p className="jobs-muted jobs-small">最新30件まで表示します。Modalの記録は遅れて届くことがあります。</p>
        <div aria-live="polite">
          {diag.state === "error" && <p className="jobs-diag-error" role="alert">{diag.error}</p>}
          {diag.data && (
            <>
              <dl className="jobs-facts">
                <dt>呼び出し状態</dt><dd>{diag.data.modal_input_status ?? "—"}</dd>
                <dt>Split の段階</dt><dd>{diag.data.phase ? PHASE_LABEL[diag.data.phase] ?? diag.data.phase : "—"}</dd>
                {diag.data.call_id && <><dt>call_id</dt><dd><code>{diag.data.call_id}</code></dd></>}
              </dl>
              {diag.data.allocation_wait_reason === "unknown" && (
                <p className="jobs-note" data-tone="wait">
                  GPU確保待ちの理由は特定できません。PENDINGやログが空でも、原因の判断材料にはなりません。
                </p>
              )}
              {diag.data.logs_status === "no_logs_yet" && <p className="jobs-muted">まだログがありません。</p>}
              {diag.data.logs_status === "unavailable" && <p className="jobs-muted">ログを取得できませんでした。</p>}
              {diag.data.logs.length > 0 && (
                <ol className="jobs-log" aria-label="ログ">
                  {diag.data.logs.map((entry, i) => (
                    <li key={i} data-source={entry.source}>
                      <time dateTime={entry.timestamp}>
                        {entry.timestamp && !Number.isNaN(Date.parse(entry.timestamp))
                          ? new Date(entry.timestamp).toLocaleTimeString("ja-JP") : "—"}
                      </time>
                      <span className="jobs-log-src">{entry.source ?? ""}</span>
                      <span className="jobs-log-msg">{entry.message}</span>
                    </li>
                  ))}
                </ol>
              )}
            </>
          )}
        </div>
      </section>
    </article>
  );
}

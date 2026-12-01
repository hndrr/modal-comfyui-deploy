import {Fragment} from "react";

type Obj = Record<string, unknown>;
const isObj = (v: unknown): v is Obj => typeof v === "object" && v !== null && !Array.isArray(v);

// Common reply keys. Unknown keys are shown as-is.
const LABELS: Record<string, string> = {
  filename: "ファイル名", subfolder: "フォルダ", kind: "種類", format: "形式", mimeType: "MIMEタイプ", mime_type: "MIMEタイプ",
  size: "サイズ", size_bytes: "サイズ", width: "幅", height: "高さ", duration: "長さ", duration_seconds: "長さ",
  frames: "フレーム数", frame_count: "フレーム数", fps: "フレームレート", sample_rate: "サンプルレート", channels: "チャンネル数",
  codec: "コーデック", bit_rate: "ビットレート", status: "状態", source: "取得元", total: "件数", path: "パス",
  version: "版", sha256: "SHA256", removal_id: "退避ID", prompt_id: "ジョブID", index: "出力番号", note: "補足",
  error: "エラー", message: "メッセージ", active: "稼働中の版", candidate: "候補の版", busy: "処理中",
  cycle_start: "サイクル開始", cycle_end: "サイクル終了", total_usd: "合計", cost_usd: "費用",
};

export function bytes(n: number) {
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(i ? 1 : 0)} ${units[i]}`;
}

export function format(key: string, v: unknown) {
  if (v === undefined || v === null) return "—";
  if (typeof v === "boolean") return v ? "はい" : "いいえ";
  if (typeof v === "number" && /usd/i.test(key)) return `$${v.toFixed(2)}`;
  if (typeof v === "number" && (/bytes/i.test(key) || key === "size")) return bytes(v);
  if (typeof v === "number" && /seconds|^duration$/i.test(key)) return `${Math.round(v * 10) / 10} 秒`;
  return typeof v === "object" ? JSON.stringify(v) : String(v);
}

/** Show a tool reply as labelled facts. Nested values stay folded. */
export function Facts({value, skip = [], labels = {}}: {value: unknown; skip?: string[]; labels?: Record<string, string>}) {
  if (!isObj(value)) return value === undefined ? null : <pre>{typeof value === "string" ? value : JSON.stringify(value, null, 2)}</pre>;
  const entries = Object.entries(value).filter(([k]) => !skip.includes(k));
  const flat = entries.filter(([, v]) => v === null || typeof v !== "object");
  const nested = entries.filter(([, v]) => v !== null && typeof v === "object");
  return <>
    {flat.length > 0 && <dl className="facts">{flat.map(([k, v]) => <Fragment key={k}>
      <dt title={k}>{labels[k] ?? LABELS[k] ?? k}</dt><dd>{format(k, v)}</dd>
    </Fragment>)}</dl>}
    {nested.length > 0 && <details><summary>詳細（{nested.map(([k]) => labels[k] ?? LABELS[k] ?? k).join("、")}）</summary>
      <pre>{JSON.stringify(Object.fromEntries(nested), null, 2)}</pre></details>}
  </>;
}

export const errorText = (e: unknown) =>
  e instanceof Error ? e.message : isObj(e) && typeof e.message === "string" ? e.message : String(e);

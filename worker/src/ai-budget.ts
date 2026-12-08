// Workers AI gives each account 10,000 free Neurons per UTC day; on Workers Paid the rest is billed.
// This counter covers Studio's estimated usage. Other Workers AI calls share the account allocation.
export const DAILY_NEURONS = 10000;

/** Reservations enforce the daily limit. Settlements record actual usage, including refunds. */
export class AiBudget {
  private state:DurableObjectState;
  constructor(state:DurableObjectState) { this.state = state; }
  async fetch(request:Request):Promise<Response> {
    const url = new URL(request.url);
    const reserve = url.pathname === "/reserve";
    const change = Number(url.searchParams.get("neurons"));
    if ((!reserve && url.pathname !== "/settle") || !url.searchParams.has("neurons") ||
        !Number.isSafeInteger(change) || (reserve && change <= 0)) return new Response(null, {status:400});
    const day = new Date().toISOString().slice(0, 10);
    // A call started before the daily reset must not refund or charge today's reservations.
    if (!reserve && url.searchParams.get("day") !== day) return new Response(null, {status:204});
    const saved = await this.state.storage.get<{day:string;used:number}>("usage");
    const used = Math.max(0, (saved?.day === day ? saved.used : 0) + change);
    if (reserve && used > DAILY_NEURONS) return new Response(null, {status:429});
    await this.state.storage.put("usage", {day, used});
    return new Response(null, {status:204, headers:{"X-Budget-Day": day}});
  }
}

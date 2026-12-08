// Workers AI gives each account 10,000 free Neurons per UTC day; on Workers Paid the rest is billed.
// This counter covers Studio's estimated usage. Other Workers AI calls share the account allocation.
export const DAILY_NEURONS = 10000;

/** One instance ("daily") holds today's count. ?neurons=N reserves N (429 when over budget); a negative N refunds. */
export class AiBudget {
  private state:DurableObjectState;
  constructor(state:DurableObjectState) { this.state = state; }
  async fetch(request:Request):Promise<Response> {
    const change = Number(new URL(request.url).searchParams.get("neurons"));
    if (!Number.isFinite(change)) return new Response(null, {status:400});
    const day = new Date().toISOString().slice(0, 10);
    const saved = await this.state.storage.get<{day:string;used:number}>("usage");
    const used = Math.max(0, (saved?.day === day ? saved.used : 0) + change);
    if (change > 0 && used > DAILY_NEURONS) return new Response(null, {status:429});
    await this.state.storage.put("usage", {day, used});
    return new Response(null, {status:204});
  }
}

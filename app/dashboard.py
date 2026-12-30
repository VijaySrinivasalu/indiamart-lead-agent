from __future__ import annotations

import html
import json
import sqlite3
from datetime import datetime
from statistics import median

from app.config import Settings
from app.rules import get_credit_balance, get_daily_credits_spent


def _compute_median_latency_sec(conn: sqlite3.Connection) -> float | None:
    rows = conn.execute(
        "SELECT created_at, first_response_at FROM leads WHERE first_response_at IS NOT NULL"
    ).fetchall()
    latencies: list[float] = []
    for r in rows:
        try:
            t0 = datetime.fromisoformat(str(r["created_at"]))
            t1 = datetime.fromisoformat(str(r["first_response_at"]))
            latencies.append(max(0.0, (t1 - t0).total_seconds()))
        except Exception:
            continue
    return round(median(latencies), 2) if latencies else None


def render_dashboard_html(conn: sqlite3.Connection, settings: Settings) -> str:
    pending_leads = conn.execute(
        "SELECT * FROM leads WHERE status = 'ELIGIBLE' ORDER BY id DESC LIMIT 30"
    ).fetchall()
    pending_quotes = conn.execute(
        """
        SELECT q.*, l.sender_name, l.city, p.name AS product_name
        FROM quotes q
        JOIN leads l ON l.id = q.lead_id
        LEFT JOIN products p ON p.sku = q.sku
        WHERE q.status = 'PENDING_APPROVAL'
        ORDER BY q.id DESC LIMIT 20
        """
    ).fetchall()
    active_leads = conn.execute(
        "SELECT * FROM leads WHERE status NOT IN ('ELIGIBLE', 'REJECTED', 'SKIPPED', 'CAP_EXCEEDED') ORDER BY id DESC LIMIT 30"
    ).fetchall()
    filtered_leads = conn.execute(
        "SELECT * FROM leads WHERE status IN ('REJECTED', 'SKIPPED', 'CAP_EXCEEDED') ORDER BY id DESC LIMIT 20"
    ).fetchall()
    followups = conn.execute(
        """
        SELECT f.*, l.sender_name, l.product_name
        FROM followups f
        JOIN leads l ON l.id = f.lead_id
        ORDER BY f.id DESC LIMIT 30
        """
    ).fetchall()
    errors = conn.execute("SELECT * FROM error_log ORDER BY id DESC LIMIT 15").fetchall()
    products = conn.execute("SELECT * FROM products WHERE active = 1 ORDER BY sku ASC").fetchall()

    quotes_cnt = int(conn.execute("SELECT COUNT(*) FROM quotes").fetchone()[0])
    won_rev = float(conn.execute("SELECT COALESCE(SUM(deal_value), 0) FROM leads WHERE status = 'WON'").fetchone()[0])
    rejected_cnt = int(conn.execute("SELECT COUNT(*) FROM leads WHERE status IN ('REJECTED', 'SKIPPED')").fetchone()[0])
    total_cnt = int(conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0])
    bal = get_credit_balance(conn)
    spent_today = get_daily_credits_spent(conn)
    med_sec = _compute_median_latency_sec(conn)
    med_display = f"{med_sec}s" if med_sec is not None else "—"

    pending_rows_html = "\n".join(
        f"<tr>"
        f"<td>#{r['id']}</td>"
        f"<td>{html.escape(str(r['unique_query_id']))}</td>"
        f"<td>{html.escape(str(r['product_name'] or ''))}</td>"
        f"<td>{html.escape(str(r['city'] or ''))}, {html.escape(str(r['state'] or ''))}</td>"
        f"<td>{r['parsed_qty'] or 'TBD'}</td>"
        f"<td>{r['score']}/100</td>"
        f"<td>{html.escape(str(r['eligibility_reason'] or ''))}</td>"
        f"<td class='actions'>"
        f"<button class='btn btn-ok' onclick='consumeLead({r['id']})'>Approve &amp; Message</button>"
        f"<button class='btn btn-no' onclick='skipLead({r['id']})'>Skip</button>"
        f"</td>"
        f"</tr>"
        for r in pending_leads
    ) or "<tr><td colspan='8'>No potential BuyLeads waiting for approval.</td></tr>"

    quote_rows_html = "\n".join(
        f"<tr>"
        f"<td>Quote #{q['id']}</td>"
        f"<td>Lead #{q['lead_id']} ({html.escape(str(q['sender_name'] or 'Buyer'))})</td>"
        f"<td>{html.escape(str(q['product_name'] or q['sku']))}</td>"
        f"<td>{q['qty']} @ ₹{q['unit_price']:,.2f} ({q['discount_pct']}% off)</td>"
        f"<td>₹{q['total_amount']:,.2f}</td>"
        f"<td class='actions'>"
        f"<button class='btn btn-ok' onclick='decideQuote({q['id']}, true)'>Approve</button>"
        f"<button class='btn btn-no' onclick='decideQuote({q['id']}, false)'>Reject</button>"
        f"</td>"
        f"</tr>"
        for q in pending_quotes
    ) or "<tr><td colspan='6'>No quotes waiting for manager approval.</td></tr>"

    active_rows_html = "\n".join(
        f"<tr>"
        f"<td><a href='/leads/{r['id']}/timeline' style='color:#38bdf8;'>#{r['id']}</a></td>"
        f"<td>{html.escape(str(r['unique_query_id']))}</td>"
        f"<td>{html.escape(str(r['query_type']))}</td>"
        f"<td>{html.escape(str(r['product_name'] or ''))}</td>"
        f"<td>{html.escape(str(r['city'] or ''))}, {html.escape(str(r['state'] or ''))}</td>"
        f"<td>{r['score']}</td>"
        f"<td><span class='badge'>{html.escape(str(r['status']))}</span></td>"
        f"<td>{'MUTED' if r['handoff_human'] else ('OPT-OUT' if r['opt_out'] else 'AI')} · <a href='/leads/{r['id']}/timeline' style='color:#38bdf8;'>Chat</a></td>"
        f"<td class='actions'>"
        f"<button class='btn btn-ok' onclick='markOutcome({r['id']}, \"WON\")'>Won</button>"
        f"<button class='btn btn-no' onclick='markOutcome({r['id']}, \"LOST\")'>Lost</button>"
        f"<button class='btn btn-no' onclick='markOutcome({r['id']}, \"CANCELLED\")'>Cancel</button>"
        f"</td>"
        f"</tr>"
        for r in active_leads
    ) or "<tr><td colspan='9'>No active conversations yet.</td></tr>"

    filtered_rows_html = "\n".join(
        f"<tr>"
        f"<td>#{r['id']}</td>"
        f"<td>{html.escape(str(r['unique_query_id']))}</td>"
        f"<td>{html.escape(str(r['product_name'] or ''))}</td>"
        f"<td>{html.escape(str(r['city'] or ''))}, {html.escape(str(r['state'] or ''))}</td>"
        f"<td><span class='badge'>{html.escape(str(r['status']))}</span></td>"
        f"<td>{html.escape(str(r['eligibility_reason'] or ''))}</td>"
        f"</tr>"
        for r in filtered_leads
    ) or "<tr><td colspan='6'>No filtered/skipped leads.</td></tr>"

    followup_rows_html = "\n".join(
        f"<tr>"
        f"<td><a href='/leads/{f['lead_id']}/timeline' style='color:#38bdf8;'>#{f['lead_id']}</a></td>"
        f"<td>{html.escape(str(f['sender_name'] or 'Buyer'))} — {html.escape(str(f['product_name'] or ''))}</td>"
        f"<td>{html.escape(str(f['stage']))}</td>"
        f"<td>{html.escape(str(f['next_at'])[:19])}</td>"
        f"<td><span class='badge'>{html.escape(str(f['status']))}</span></td>"
        f"<td>{html.escape(str(f['stop_reason'] or '—'))}</td>"
        f"</tr>"
        for f in followups
    ) or "<tr><td colspan='6'>No follow-ups scheduled yet.</td></tr>"

    product_rows_html = "\n".join(
        f"<tr>"
        f"<td>{html.escape(str(p['sku']))}</td>"
        f"<td>{html.escape(str(p['name']))}</td>"
        f"<td>{html.escape(', '.join(json.loads(p['synonyms_json'])))}</td>"
        f"<td>{p['moq_qty']:g} {html.escape(str(p['unit']))}</td>"
        f"<td>₹{p['min_price']:g} – ₹{p['list_price']:g}</td>"
        f"<td>{p['gst_rate']:g}%</td>"
        f"</tr>"
        for p in products
    )

    error_rows_html = "\n".join(
        f"<tr><td>{html.escape(str(e['component']))}</td>"
        f"<td>{html.escape(str(e['error_code'] or ''))}</td>"
        f"<td>{html.escape(str(e['detail']))}</td>"
        f"<td>{html.escape(str(e['created_at']))}</td></tr>"
        for e in errors
    ) or "<tr><td colspan='4'>No errors logged.</td></tr>"

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>IndiaMART Speed-to-Lead Command Center</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; margin: 24px; background: #0f172a; color: #e2e8f0; }}
    h1 {{ margin-bottom: 4px; }}
    h2 {{ margin-top: 26px; margin-bottom: 10px; font-size: 17px; color: #f8fafc; }}
    .sub {{ color: #94a3b8; margin-bottom: 20px; }}
    .cards {{ display: grid; grid-template-columns: repeat(4, minmax(160px, 1fr)); gap: 12px; margin-bottom: 24px; }}
    .card {{ background: #1e293b; padding: 14px 16px; border-radius: 8px; border: 1px solid #334155; }}
    .label {{ font-size: 12px; color: #94a3b8; text-transform: uppercase; }}
    .val {{ font-size: 24px; font-weight: 700; margin-top: 4px; }}
    table {{ width: 100%; border-collapse: collapse; background: #1e293b; border-radius: 8px; overflow: hidden; margin-bottom: 20px; }}
    th, td {{ padding: 10px 12px; text-align: left; border-bottom: 1px solid #334155; font-size: 13px; }}
    th {{ background: #0b1220; color: #94a3b8; }}
    .badge {{ background: #334155; padding: 2px 8px; border-radius: 999px; font-size: 12px; }}
    .actions {{ display: flex; gap: 6px; }}
    .btn {{ border: none; padding: 6px 10px; border-radius: 6px; font-size: 12px; font-weight: 600; cursor: pointer; }}
    .btn-ok {{ background: #16a34a; color: #fff; }}
    .btn-ok:hover {{ background: #15803d; }}
    .btn-no {{ background: #475569; color: #e2e8f0; }}
    .btn-no:hover {{ background: #334155; }}
  </style>
</head>
<body>
  <div style="display:flex;justify-content:space-between;align-items:center;">
    <div>
      <h1>IndiaMART Lead Conversion — Command Center</h1>
      <div class="sub">Zero-Cost PoC | Portal Copilot + Deterministic Lead Engine + WhatsApp SDR</div>
    </div>
    <button class="btn btn-no" onclick="resetDemo()">Reset Demo Data</button>
  </div>

  <div class="cards" style="grid-template-columns: repeat(5, minmax(150px, 1fr));">
    <div class="card"><div class="label">Median Speed-to-Lead</div><div class="val">{med_display}</div></div>
    <div class="card"><div class="label">Bad Leads Filtered</div><div class="val">{rejected_cnt} / {total_cnt}</div></div>
    <div class="card"><div class="label">Quotes Generated</div><div class="val">{quotes_cnt}</div></div>
    <div class="card"><div class="label">Revenue Won</div><div class="val">₹{won_rev:,.0f}</div></div>
    <div class="card"><div class="label">Credits (Left / Cap)</div><div class="val">{bal} ({spent_today}/{settings.daily_credit_cap})</div></div>
  </div>

  <h2>Needs Your Action — Potential Leads (Approve or Skip)</h2>
  <table>
    <thead><tr><th>ID</th><th>Query ID</th><th>Product</th><th>Location</th><th>Qty</th><th>Score</th><th>Match Reason</th><th>Action</th></tr></thead>
    <tbody>{pending_rows_html}</tbody>
  </table>

  <h2>Needs Your Action — Pending Quote Approvals</h2>
  <table>
    <thead><tr><th>Quote</th><th>Buyer</th><th>Product</th><th>Requested Rate</th><th>Total Incl. GST</th><th>Action</th></tr></thead>
    <tbody>{quote_rows_html}</tbody>
  </table>

  <h2>Active AI Conversations &amp; Handoffs</h2>
  <table>
    <thead><tr><th>ID</th><th>Query ID</th><th>Type</th><th>Product</th><th>Location</th><th>Score</th><th>Status</th><th>Mode</th><th>Outcome</th></tr></thead>
    <tbody>{active_rows_html}</tbody>
  </table>

  <h2>Scheduled Follow-Ups &amp; Stop Reasons</h2>
  <table>
    <thead><tr><th>Lead</th><th>Buyer / Product</th><th>Stage</th><th>Next Run (UTC)</th><th>Status</th><th>Stop Reason</th></tr></thead>
    <tbody>{followup_rows_html}</tbody>
  </table>

  <h2>Filtered &amp; Skipped Leads (Credits Saved)</h2>
  <table>
    <thead><tr><th>ID</th><th>Query ID</th><th>Product</th><th>Location</th><th>Status</th><th>Reason</th></tr></thead>
    <tbody>{filtered_rows_html}</tbody>
  </table>

  <h2>Catalog &amp; Keyword Rules</h2>
  <table>
    <thead><tr><th>SKU</th><th>Product Name</th><th>Keywords / Synonyms</th><th>MOQ</th><th>Price Band</th><th>GST</th></tr></thead>
    <tbody>{product_rows_html}</tbody>
  </table>
  <form onsubmit="saveProduct(event)" style="background:#1e293b;padding:14px;border-radius:8px;border:1px solid #334155;display:flex;flex-wrap:wrap;gap:8px;margin-bottom:24px;">
    <input id="p_sku" placeholder="SKU (e.g. YARN-20S)" required style="padding:6px 8px;border-radius:6px;border:1px solid #475569;background:#0f172a;color:#fff;" />
    <input id="p_name" placeholder="Product Name" required style="padding:6px 8px;border-radius:6px;border:1px solid #475569;background:#0f172a;color:#fff;" />
    <input id="p_syn" placeholder="Keywords (comma separated)" required style="padding:6px 8px;border-radius:6px;border:1px solid #475569;background:#0f172a;color:#fff;min-width:200px;" />
    <input id="p_moq" type="number" placeholder="MOQ" value="100" required style="width:70px;padding:6px 8px;border-radius:6px;border:1px solid #475569;background:#0f172a;color:#fff;" />
    <input id="p_unit" placeholder="Unit (kg/Piece)" value="kg" required style="width:90px;padding:6px 8px;border-radius:6px;border:1px solid #475569;background:#0f172a;color:#fff;" />
    <input id="p_min" type="number" placeholder="Min ₹" required style="width:80px;padding:6px 8px;border-radius:6px;border:1px solid #475569;background:#0f172a;color:#fff;" />
    <input id="p_list" type="number" placeholder="List ₹" required style="width:80px;padding:6px 8px;border-radius:6px;border:1px solid #475569;background:#0f172a;color:#fff;" />
    <button class="btn btn-ok" type="submit">Add / Update SKU</button>
  </form>

  <h2>Error &amp; Compliance Log</h2>
  <table>
    <thead><tr><th>Component</th><th>Code</th><th>Detail</th><th>Timestamp</th></tr></thead>
    <tbody>{error_rows_html}</tbody>
  </table>

  <script>
    async function consumeLead(id) {{
      const r = await fetch(`/leads/${{id}}/consume`, {{ method: 'POST' }});
      if (r.ok) location.reload(); else alert('Failed to approve lead #' + id);
    }}
    async function skipLead(id) {{
      const r = await fetch(`/leads/${{id}}/skip`, {{ method: 'POST' }});
      if (r.ok) location.reload(); else alert('Failed to skip lead #' + id);
    }}
    async function decideQuote(id, approve) {{
      const r = await fetch(`/quotes/${{id}}/decide`, {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json' }},
        body: JSON.stringify({{ approve }})
      }});
      if (r.ok) location.reload(); else alert('Failed to update quote #' + id);
    }}
    async function markOutcome(id, status) {{
      let deal_value = null, loss_reason = null;
      if (status === 'WON') {{
        const v = prompt('Enter order value (₹):', '150000');
        if (v === null) return;
        deal_value = parseFloat(v) || 0;
      }} else if (status === 'LOST') {{
        loss_reason = prompt('Reason lost (e.g. price, delivery):', 'price');
        if (loss_reason === null) return;
      }}
      const r = await fetch(`/leads/${{id}}/outcome`, {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json' }},
        body: JSON.stringify({{ status, deal_value, loss_reason }})
      }});
      if (r.ok) location.reload(); else alert('Failed to update lead #' + id);
    }}
    async function saveProduct(e) {{
      e.preventDefault();
      const body = {{
        sku: document.getElementById('p_sku').value,
        name: document.getElementById('p_name').value,
        synonyms: document.getElementById('p_syn').value.split(','),
        moq_qty: parseFloat(document.getElementById('p_moq').value),
        unit: document.getElementById('p_unit').value || 'kg',
        min_price: parseFloat(document.getElementById('p_min').value),
        list_price: parseFloat(document.getElementById('p_list').value)
      }};
      const r = await fetch('/products', {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json' }},
        body: JSON.stringify(body)
      }});
      if (r.ok) location.reload(); else alert('Failed to save SKU');
    }}
    async function resetDemo() {{
      if (!confirm('Clear all leads, chats, quotes, and follow-ups (keeps your SKU catalog)?')) return;
      const r = await fetch('/admin/reset-demo', {{ method: 'POST' }});
      if (r.ok) location.reload(); else alert('Reset failed');
    }}
  </script>
</body>
</html>"""


def render_lead_timeline_html(conn: sqlite3.Connection, lead_id: int) -> str | None:
    lead = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
    if not lead:
        return None
    msgs = conn.execute(
        "SELECT * FROM messages WHERE lead_id = ? ORDER BY id ASC", (lead_id,)
    ).fetchall()
    quotes = conn.execute(
        "SELECT * FROM quotes WHERE lead_id = ? ORDER BY id DESC", (lead_id,)
    ).fetchall()
    followups = conn.execute(
        "SELECT * FROM followups WHERE lead_id = ? ORDER BY id ASC", (lead_id,)
    ).fetchall()

    msg_html = "\n".join(
        f"<div class='msg {html.escape(str(m['direction']))}'>"
        f"<div class='meta'>{html.escape(str(m['direction']).upper())} · {html.escape(str(m['message_kind']))} · {html.escape(str(m['status']))} · {html.escape(str(m['created_at'])[:19])}</div>"
        f"<div>{html.escape(str(m['body']))}</div>"
        f"</div>"
        for m in msgs
    ) or "<p>No messages yet.</p>"

    q_html = "\n".join(
        f"<li>Quote #{q['id']}: {q['qty']} @ ₹{q['unit_price']:,.2f} = ₹{q['total_amount']:,.2f} ({html.escape(str(q['status']))})</li>"
        for q in quotes
    ) or "<li>None</li>"

    f_html = "\n".join(
        f"<li>{html.escape(str(f['stage']))} — {html.escape(str(f['status']))} ({html.escape(str(f['stop_reason'] or f['next_at'][:19]))})</li>"
        for f in followups
    ) or "<li>None</li>"

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>Lead #{lead_id} Timeline</title>
  <style>
    body {{ font-family: system-ui, sans-serif; max-width: 820px; margin: 24px auto; background: #0f172a; color: #e2e8f0; }}
    a {{ color: #38bdf8; }}
    .box {{ background: #1e293b; padding: 14px 16px; border-radius: 8px; border: 1px solid #334155; margin-bottom: 16px; }}
    .msg {{ padding: 10px 12px; border-radius: 8px; margin-bottom: 10px; white-space: pre-wrap; }}
    .inbound {{ background: #1e293b; border-left: 4px solid #38bdf8; }}
    .outbound {{ background: #0f2922; border-left: 4px solid #16a34a; }}
    .meta {{ font-size: 11px; color: #94a3b8; margin-bottom: 4px; }}
  </style>
</head>
<body>
  <p><a href="/dashboard">&larr; Back to Command Center</a></p>
  <h2>Lead #{lead_id} — {html.escape(str(lead['sender_name'] or 'Buyer'))} ({html.escape(str(lead['status']))})</h2>
  <div class="box">
    <strong>Product:</strong> {html.escape(str(lead['product_name'] or ''))} |
    <strong>Location:</strong> {html.escape(str(lead['city'] or ''))}, {html.escape(str(lead['state'] or ''))} |
    <strong>Mobile:</strong> {html.escape(str(lead['sender_mobile'] or 'Hidden'))} |
    <strong>AI Mode:</strong> {'MUTED' if lead['handoff_human'] else ('OPT-OUT' if lead['opt_out'] else 'AI')}
  </div>
  <h3>WhatsApp Conversation</h3>
  {msg_html}
  <div class="box"><strong>Quotes:</strong><ul>{q_html}</ul></div>
  <div class="box"><strong>Follow-Ups:</strong><ul>{f_html}</ul></div>
</body>
</html>"""

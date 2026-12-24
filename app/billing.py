"""Billing: invoices to clients from campaign earnings.

Each invoice bills only views gained since the last invoice (posts.billed_views), capped by what's left of each
campaign's budget, so nothing is billed twice. Voiding an invoice returns its views to unbilled.
Clients get a read-only link (/i/<token>) they can open, print or save as PDF. No payment gateway: you record payment.
"""

import html
import secrets
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from . import auth, db

router = APIRouter(prefix="/api", dependencies=[Depends(auth.require)])
public = APIRouter()
D2 = Decimal("0.01")


def money(x) -> Decimal:
    return Decimal(str(x)).quantize(D2, rounding=ROUND_HALF_UP)


def settings():
    s = db.one("SELECT * FROM billing_settings WHERE id=1")
    s["tax_rate"] = float(s["tax_rate"])
    return s


class SettingsIn(BaseModel):
    business_name: str = Field(max_length=120)
    address: str = Field(default="", max_length=400)
    email: str = Field(default="", max_length=120)
    tax_id: str = Field(default="", max_length=40)
    payment_details: str = Field(default="", max_length=600)
    tax_label: str = Field(default="GST", max_length=20)
    tax_rate: float = Field(default=0, ge=0, le=40)
    prefix: str = Field(default="CL", pattern=r"^[A-Za-z0-9-]{1,10}$")
    due_days: int = Field(default=7, ge=0, le=120)
    notes: str = Field(default="", max_length=600)


@router.get("/billing/settings")
def get_settings():
    return settings()


@router.put("/billing/settings")
def put_settings(body: SettingsIn):
    db.run("""UPDATE billing_settings SET business_name=%s, address=%s, email=%s, tax_id=%s, payment_details=%s, tax_label=%s,
              tax_rate=%s, prefix=%s, due_days=%s, notes=%s WHERE id=1""",
           (body.business_name, body.address, body.email, body.tax_id, body.payment_details, body.tax_label, body.tax_rate,
            body.prefix.upper(), body.due_days, body.notes))
    return settings()


def unbilled(client_id: int, c=None):
    """Per campaign: posted clips with views not yet invoiced, capped at the campaign budget still open."""
    q = """
    WITH open_views AS (
      SELECT ca.id AS campaign_id, ca.name, ca.rate_per_1k, ca.budget, po.id AS post_id, po.views, po.billed_views,
             GREATEST(COALESCE(po.views, 0) - po.billed_views, 0) AS new_views
      FROM campaigns ca JOIN projects pr ON pr.campaign_id=ca.id JOIN clips cl ON cl.project_id=pr.id JOIN posts po ON po.clip_id=cl.id
      WHERE ca.client_id=%s AND po.status='posted'),
    invoiced AS (
      SELECT (l->>'campaign_id')::bigint AS campaign_id, sum((l->>'amount')::numeric) AS amt
      FROM invoices i, jsonb_array_elements(i.lines) l WHERE i.client_id=%s AND i.status<>'void' AND l ? 'campaign_id'
      GROUP BY 1)
    SELECT o.campaign_id, o.name, o.rate_per_1k, o.budget, COALESCE(inv.amt, 0) AS already, sum(o.new_views) AS views,
           jsonb_agg(jsonb_build_object('post_id', o.post_id, 'views', o.views, 'new_views', o.new_views)) AS posts
    FROM open_views o LEFT JOIN invoiced inv ON inv.campaign_id=o.campaign_id
    GROUP BY o.campaign_id, o.name, o.rate_per_1k, o.budget, inv.amt HAVING sum(o.new_views) > 0 ORDER BY o.name"""
    rows = (c.execute(q, (client_id, client_id)).fetchall() if c else db.all_(q, (client_id, client_id)))
    lines = []
    for r in rows:
        amount = money(Decimal(r["views"]) / 1000 * r["rate_per_1k"])
        note = ""
        if r["budget"] is not None:
            left = max(money(r["budget"]) - money(r["already"]), Decimal(0))
            if amount > left:
                amount, note = left, f" (capped at remaining budget of {left:,.2f})"
        if amount <= 0:
            continue
        lines.append({"description": f"{r['name']}: {int(r['views']):,} new views at {money(r['rate_per_1k']):,.2f} per 1,000{note}",
                      "quantity": int(r["views"]), "unit": "views", "rate": float(r["rate_per_1k"]), "amount": float(amount),
                      "campaign_id": r["campaign_id"], "posts": [p for p in r["posts"] if p["new_views"] > 0]})
    return lines


class ExtraLine(BaseModel):
    description: str = Field(min_length=1, max_length=200)
    amount: float = Field(gt=0, le=1e8)


class InvoiceIn(BaseModel):
    client_id: int
    extra: list[ExtraLine] = Field(default=[], max_length=10)
    include_views: bool = True
    note: str | None = Field(default=None, max_length=600)


def _totals(lines, tax_rate):
    sub = sum((money(line["amount"]) for line in lines), Decimal(0))
    tax = money(sub * Decimal(str(tax_rate)) / 100)
    return sub, tax, sub + tax


@router.post("/invoices/preview")
def preview(body: InvoiceIn):
    if not db.one("SELECT 1 FROM clients WHERE id=%s", (body.client_id,)):
        raise HTTPException(404, "Client not found")
    s = settings()
    lines = (unbilled(body.client_id) if body.include_views else []) + [{**e.model_dump(), "quantity": 1, "unit": "item", "rate": e.amount} for e in body.extra]
    sub, tax, total = _totals(lines, s["tax_rate"])
    return {"lines": [{k: v for k, v in line.items() if k != "posts"} for line in lines], "subtotal": float(sub), "tax": float(tax),
            "total": float(total), "tax_label": s["tax_label"], "tax_rate": s["tax_rate"]}


@router.post("/invoices")
def create(body: InvoiceIn):
    s = settings()
    if not s["business_name"].strip():
        raise HTTPException(409, "Add your business details in Billing → Settings first; they're printed on the invoice.")
    with db.conn() as c, c.transaction():
        if not c.execute("SELECT 1 FROM clients WHERE id=%s", (body.client_id,)).fetchone():
            raise HTTPException(404, "Client not found")
        c.execute("SELECT 1 FROM billing_settings WHERE id=1 FOR UPDATE")  # serialises numbering and billing
        lines = (unbilled(body.client_id, c) if body.include_views else []) + \
            [{**e.model_dump(), "quantity": 1, "unit": "item", "rate": e.amount} for e in body.extra]
        if not lines:
            raise HTTPException(409, "Nothing to bill: no new views on posted clips for this client, and no extra lines.")
        sub, tax, total = _totals(lines, s["tax_rate"])
        n = c.execute("UPDATE billing_settings SET next_number=next_number+1 WHERE id=1 RETURNING next_number-1 AS n, prefix").fetchone()
        number = f"{n['prefix']}-{date.today().year}-{n['n']:04d}"
        seller = {k: s[k] for k in ("business_name", "address", "email", "tax_id", "payment_details", "tax_label", "tax_rate", "notes")}
        inv = c.execute("""INSERT INTO invoices(number, client_id, due_on, lines, subtotal, tax, total, seller, note, share_token)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                        (number, body.client_id, date.today() + timedelta(days=s["due_days"]),
                         Jsonb([{k: v for k, v in line.items() if k != "posts"} for line in lines]), sub, tax, total, Jsonb(seller), body.note,
                         secrets.token_urlsafe(18))).fetchone()
        for line in lines:
            for p in line.get("posts", []):
                c.execute("INSERT INTO invoice_posts(invoice_id, post_id, views) VALUES (%s,%s,%s)", (inv["id"], p["post_id"], p["new_views"]))
                c.execute("UPDATE posts SET billed_views = billed_views + %s WHERE id=%s", (p["new_views"], p["post_id"]))
    db.log(None, "ok", f"Invoice {number} created: {total:,.2f}")
    return get(inv["id"])


def _num(r):
    for k in ("subtotal", "tax", "total"):
        r[k] = float(r[k])
    return r


@router.get("/invoices")
def list_():
    rows = [_num(r) for r in db.all_("""SELECT i.id, i.number, i.client_id, cl.name AS client, i.issued_on, i.due_on, i.subtotal, i.tax, i.total,
                                               i.status, i.paid_on, i.share_token, (i.status='sent' AND i.due_on < CURRENT_DATE) AS overdue
                                        FROM invoices i JOIN clients cl ON cl.id=i.client_id ORDER BY i.id DESC""")]
    unpaid = sum(r["total"] for r in rows if r["status"] in ("draft", "sent"))
    paid = sum(r["total"] for r in rows if r["status"] == "paid" and r["paid_on"] and r["paid_on"].replace(day=1) == date.today().replace(day=1))
    return {"invoices": rows, "unpaid": round(unpaid, 2), "paid_this_month": round(paid, 2), "overdue": sum(1 for r in rows if r["overdue"])}


@router.get("/invoices/{iid}")
def get(iid: int):
    r = db.one("SELECT i.*, cl.name AS client, cl.contact AS client_contact FROM invoices i JOIN clients cl ON cl.id=i.client_id WHERE i.id=%s", (iid,))
    if not r:
        raise HTTPException(404, "Invoice not found")
    return _num(r)


class StatusIn(BaseModel):
    status: str
    paid_on: date | None = None


@router.patch("/invoices/{iid}")
def set_status(iid: int, body: StatusIn):
    cur = get(iid)
    if body.status not in ("draft", "sent", "paid", "void"):
        raise HTTPException(400, "status must be draft, sent, paid or void")
    if cur["status"] == "void":
        raise HTTPException(409, "This invoice is void. Create a new one instead.")
    with db.conn() as c, c.transaction():
        if body.status == "void":  # give the billed views back so they can go on a new invoice
            for p in c.execute("SELECT post_id, views FROM invoice_posts WHERE invoice_id=%s", (iid,)).fetchall():
                c.execute("UPDATE posts SET billed_views = GREATEST(billed_views - %s, 0) WHERE id=%s", (p["views"], p["post_id"]))
            c.execute("DELETE FROM invoice_posts WHERE invoice_id=%s", (iid,))
        paid_on = (body.paid_on or date.today()) if body.status == "paid" else None
        c.execute("UPDATE invoices SET status=%s, paid_on=%s WHERE id=%s", (body.status, paid_on, iid))
    return get(iid)


@router.get("/billing/unbilled")
def unbilled_summary():
    """What each client could be invoiced for right now."""
    out = []
    for cl in db.all_("SELECT id, name FROM clients ORDER BY name"):
        lines = unbilled(cl["id"])
        if lines:
            out.append({"client_id": cl["id"], "client": cl["name"], "amount": round(sum(x["amount"] for x in lines), 2),
                        "views": sum(x["quantity"] for x in lines)})
    return out


# ---------------------------------------------------------------- the printable invoice (shareable link)
def _fmt(x):
    return f"{x:,.2f}"


@public.get("/i/{token}", response_class=HTMLResponse)
def page(token: str):
    if len(token) > 64:
        raise HTTPException(404)
    r = db.one("SELECT i.*, cl.name AS client, cl.contact AS client_contact FROM invoices i JOIN clients cl ON cl.id=i.client_id WHERE share_token=%s", (token,))
    if not r or r["status"] == "draft":
        raise HTTPException(404, "Invoice not found")
    e, s = html.escape, r["seller"]
    rows = "".join(f"<tr><td>{e(line['description'])}</td><td class='n'>{_fmt(line['amount'])}</td></tr>" for line in r["lines"])
    badge = {"paid": "<span class='st paid'>PAID</span>", "void": "<span class='st void'>VOID</span>"}.get(r["status"], "")
    tax_row = f"<tr><td>{e(s['tax_label'])} ({s['tax_rate']:g}%)</td><td class='n'>{_fmt(r['tax'])}</td></tr>" if float(r["tax"]) else ""
    doc = f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>Invoice {e(r['number'])}</title>
<style>body{{font:14px/1.55 Inter,system-ui,sans-serif;color:#111;background:#f4f4f5;margin:0;padding:28px}}
.paper{{background:#fff;max-width:780px;margin:auto;padding:44px;border-radius:10px;box-shadow:0 2px 14px rgba(0,0,0,.08)}}
h1{{font-size:26px;margin:0 0 4px;letter-spacing:-.02em}}.muted{{color:#666}}.row{{display:flex;justify-content:space-between;gap:24px;flex-wrap:wrap}}
table{{width:100%;border-collapse:collapse;margin:26px 0}}th,td{{padding:10px 8px;border-bottom:1px solid #eee;text-align:left;vertical-align:top}}
th{{font-size:12px;color:#666;text-transform:uppercase;letter-spacing:.05em}}.n{{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}}
.tot td{{border:0;padding:5px 8px}}.grand td{{font-size:18px;font-weight:700;border-top:2px solid #111}}
.st{{display:inline-block;padding:3px 10px;border-radius:6px;font-weight:700;font-size:12px;margin-left:8px}}.paid{{background:#dcfce7;color:#166534}}.void{{background:#fee2e2;color:#991b1b}}
.box{{background:#fafafa;border:1px solid #eee;border-radius:8px;padding:12px 14px;white-space:pre-wrap}}button{{font:inherit;padding:8px 14px;border-radius:8px;border:1px solid #ccc;background:#fff;cursor:pointer}}
@media print{{body{{background:#fff;padding:0}}.paper{{box-shadow:none}}.noprint{{display:none}}}}</style></head><body>
<div class="paper"><div class="row"><div><h1>Invoice{badge}</h1><div class="muted">{e(r['number'])}</div></div>
<div style="text-align:right"><b>{e(s['business_name'])}</b><div class="muted" style="white-space:pre-wrap">{e(s['address'])}</div><div class="muted">{e(s['email'])}</div>
{f"<div class='muted'>{e(s['tax_id'])}</div>" if s['tax_id'] else ""}</div></div>
<div class="row" style="margin-top:26px"><div><div class="muted">Billed to</div><b>{e(r['client'])}</b>{f"<div class='muted'>{e(r['client_contact'])}</div>" if r['client_contact'] else ""}</div>
<div style="text-align:right"><div><span class="muted">Issued</span> {r['issued_on']:%d %b %Y}</div><div><span class="muted">Due</span> {r['due_on']:%d %b %Y}</div>
{f"<div><span class='muted'>Paid</span> {r['paid_on']:%d %b %Y}</div>" if r['paid_on'] else ""}</div></div>
<table><thead><tr><th>Description</th><th class="n">Amount (INR)</th></tr></thead><tbody>{rows}</tbody></table>
<table class="tot"><tr><td>Subtotal</td><td class="n">{_fmt(r['subtotal'])}</td></tr>{tax_row}<tr class="grand"><td>Total (INR)</td><td class="n">{_fmt(r['total'])}</td></tr></table>
{f"<div class='muted' style='margin-bottom:6px'>How to pay</div><div class='box'>{e(s['payment_details'])}</div>" if s['payment_details'] else ""}
{f"<p class='muted'>{e(r['note'])}</p>" if r['note'] else ""}<p class="muted">{e(s['notes'])}</p>
<div class="noprint" style="margin-top:20px"><button onclick="print()">Print or save as PDF</button></div></div></body></html>"""
    return HTMLResponse(doc, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex"})

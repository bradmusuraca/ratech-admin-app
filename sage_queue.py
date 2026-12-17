"""Push validated orders to a Supabase queue table for the desktop
Sage bridge to post into Sage 50 via the COM API.

Uses Supabase's PostgREST endpoint directly (requests only — no
supabase-py dependency). Requires two env vars:

    SUPABASE_URL       e.g. https://xyzcompany.supabase.co
    SUPABASE_KEY       service-role key (bypasses RLS; keep secret)

Table: see sage_bridge/supabase_setup.sql
"""
import os
import hashlib
import json
import re
from datetime import datetime
import requests

TABLE = 'sage_order_queue'
OPEN_TABLE = 'open_orders'
DOCS_TABLE = 'order_docs'
PROFILES_TABLE = 'fedex_profiles'
ITEMS_TABLE = 'items'
ALIASES_TABLE = 'item_aliases'
CONTROL_TABLE = 'bridge_control'


def is_configured():
    return bool(os.getenv('SUPABASE_URL') and os.getenv('SUPABASE_KEY'))


def _headers():
    key = os.getenv('SUPABASE_KEY')
    return {
        'apikey': key,
        'Authorization': f'Bearer {key}',
        'Content-Type': 'application/json',
    }


def _url(table=TABLE, **params):
    base = os.getenv('SUPABASE_URL', '').rstrip('/')
    q = '&'.join(f'{k}={v}' for k, v in params.items())
    return f'{base}/rest/v1/{table}' + (f'?{q}' if q else '')


def _order_key(tx):
    """Deterministic idempotency key: identical payloads hash identically,
    so re-sending the same validated batch can never double-post."""
    canonical = json.dumps({
        'cust': tx['customer_id'], 'po': tx['customer_po'],
        'date': tx['order_date'],
        'lines': [(l['item_id'], str(l['quantity']), str(l['unit_price']))
                  for l in tx['lines']],
    }, sort_keys=True)
    return hashlib.sha256(canonical.encode()).hexdigest()[:32]


def _item_strip_candidates(c):
    """One-step normalizations for vendor-decorated part text. Each returns
    a simpler form; the resolver applies them breadth-first and only accepts
    a candidate that exists in the Sage items table, so real part numbers
    are never mangled."""
    out = []
    m = re.sub(r'\s+', ' ', c).strip()          # collapse whitespace
    if m != c:
        out.append(m)
    m = re.sub(r'^\d{3,4}\s+', '', c)           # '0001 RAT 6108' -> 'RAT 6108'
    if m != c:
        out.append(m)
    if '/' in c:                                # 'RAT-4105 / RAT 4105' -> 'RAT 4105'
        tail = c.split('/')[-1].strip()
        if tail and tail != c:
            out.append(tail)
    m = re.sub(r'\s*A-A\s*$', '', c, flags=re.IGNORECASE)   # trailing rev code
    if m != c and m:
        out.append(m)
    m = re.sub(r'^RAT[-\s]?', '', c, flags=re.IGNORECASE)   # brand prefix
    if m != c and m:
        out.append(m)
    return out


def resolve_item_id(raw, known=None, aliases=None):
    """Resolve source part text to a known Sage item id — exact/alias first,
    then vendor-decorated forms (Nickels POs carry a line-number prefix,
    RAT branding and an 'A-A' revision suffix: '0001 RAT 6108 A-A' ->
    '6108'). Returns None when nothing resolves."""
    raw = str(raw or '').strip()
    if not raw:
        return None
    if known is None:
        known = get_item_descriptions()
    if aliases is None:
        aliases = get_item_aliases()

    def hit(c):
        u = c.strip().upper()
        if u in aliases:
            return aliases[u]
        if u in known:
            return c.strip()
        return None

    direct = hit(raw)
    if direct:
        return direct
    seen = {raw}
    queue = [raw]
    while queue and len(seen) < 80:
        cur = queue.pop(0)
        for nxt in _item_strip_candidates(cur):
            if nxt in seen:
                continue
            h = hit(nxt)
            if h:
                return h
            seen.add(nxt)
            queue.append(nxt)
    return None


def resolve_sage_df_items(sage_df):
    """Resolution pass over the Item ID column: decorated part text resolves
    to real Sage items, and rows whose item is blank get one extraction
    attempt from the description (LLM parses sometimes dump the whole
    '0001 RAT 6108 A-A' cell there). No-op when the items table is empty."""
    known = get_item_descriptions()
    if not known:
        return sage_df
    aliases = get_item_aliases()
    df = sage_df.copy()
    for idx in df.index:
        raw = str(df.at[idx, 'Item ID'] or '').strip()
        if raw.lower() in ('nan', 'none'):
            raw = ''
        desc = str(df.at[idx, 'Description'] or '')
        if raw:
            hit = resolve_item_id(raw, known, aliases)
            if hit:
                df.at[idx, 'Item ID'] = hit
        elif desc.strip():
            hit = resolve_item_id(desc, known, aliases)
            if hit:
                df.at[idx, 'Item ID'] = hit
                sage_desc = known.get(hit.strip().upper())
                if sage_desc:
                    df.at[idx, 'Description'] = sage_desc
    return df


def transactions_from_sage_df(sage_df):
    """Group the SO.CSV-shaped dataframe into per-transaction payloads.
    A new transaction starts each time SO/Proposal Distribution resets to 1."""
    sage_df = resolve_sage_df_items(sage_df)
    txs = []
    cur = None
    for _, r in sage_df.iterrows():
        if int(r['SO/Proposal Distribution']) == 1 or cur is None:
            cur = {
                'customer_id': str(r['Customer ID']),
                'customer_po': str(r['Customer PO']),
                'order_date': str(r['Date']),
                'ship_by': str(r['Ship By']),
                'ship_to_name': str(r['Ship to Name']),
                'ship_to_line1': str(r['Ship to Address-Line One']),
                'ship_to_line2': str(r['Ship to Address-Line Two']),
                'ship_to_city': str(r['Ship to City']),
                'ship_to_state': str(r['Ship to State']),
                'ship_to_zip': str(r['Ship to Zipcode']),
                'ship_to_country': str(r['Ship to Country']),
                'ship_via': str(r['Ship Via']),
                'terms': str(r['Displayed Terms']),
                'ar_account': str(r['Accounts Receivable Account']),
                'tax_id': str(r['Sales Tax ID']),
                'internal_note': str(r['Internal Note']),
                'lines': [],
            }
            txs.append(cur)
        cur['lines'].append({
            'item_id': str(r['Item ID']),
            'description': str(r['Description']),
            'quantity': r['Quantity'],
            'unit_price': r['Unit Price'],
            'gl_account': str(r['G/L Account']),
            'tax_type': str(r['Tax Type']),
            'amount': r['Amount'],
        })
    return txs


def unknown_item_ids(sage_df):
    """Sage item IDs in the df that exist in neither the items table nor
    item_aliases — every one of these would error on the bridge. Empty list
    when the items table isn't synced yet (nothing to validate against).
    Blank item rows are flagged too — they can never post."""
    known = get_item_descriptions()
    if not known:
        return []
    df = resolve_sage_df_items(sage_df)
    unknown = set()
    for v in df['Item ID']:
        item = str(v).strip()
        if not item:
            unknown.add('(blank item)')
        elif item.upper() not in known:
            unknown.add(item)
    return sorted(unknown)


def queue_orders(sage_df):
    """Insert each Sage transaction as a pending queue row.
    Returns (inserted, skipped) order_key lists — skipped rows already
    exist (idempotent re-push). Raises ValueError when a line item isn't a
    known Sage item (bridge would fail the whole order on it)."""
    unknown = unknown_item_ids(sage_df)
    if unknown:
        raise ValueError(
            'not a known Sage item — fix the SKU or add an item_aliases row: '
            + ', '.join(unknown))
    txs = transactions_from_sage_df(sage_df)
    rows = []
    for tx in txs:
        tx['order_key'] = _order_key(tx)
        rows.append({
            'order_key': tx['order_key'],
            'job_type': 'create',
            'status': 'pending',
            'payload': tx,
        })
    if not rows:
        return [], []
    resp = requests.post(
        _url(), headers={**_headers(), 'Prefer': 'resolution=ignore-duplicates,return=representation'},
        json=rows, timeout=20)
    resp.raise_for_status()
    inserted = {r['order_key'] for r in resp.json()} if resp.text else set()
    skipped = [r['order_key'] for r in rows if r['order_key'] not in inserted]
    return [r['order_key'] for r in rows if r['order_key'] in inserted], skipped


def queue_status(limit=25):
    """Most recent queue rows for the status display."""
    resp = requests.get(
        _url(select='order_key,status,sage_order_no,error,created_at,payload',
             order='created_at.desc', limit=str(limit)),
        headers=_headers(), timeout=20)
    resp.raise_for_status()
    return resp.json()


# ---- Open sales orders (packing list) ----

def create_open_orders(sage_df):
    """Create packing-list rows for each Sage transaction.
    Returns (inserted, skipped) order_key lists."""
    txs = transactions_from_sage_df(sage_df)
    item_descs = get_item_descriptions()
    rows = []
    for tx in txs:
        key = _order_key(tx)
        rows.append({
            'order_key': key,
            'customer_id': tx['customer_id'],
            'customer_po': tx['customer_po'],
            'status': 'open',
            'lines': [{
                'item_id': l['item_id'],
                'description': item_descs.get(
                    str(l['item_id']).strip().upper(), l['description']),
                'qty_required': l['quantity'],
                'qty_packed': None,
            } for l in tx['lines']],
        })
    if not rows:
        return [], []
    resp = requests.post(
        _url(OPEN_TABLE),
        headers={**_headers(), 'Prefer': 'resolution=ignore-duplicates,return=representation'},
        json=rows, timeout=20)
    resp.raise_for_status()
    inserted = {r['order_key'] for r in resp.json()} if resp.text else set()
    return ([r['order_key'] for r in rows if r['order_key'] in inserted],
            [r['order_key'] for r in rows if r['order_key'] not in inserted])


def list_open_orders(include_done=False, limit=50):
    """Packing-list rows, oldest first. open/short only unless include_done."""
    params = {'order': 'created_at.asc', 'limit': str(limit),
              'select': 'order_key,customer_id,customer_po,status,lines,sage_order_no,packed_by,created_at'}
    if not include_done:
        params['status'] = 'in.(open,short,partial)'
    resp = requests.get(_url(OPEN_TABLE, **params), headers=_headers(), timeout=20)
    resp.raise_for_status()
    return resp.json()


def update_packed(order_key, lines, status, packed_by=''):
    """Write packed quantities + status back to an open order."""
    resp = requests.patch(
        _url(OPEN_TABLE, order_key=f'eq.{order_key}'),
        headers=_headers(),
        json={'lines': lines, 'status': status, 'packed_by': packed_by,
              'updated_at': 'now()'},
        timeout=20)
    resp.raise_for_status()


def note_line_adjustment(order_key, asm_item_id, comp_item_id, qty):
    """Stamp a persistent 'adjustment queued' note on a packing line so the
    action is still visible after the page reruns."""
    resp = requests.get(_url(OPEN_TABLE, order_key=f'eq.{order_key}',
                           select='lines'), headers=_headers(), timeout=20)
    resp.raise_for_status()
    rows = resp.json()
    if not rows:
        return
    lines = rows[0]['lines']
    for l in lines:
        if str(l.get('item_id', '')).strip().upper() == asm_item_id.strip().upper():
            l['adjust_note'] = (f"+{qty:g} queued for {comp_item_id} "
                                f"at {datetime.now().strftime('%H:%M')}")
    requests.patch(_url(OPEN_TABLE, order_key=f'eq.{order_key}'),
                   headers=_headers(),
                   json={'lines': lines, 'updated_at': 'now()'},
                   timeout=20).raise_for_status()


def delete_open_order(order_key):
    """Remove a packing-list row (e.g. test orders or SOs deleted in Sage)."""
    resp = requests.delete(_url(OPEN_TABLE, order_key=f'eq.{order_key}'),
                           headers=_headers(), timeout=20)
    resp.raise_for_status()


def queue_order_void(order_key, sage_order_no):
    """Queue a Sage-side delete for a sales order the user removed from
    the packing list."""
    resp = requests.post(
        _url(),
        headers={**_headers(), 'Prefer': 'resolution=ignore-duplicates,return=representation'},
        json=[{
            'order_key': f"{order_key[:20]}-void",
            'job_type': 'void_order',
            'status': 'pending',
            'payload': {'sage_order_no': sage_order_no,
                        'parent_order': order_key},
        }], timeout=20)
    resp.raise_for_status()


def _supersede_pending(parent_order, job_type):
    """Mark still-pending jobs of this type for the order 'superseded' so a
    stale held/queued job can't fire alongside the fresh one (e.g. build 5
    after the user lowers packed qty to 2 and re-saves)."""
    requests.patch(
        _url(**{'payload->>parent_order': f'eq.{parent_order}',
                'job_type': f'eq.{job_type}', 'status': 'eq.pending'}),
        headers=_headers(), json={'status': 'superseded'}, timeout=20
    ).raise_for_status()


def queue_assembly_build(order_key, lines):
    """Queue assembly build(s): the bridge appends rows to assembly_builds.csv
    in Sage's Inventory Assemblies Journal import format."""
    _supersede_pending(order_key, 'build_assembly')
    upd_key = f"{order_key[:20]}-asm-{hashlib.sha1(str(lines).encode()).hexdigest()[:8]}"
    # merge-duplicates upserts: re-queueing after a done/error run revives
    # the row (ignore-duplicates would silently drop the resend).
    resp = requests.post(
        _url(),
        headers={**_headers(), 'Prefer': 'resolution=merge-duplicates,return=representation'},
        json=[{
            'order_key': upd_key,
            'job_type': 'build_assembly',
            'status': 'pending',
            'payload': {'parent_order': order_key,
                        'lines': [{'item_id': l['item_id'],
                                   'qty': l['qty'],
                                   'description': l.get('description', '')}
                                  for l in lines]},
        }], timeout=20)
    resp.raise_for_status()
    return upd_key


def get_order_payload(order_key):
    """The order's original 'create' job payload (ship-to, lines w/ prices)."""
    resp = requests.get(
        _url(order_key=f'eq.{order_key}', job_type='eq.create',
             select='payload', limit='1'),
        headers=_headers(), timeout=20)
    resp.raise_for_status()
    rows = resp.json()
    return (rows[0].get('payload') or {}) if rows else {}


def get_order_ship_to(order_key):
    """Ship-to fields from the order's original 'create' job payload."""
    p = get_order_payload(order_key)
    return {'name': p.get('ship_to_name', ''),
            'line1': p.get('ship_to_line1', ''),
            'line2': p.get('ship_to_line2', ''),
            'city': p.get('ship_to_city', ''),
            'state': p.get('ship_to_state', ''),
            'zip': p.get('ship_to_zip', ''),
            'country': p.get('ship_to_country', 'US')}


def queue_invoice(order_key, sage_order_no, lines, freight=None):
    """Queue a Sage sales invoice created from the sales order using the
    packed (shipped) quantities. Invoicing ships the SO - a fully-shipped
    order closes automatically in Sage.
    freight: optional {'amount': float, 'service': str} from a carrier quote."""
    _supersede_pending(order_key, 'create_invoice')
    inv_key = f"{order_key[:20]}-inv-{hashlib.sha1(str(lines).encode()).hexdigest()[:8]}"
    payload = {'sage_order_no': sage_order_no,
               'parent_order': order_key,
               'lines': [{'item_id': l['item_id'],
                          'quantity': l['qty_packed']} for l in lines]}
    if freight and freight.get('amount') is not None:
        payload['freight'] = float(freight['amount'])
        payload['freight_service'] = str(freight.get('service', ''))
    resp = requests.post(
        _url(),
        headers={**_headers(), 'Prefer': 'resolution=merge-duplicates,return=representation'},
        json=[{
            'order_key': inv_key,
            'job_type': 'create_invoice',
            'status': 'pending',
            'payload': payload,
        }], timeout=20)
    resp.raise_for_status()
    return inv_key


def store_order_docs(sage_df, doc_map):
    """Save the source document per order so the packing page can show the
    original paperwork. doc_map: customer_po -> (file_name, pdf_bytes,
    body_text). pdf_bytes is None for plain-email orders (no attachment) —
    the email body text is stored instead."""
    import base64
    rows = []
    for tx in transactions_from_sage_df(sage_df):
        doc = doc_map.get(tx['customer_po'])
        if not doc:
            continue
        file_name = doc[0]
        pdf_bytes = doc[1] if len(doc) > 1 else None
        body_text = doc[2] if len(doc) > 2 else None
        if not pdf_bytes and not body_text:
            continue
        row = {
            'order_key': _order_key(tx),
            'file_name': file_name,
        }
        if pdf_bytes:
            row['pdf_b64'] = base64.b64encode(pdf_bytes).decode()
        if body_text:
            row['body_text'] = body_text
        rows.append(row)
    if not rows:
        return
    requests.post(
        _url(DOCS_TABLE),
        headers={**_headers(), 'Prefer': 'resolution=merge-duplicates'},
        json=rows, timeout=60).raise_for_status()


def get_fedex_profile(customer_id):
    """Saved third-party FedEx billing for a customer -> {'acct','zip'}."""
    resp = requests.get(
        _url(PROFILES_TABLE, customer_id=f'eq.{customer_id}',
             select='acct,zip', limit='1'),
        headers=_headers(), timeout=30)
    resp.raise_for_status()
    rows = resp.json()
    return rows[0] if rows else {}


def save_fedex_profile(customer_id, acct, zip_):
    requests.post(
        _url(PROFILES_TABLE),
        headers={**_headers(), 'Prefer': 'resolution=merge-duplicates'},
        json=[{'customer_id': customer_id, 'acct': acct, 'zip': zip_}],
        timeout=30).raise_for_status()


def delete_fedex_profile(customer_id):
    requests.delete(
        _url(PROFILES_TABLE, customer_id=f'eq.{customer_id}'),
        headers=_headers(), timeout=30).raise_for_status()


def get_item_descriptions():
    """Ratech (Sage) item descriptions synced by the bridge.
    Returns {ITEM_ID_UPPER: description}; empty when unconfigured or the
    table hasn't been created/synced yet. Paginates — PostgREST caps a
    plain GET at 1000 rows and the table holds 2200+."""
    if not is_configured():
        return {}
    out = {}
    offset = 0
    while True:
        resp = requests.get(
            _url(ITEMS_TABLE, select='item_id,description',
                 limit='1000', offset=str(offset)),
            headers=_headers(), timeout=30)
        if resp.status_code >= 400:
            return {}
        rows = resp.json()
        for r in rows:
            if r.get('item_id'):
                out[str(r['item_id']).strip().upper()] = str(r.get('description') or '')
        if len(rows) < 1000:
            return out
        offset += 1000


def get_item_aliases():
    """ShipStation SKU -> Sage item_id aliases (marketplace SKUs sometimes
    don't match Sage item IDs). Returns {ALIAS_UPPER: item_id}; empty when
    unconfigured or the table hasn't been created yet."""
    if not is_configured():
        return {}
    resp = requests.get(
        _url(ALIASES_TABLE, select='alias,item_id'),
        headers=_headers(), timeout=30)
    if resp.status_code >= 400:
        return {}
    return {str(r['alias']).strip().upper(): str(r['item_id']).strip()
            for r in resp.json() if r.get('alias')}


def get_order_doc(order_key):
    """Fetch the stored source document for a packing order."""
    resp = requests.get(
        _url(DOCS_TABLE, order_key=f'eq.{order_key}',
             select='file_name,pdf_b64,body_text', limit='1'),
        headers=_headers(), timeout=30)
    resp.raise_for_status()
    rows = resp.json()
    return rows[0] if rows else {}


def queue_inventory_adjustment(item_id, qty_delta, reason):
    """Queue a Sage inventory adjustment journal row for one item
    (+/- on-hand delta). Each request is a distinct job."""
    import uuid
    key = f"adj-{uuid.uuid4().hex[:16]}"
    resp = requests.post(
        _url(),
        headers={**_headers(), 'Prefer': 'resolution=ignore-duplicates,return=representation'},
        json=[{
            'order_key': key,
            'job_type': 'adjust_inventory',
            'status': 'pending',
            'payload': {'lines': [{'item_id': item_id,
                                   'qty': qty_delta,
                                   'reason': reason}]},
        }], timeout=20)
    resp.raise_for_status()
    return key


def queue_qty_update(order_key, sage_order_no, lines):
    """Queue a Sage-side quantity update for a short-packed order."""
    import hashlib as _h
    _supersede_pending(order_key, 'qty_update')
    upd_key = f"{order_key[:20]}-upd-{_h.sha1(str(lines).encode()).hexdigest()[:8]}"
    resp = requests.post(
        _url(),
        headers={**_headers(), 'Prefer': 'resolution=merge-duplicates,return=representation'},
        json=[{
            'order_key': upd_key,
            'job_type': 'qty_update',
            'status': 'pending',
            'payload': {'sage_order_no': sage_order_no,
                        'parent_order': order_key,
                        'lines': [{'item_id': l['item_id'],
                                   'quantity': l['qty_packed']} for l in lines]},
        }], timeout=20)
    resp.raise_for_status()
    return upd_key


def queue_po_lookup(po_number):
    """Queue a PO lookup job; the bridge fills the row's payload with the
    Sage purchase order's lines (item_id, description, qty) + vendor/date."""
    import uuid
    key = f"pol-{po_number}-{uuid.uuid4().hex[:8]}"
    resp = requests.post(
        _url(),
        headers={**_headers(), 'Prefer': 'resolution=ignore-duplicates,return=representation'},
        json=[{
            'order_key': key,
            'job_type': 'po_lookup',
            'status': 'pending',
            'payload': {'po_number': po_number},
        }], timeout=20)
    resp.raise_for_status()
    return key


def get_queue_job(order_key):
    """Fetch a single queue row by order_key (status + payload + error)."""
    resp = requests.get(
        _url(select='order_key,status,error,payload',
             order_key=f'eq.{order_key}', limit='1'),
        headers=_headers(), timeout=20)
    resp.raise_for_status()
    rows = resp.json()
    return rows[0] if rows else None


def get_order_queue_state(order_key):
    """Active bridge jobs belonging to an order (invoices, assembly builds).

    Invoice/build job keys share the parent key's first 20 chars
    ('<key20>-inv-<hash>' / '-asm-<hash>'), so match by prefix. The packing
    page uses this to explain why a fully-shipped order is still waiting."""
    resp = requests.get(
        _url(order_key=f'like.{order_key[:20]}*',
             job_type='in.(create_invoice,build_assembly)',
             select='job_type,status,error,created_at',
             order='created_at.desc', limit='10'),
        headers=_headers(), timeout=20)
    resp.raise_for_status()
    return resp.json()


# ---- Bridge pause switch ----

def get_bridge_control():
    """Single bridge_control row: paused flag (set by the app) plus the
    bridge's own bridge_state/bridge_seen_at. None when unconfigured or
    the table hasn't been created yet."""
    if not is_configured():
        return None
    resp = requests.get(
        _url(CONTROL_TABLE, id='eq.1', limit='1',
             select='paused,paused_by,paused_at,bridge_state,bridge_seen_at'),
        headers=_headers(), timeout=10)
    if resp.status_code >= 400:
        return None
    rows = resp.json()
    return rows[0] if rows else {'paused': False}


def set_bridge_paused(paused, by=''):
    """Ask the bridge to release (paused=True) or reopen its Sage session."""
    h = _headers()
    h['Prefer'] = 'resolution=merge-duplicates'
    resp = requests.post(
        _url(CONTROL_TABLE, on_conflict='id'), headers=h,
        json=[{'id': 1, 'paused': bool(paused), 'paused_by': by or None,
               'paused_at': datetime.utcnow().isoformat() + 'Z'}],
        timeout=10)
    resp.raise_for_status()

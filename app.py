import streamlit as st
import os
import re
import json
import hashlib
from dotenv import load_dotenv
import pandas as pd
from io import StringIO
from vision_processor import VisionProcessor, parse_order_text, parse_packing_slip_text
from email_inbox import (list_unseen_orders, fetch_pdf_from_message,
                         fetch_body_from_message, send_email, extract_email_address,
                         mark_as_read)
from email.utils import parsedate_to_datetime
from shipstation import (list_orders as ss_list_orders,
                         list_stores as ss_list_stores,
                         list_carriers as ss_list_carriers,
                         list_services as ss_list_services,
                         list_packages as ss_list_packages,
                         list_packages_v2 as ss_list_packages_v2,
                         create_label as ss_create_label,
                         mark_as_shipped as ss_mark_as_shipped,
                         label_pdf_bytes, label_error_message, order_web_url,
                         order_channel as ss_order_channel)
from sage_queue import (is_configured as sage_queue_configured,
                        queue_orders as sage_queue_push,
                        queue_status as sage_queue_status,
                        create_open_orders, list_open_orders,
                        update_packed, queue_invoice,
                        queue_assembly_build, delete_open_order,
                        queue_order_void, queue_inventory_adjustment,
                        note_line_adjustment, transactions_from_sage_df,
                        get_order_ship_to, get_order_payload,
                        store_order_docs, get_order_doc,
                        get_fedex_profile, save_fedex_profile,
                        delete_fedex_profile, get_item_descriptions,
                        get_item_aliases,
                        queue_po_lookup, get_queue_job,
                        get_order_queue_state,
                        get_bridge_control, set_bridge_paused)
from fedex import (is_configured as fedex_configured,
                   get_rates as fedex_get_rates,
                   validate_address as fedex_validate_address,
                   create_shipment as fedex_create_shipment)
import streamlit.components.v1 as components

load_dotenv()

# Streamlit Cloud dashboard secrets live in st.secrets but are not reliably
# injected into os.environ - copy them in so every os.getenv() works.
try:
    for _k, _v in st.secrets.items():
        if isinstance(_v, str) and _k not in os.environ:
            os.environ[_k] = _v
        elif isinstance(_v, dict):  # keys nested one level under a [section]
            for _k2, _v2 in _v.items():
                if isinstance(_v2, str) and _k2 not in os.environ:
                    os.environ[_k2] = _v2
except Exception:
    pass

st.set_page_config(
    page_title="Ratech Order Management",
    page_icon="📦",
    layout="wide",
    initial_sidebar_state="expanded"
)

# ---- App-wide styling ----
st.markdown("""
<style>
    .block-container { padding-top: 1.5rem; }
    .ratech-header {
        padding: 1.1rem 1.5rem;
        background: linear-gradient(135deg, #16324F 0%, #2460A7 100%);
        border-radius: 12px;
        margin-bottom: 1.25rem;
    }
    .ratech-header h1 {
        color: #ffffff; margin: 0; font-size: 1.8rem; font-weight: 700;
    }
    .ratech-header p {
        color: #bcd4ea; margin: 0.2rem 0 0 0; font-size: 0.95rem;
    }
    .stMetric {
        background: #F5F7FA;
        border-radius: 10px;
        padding: 0.6rem 1rem;
    }
    /* Yellow-tint order cards flagged as multi-item or shared-address (key="ocm_*") */
    div[class*="st-key-ocm_"] {
        background-color: #FFF3B0 !important;
        border-color: #E8C800 !important;
    }
</style>
""", unsafe_allow_html=True)

st.markdown("""
<div class="ratech-header">
    <h1>📦 Ratech Order Management</h1>
    <p>PDF &amp; ShipStation orders &rarr; validate &rarr; Sage 50 sales orders</p>
</div>
""", unsafe_allow_html=True)

# Session state defaults
for _k, _v in (('invoices', []), ('inbox_items', []), ('loaded_uids', set()),
               ('ss_orders', []), ('loaded_ss', set()), ('ss_store_map', {}),
               ('ss_carriers', []), ('ss_labels', {}), ('ss_opts_cache', {}),
               ('ss_selected', set()), ('ss_batch_pdf', None), ('ss_batch_results', []),
               ('upload_version', 0), ('user', None)):
    if _k not in st.session_state:
        st.session_state[_k] = _v

ALL_PAGES = ["Order Processing", "Create Invoices", "Inventory", "Customers",
             "Inventory Management", "Settings"]


def get_users():
    """Configured user accounts: {username: {password|password_hash, name, pages}}.

    Sources (first match wins):
      - Streamlit secrets: [users.username] table
      - USERS_JSON env var (local dev)
    If none configured, the app runs open (no login screen).
    """
    try:
        users = st.secrets.get('users')
        if users:
            result = {}
            for u, v in dict(users).items():
                # Support both [users.name] tables and `name = "password"` shorthand
                if isinstance(v, str):
                    result[u] = {'password': v}
                else:
                    result[u] = dict(v)
            return result
    except Exception:
        pass
    raw = os.getenv('USERS_JSON')
    if raw:
        try:
            return json.loads(raw)
        except Exception:
            pass
    return {}


def check_login(username, password):
    """Return a user dict on success, else None. Supports plaintext
    'password' or sha256 'password_hash' in the user record."""
    u = get_users().get(username)
    if not u:
        return None
    stored_hash = str(u.get('password_hash', '')).strip().lower()
    if stored_hash:
        ok = hashlib.sha256(password.encode()).hexdigest() == stored_hash
    else:
        ok = str(u.get('password', '')) == password and password != ''
    if not ok:
        return None
    return {
        'username': username,
        'name': u.get('name', username),
        'pages': [p for p in (
            {'Open Sales Orders': 'Create Invoices'}.get(p, p)
            for p in u.get('pages', ALL_PAGES))
            if p in ALL_PAGES] or ALL_PAGES,
    }


def render_pdf_images(pdf_bytes):
    """Render PDF pages to PNG images using PyMuPDF (already used for OCR)."""
    try:
        import fitz
        doc = fitz.open(stream=pdf_bytes, filetype='pdf')
        imgs = []
        for page in doc:
            pix = page.get_pixmap(dpi=150)
            imgs.append(pix.tobytes('png'))
        doc.close()
        return imgs
    except Exception as e:
        print(f"PDF preview render failed: {e}")
        return []


CUSTOMERS_CSV = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'customers.csv')
CUSTOMER_COLS = ['Customer Number', 'Customer Name', 'Aliases', 'Their Code For Us']


def load_customers():
    """Load the customer-name -> Sage customer number mapping table.

    Prefers the CUSTOMERS_CSV secret (survives redeploys, not committed to
    the repo); falls back to a local customers.csv file for development."""
    text = os.getenv('CUSTOMERS_CSV')
    try:
        if text:
            df = pd.read_csv(StringIO(text), dtype=str).fillna('')
        elif os.path.exists(CUSTOMERS_CSV):
            df = pd.read_csv(CUSTOMERS_CSV, dtype=str).fillna('')
        else:
            return pd.DataFrame(columns=CUSTOMER_COLS)
        for c in CUSTOMER_COLS:
            if c not in df.columns:
                df[c] = ''
        return df[CUSTOMER_COLS]
    except Exception:
        pass
    return pd.DataFrame(columns=CUSTOMER_COLS)


def _package_options(ss_key, ss_secret, carrier_code):
    """name -> (package_code, dims) for a carrier's standard packages plus the
    account's custom package types (v2 API, which exposes names + sizes)."""
    opts = {}
    try:
        pkgs = st.session_state.ss_opts_cache.get(carrier_code + '_pkg')
        if pkgs is None:
            pkgs = ss_list_packages(ss_key, ss_secret, carrier_code)
            st.session_state.ss_opts_cache[carrier_code + '_pkg'] = pkgs
        for p in pkgs:
            _d = p.get('dimensions') or {}
            _dims = ({'units': 'inches', 'length': _d.get('length'),
                      'width': _d.get('width'), 'height': _d.get('height')}
                     if _d else None)
            opts[p.get('name', p.get('code'))] = (p.get('code'), _dims)
    except Exception:
        pass
    v2k = os.getenv('SHIPSTATION_V2_API_KEY')
    if v2k:
        try:
            cust = st.session_state.ss_opts_cache.get('_v2_pkgs')
            if cust is None:
                cust = ss_list_packages_v2(v2k)
                st.session_state.ss_opts_cache['_v2_pkgs'] = cust
            for p in cust:
                d = p.get('dimensions') or {}
                dims = {'units': 'inches', 'length': d.get('length'),
                        'width': d.get('width'), 'height': d.get('height')}
                opts[p.get('name') or p.get('package_code') or '?'] = ('package', dims)
        except Exception:
            pass
    # packages.csv / PACKAGES_CSV fallback - 'axbxc' keys carry the dims.
    for _dk, _nm in custom_package_names().items():
        try:
            _l, _w2, _h = (float(p) for p in _dk.split('x'))
        except (ValueError, TypeError):
            continue
        opts.setdefault(_nm, ('package', {'units': 'inches', 'length': _l,
                                          'width': _w2, 'height': _h}))
    return opts


PACKAGES_CSV = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'packages.csv')


def _dims_key(l, w, h):
    """Normalize three box sides to a sorted 'axbxc' key so 5x7x7 and
    7x7x5 match the same custom package."""
    try:
        dims = sorted(round(float(x), 2) for x in (l, w, h) if x not in (None, ''))
    except (TypeError, ValueError):
        return ''
    return 'x'.join(f'{d:g}' for d in dims) if len(dims) == 3 else ''


def custom_package_names():
    """dims-key -> ShipStation custom package name.

    The v1 API never exposes custom package names (an order only carries
    'package' + dimensions), so resolve names via the v2 API when
    SHIPSTATION_V2_API_KEY is set, else the PACKAGES_CSV secret / local
    packages.csv ('dimensions,name'). Cached per session."""
    cached = st.session_state.get('_custom_pkg_names')
    if cached is not None:
        return cached
    names = {}
    v2_key = os.getenv('SHIPSTATION_V2_API_KEY')
    if v2_key:
        try:
            for p in ss_list_packages_v2(v2_key):
                d = p.get('dimensions') or {}
                k = _dims_key(d.get('length'), d.get('width'), d.get('height'))
                n = p.get('name') or p.get('package_code')
                if k and n:
                    names[k] = str(n)
        except Exception:
            pass
    text = os.getenv('PACKAGES_CSV')
    try:
        if text:
            df = pd.read_csv(StringIO(text), dtype=str).fillna('')
        elif os.path.exists(PACKAGES_CSV):
            df = pd.read_csv(PACKAGES_CSV, dtype=str).fillna('')
        else:
            df = None
        if df is not None:
            for _, row in df.iterrows():
                parts = re.split(r'[x\u00d7,\s]+', str(row.iloc[0]).strip())
                k = _dims_key(*parts[:3]) if len(parts) >= 3 else ''
                if k and str(row.iloc[1]).strip():
                    names[k] = str(row.iloc[1]).strip()
    except Exception:
        pass
    st.session_state['_custom_pkg_names'] = names
    return names


def guess_customer(text, channel=''):
    """Return the Sage customer number whose alias OR name appears in the
    given text. Channel (filename + sender) is checked first — a PO's
    bill-to block can print a different customer's name (e.g. a Ford PO
    that says 'RMS' should resolve to the sender's customer, not the
    bill-to text). The full text is trimmed to the header: a line item
    like 'Ford Racing ...' deep in the document would otherwise match
    Ford's alias on a competitor's PO."""
    for src in (channel, (text or '')[:2000]):
        tl = (src or '').lower()
        if not tl:
            continue
        for _, row in load_customers().iterrows():
            terms = str(row.get('Aliases', '')).split(';')
            terms.append(str(row.get('Customer Name', '')))
            for term in terms:
                term = term.strip().lower()
                # Word boundaries: bare substring matching lets a short alias
                # like "rms" hit inside "terms"/"forms" and pick the wrong customer.
                if term and re.search(r'\b' + re.escape(term) + r'\b', tl):
                    return str(row.get('Customer Number', '')).strip()
    return ''


def cred_source(name):
    """Where a credential is actually coming from: 'secrets' (permanent),
    'env' (.env file - wiped on redeploy), or None."""
    try:
        if name in st.secrets:
            return 'secrets'
    except Exception:
        pass
    return 'env' if os.getenv(name) else None


def cred_status_caption(name, label):
    src = cred_source(name)
    if src == 'secrets':
        st.success(f"✅ {label} configured (Streamlit secrets - permanent)")
    elif src == 'env':
        st.warning(f"⚠️ {label} configured via .env only - will be lost on reboot. "
                   "Add it to Streamlit secrets.")
    else:
        st.info(f"ℹ️ {label} not configured")


def bump_editor(inv):
    """Rebase the card's data_editor onto the current df.

    data_editor keeps the user's edits as a diff over the df it was first
    given. When code (not the user) changes inv['df'], the old widget
    state would restore stale values - so rotate the widget key (fresh
    editor) AND point its input at the updated df. Always rebase on a
    stable df: feeding the edited result back as `data` under the same
    key re-inits the widget and swallows the user's next cell edit."""
    inv['editor_version'] = inv.get('editor_version', 0) + 1
    inv['editor_input'] = inv['df']


def resolve_vendor(inv):
    """Ensure the order's Vendor column holds a Sage customer number.
    Orders loaded before a number was entered keep the raw parsed vendor
    text (e.g. 'RAT RATECH'); re-run alias matching on the document text
    so the number fills in without re-loading the order."""
    df = inv.get('df')
    if df is None or df.empty or 'Vendor' not in df.columns:
        return
    cust_numbers = {str(n) for n in load_customers()['Customer Number']
                    if str(n).strip()}
    vendor_col = df['Vendor']
    if isinstance(vendor_col, pd.DataFrame):
        vendor_col = vendor_col.iloc[:, 0]
    vend = [v for v in vendor_col.dropna().astype(str).unique() if v.strip()]
    if vend and all(v in cust_numbers for v in vend):
        return
    if inv.get('ship_info'):
        # ShipStation/channel orders: the customer is determined by the
        # sales channel, never the order content. The order JSON embeds
        # item names like 'Ford Racing ...' that false-match customer
        # aliases when guessing from raw text.
        return
    gc = guess_customer(inv.get('extracted_text') or '',
                        f"{inv.get('name', '')}\n{(inv.get('email') or {}).get('sender', '')}")
    if gc:
        df['Vendor'] = gc
        inv['customer'] = gc
        # Rebase: the editor mounts fresh on the updated df next render
        # (the triggering cell edit is already persisted in inv['df']).
        bump_editor(inv)


EMAIL_RULES_CSV = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'email_rules.csv')


def load_email_rules():
    """Sender address/domain -> 'order' or 'ignore', learned from user triage.

    Baseline rules can be seeded via the EMAIL_RULES_CSV secret; learned
    rules are appended to a local file (not committed to the repo)."""
    text = os.getenv('EMAIL_RULES_CSV')
    try:
        if text:
            df = pd.read_csv(StringIO(text), dtype=str).fillna('')
        elif os.path.exists(EMAIL_RULES_CSV):
            df = pd.read_csv(EMAIL_RULES_CSV, dtype=str).fillna('')
        else:
            return {}
        return {str(r['Sender']).strip().lower(): str(r['Classification']).strip().lower()
                for _, r in df.iterrows() if str(r.get('Sender', '')).strip()}
    except Exception:
        pass
    return {}


def save_email_rule(sender_header, classification):
    """Remember how a sender was triaged so future mail is pre-classified."""
    addr = extract_email_address(sender_header).lower()
    if not addr:
        return
    rules = load_email_rules()
    rules[addr] = classification
    try:
        pd.DataFrame([{'Sender': k, 'Classification': v}
                      for k, v in sorted(rules.items())]).to_csv(EMAIL_RULES_CSV, index=False)
    except Exception as e:
        print(f"Could not save email rules: {e}")


def _email_accounts():
    """Configured mailboxes to scan. Primary account uses EMAIL_*; extra
    mailboxes use EMAIL_USER2/EMAIL_PASSWORD2 (and so on) with optional
    EMAIL_HOST2/EMAIL_PORT2 overrides falling back to the primary's."""
    base_host = os.getenv('EMAIL_HOST', 'imap.mail.yahoo.com')
    base_port = os.getenv('EMAIL_PORT', '993')
    accts = []
    for i in range(1, 6):
        s = '' if i == 1 else str(i)
        u, p = os.getenv(f'EMAIL_USER{s}'), os.getenv(f'EMAIL_PASSWORD{s}')
        if u and p:
            accts.append({'host': os.getenv(f'EMAIL_HOST{s}', base_host),
                          'port': os.getenv(f'EMAIL_PORT{s}', base_port),
                          'user': u, 'password': p})
    return accts


def classify_email(item, rules):
    """Return 'order', 'ignore' or 'unknown' for an inbox item."""
    addr = extract_email_address(item.get('sender', '')).lower()
    domain = addr.split('@')[-1]
    if addr in rules:
        return rules[addr]
    if domain in rules:
        return rules[domain]
    subj = item.get('subject', '')
    if re.search(r'(?i)\border\b|purchase order|p\.?\s?o\.?\s*#', subj):
        return 'order'
    if guess_customer(item.get('sender', '') + ' ' + subj):
        return 'order'
    return 'unknown'


def save_env_vars(pairs):
    """Update or add keys in the .env file."""
    env_file = ".env"
    lines = []
    if os.path.exists(env_file):
        with open(env_file, 'r') as f:
            lines = f.readlines()
    for key, value in pairs.items():
        updated = False
        new_lines = []
        for line in lines:
            if line.startswith(f'{key}='):
                new_lines.append(f'{key}={value}\n')
                updated = True
            else:
                new_lines.append(line)
        if not updated:
            new_lines.append(f'{key}={value}\n')
        lines = new_lines
    with open(env_file, 'w') as f:
        f.writelines(lines)
    load_dotenv(override=True)


def build_invoice(pdf_bytes, pdf_name, doc_key, email_meta=None):
    """Extract text and parse a PDF into an invoice dict for the queue."""
    inv = {
        'key': doc_key,
        'name': pdf_name,
        'pdf_bytes': pdf_bytes,
        'pdf_images': render_pdf_images(pdf_bytes),
        'raw_csv_df': None,
        'extracted_text': None,
        'df': None,
        'customer': '',
        'email': email_meta,      # {'uid','subject','sender','date'} when loaded from inbox
        'confirmed': False,
    }
    st.success(f"Loaded: {pdf_name}")

    # Get Google credentials from environment
    google_credentials = os.getenv('GOOGLE_CREDENTIALS')

    if not google_credentials:
        st.warning("Google Cloud credentials not configured. Please add them in Settings.")
        st.info("Using placeholder mode for demo purposes")
        extracted_text = "Sample extracted text from PDF\nItem 1: Widget A - $10.00\nItem 2: Widget B - $20.00"
    else:
        with st.spinner(f"Extracting text from {pdf_name}..."):
            try:
                processor = VisionProcessor(credentials_json=google_credentials)
                extracted_text = processor.extract_text_from_bytes(pdf_bytes, file_type='pdf')
            except Exception as e:
                st.error(f"Error processing {pdf_name}: {str(e)}")
                extracted_text = ""
    inv['extracted_text'] = extracted_text

    # Parse order data
    with st.spinner(f"Parsing {pdf_name}..."):
        gemini_key = os.getenv('GEMINI_API_KEY')
        order_items = parse_order_text(extracted_text, gemini_api_key=gemini_key)

        if order_items:
            df = pd.DataFrame(order_items)
            # Reorder columns for better display
            cols = ['Purchase Order Number', 'Date of Order', 'Ship By Date', 'Ship To', 'Invoice Address', 'Vendor', 'Shipping Instructions', 'Comments', 'Inventory Item', 'Description', 'Quantity', 'Unit Price', 'Total']
            cols = [col for col in cols if col in df.columns]
            df = df[cols]
            st.success(f"✅ {pdf_name}: parsed {len(order_items)} item(s)")
        else:
            st.warning(f"⚠️ {pdf_name}: could not automatically parse - enter data manually below.")
            df = pd.DataFrame(columns=["Purchase Order Number", "Date of Order", "Ship By Date", "Ship To", "Invoice Address", "Vendor", "Shipping Instructions", "Comments", "Inventory Item", "Description", "Quantity", "Unit Price", "Total"])
            df.loc[0] = [""] * len(df.columns)

    inv['df'] = df
    # Auto-assign Sage customer number when a known customer is detected
    gc = guess_customer(extracted_text, pdf_name)
    if gc and 'Vendor' in inv['df'].columns:
        inv['df']['Vendor'] = gc
        inv['customer'] = gc
    return inv


def _apply_email_date(df, email_meta):
    """Fill empty Date of Order from the email's sent date."""
    if not email_meta or not email_meta.get('date'):
        return df
    if 'Date of Order' not in df.columns:
        return df
    if not (df['Date of Order'].astype(str).str.strip() == '').all():
        return df
    try:
        df['Date of Order'] = parsedate_to_datetime(email_meta['date']).strftime('%m/%d/%Y')
    except Exception:
        pass
    return df


def build_text_invoice(text, name, doc_key, email_meta=None):
    """Build a queue entry from plain email body text (no PDF attachment)."""
    inv = {
        'key': doc_key,
        'name': name,
        'pdf_bytes': None,
        'pdf_images': [],
        'raw_csv_df': None,
        'extracted_text': text,
        'df': None,
        'customer': '',
        'email': email_meta,
        'confirmed': False,
    }
    with st.spinner(f"Parsing {name}..."):
        order_items = parse_order_text(text, gemini_api_key=os.getenv('GEMINI_API_KEY'))
        if order_items:
            df = pd.DataFrame(order_items)
            cols = ['Purchase Order Number', 'Date of Order', 'Ship By Date', 'Ship To', 'Invoice Address', 'Vendor', 'Shipping Instructions', 'Comments', 'Inventory Item', 'Description', 'Quantity', 'Unit Price', 'Total']
            cols = [col for col in cols if col in df.columns]
            df = df[cols]
            st.success(f"✅ {name}: parsed {len(order_items)} item(s)")
        else:
            st.warning(f"⚠️ {name}: could not automatically parse - enter data manually below.")
            df = pd.DataFrame(columns=["Purchase Order Number", "Date of Order", "Ship By Date", "Ship To", "Invoice Address", "Vendor", "Shipping Instructions", "Comments", "Inventory Item", "Description", "Quantity", "Unit Price", "Total"])
            df.loc[0] = [""] * len(df.columns)
    inv['df'] = _apply_email_date(df, email_meta)
    gc = guess_customer(text, f"{name}\n{(email_meta or {}).get('sender', '')}")
    if gc and 'Vendor' in inv['df'].columns:
        inv['df']['Vendor'] = gc
        inv['customer'] = gc
    return inv


def parse_shipstation_csv(raw_bytes):
    """Map a ShipStation order-items CSV export to Sage 50 sales order rows."""
    src = pd.read_csv(StringIO(raw_bytes.decode('utf-8-sig', errors='replace')),
                      dtype=str).fillna('')
    order_col = 'Order #' if 'Order #' in src.columns else src.columns[0]
    order_counts = src[order_col].astype(str).str.strip().value_counts()
    item_aliases = get_item_aliases()
    rows = []
    for _, r in src.iterrows():
        order_num = str(r.get(order_col, '')).strip()
        multi_line = order_counts.get(order_num, 0) > 1
        # Amazon order IDs look like 114-3315411-3045845; eBay like 17-15192-30111
        if re.match(r'^\d{3}-\d{7}-\d{7}$', order_num):
            channel = 'Amazon'
        elif re.match(r'^\d{2}-\d{5}-\d{5}$', order_num):
            channel = 'eBay'
        else:
            channel = 'ShipStation'
        qty_str = str(r.get('Quantity', '')).strip()
        total_str = str(r.get('Order Total', '')).strip()
        # Amazon listings carry an 'AM' SKU prefix; Sage items use 'ATV'
        item_sku = str(r.get('Item SKU', '')).strip()
        if channel == 'Amazon':
            item_sku = re.sub(r'^AM', 'ATV', item_sku)
        item_sku = item_aliases.get(item_sku.upper(), item_sku)
        # Column H (Order Total) is the line amount; derive unit price so
        # Quantity x Unit Price = Total stays consistent
        unit_price = ''
        try:
            q = float(qty_str)
            t = float(total_str)
            if q:
                unit_price = round(t / q, 4)
        except (ValueError, TypeError):
            pass
        rows.append({
            'Purchase Order Number': order_num,
            'Date of Order': str(r.get('Order Date', '')).strip(),
            'Ship By Date': str(r.get('Ship Date', '')).strip(),
            'Ship To': str(r.get('Recipient', '')).strip(),
            'Invoice Address': '',
            'Vendor': guess_customer(channel),
            'Shipping Instructions': str(r.get('Service', '')).strip(),
            'Comments': (f"{channel} order via ShipStation | Batch: {r.get('Batch', '')}"
                         + (" | NOTE: multi-line order - Order Total may be the order's grand total, verify line pricing"
                            if multi_line else "")),
            'Inventory Item': item_sku,
            'Description': str(r.get('Item Name', '')).strip(),
            'Quantity': qty_str,
            'Unit Price': unit_price,
            'Total': total_str,
        })
    return pd.DataFrame(rows), src


def build_csv_invoice(file_bytes, file_name, doc_key):
    """Build a queue entry from a ShipStation (or other) CSV export."""
    inv = {
        'key': doc_key,
        'name': file_name,
        'pdf_bytes': None,
        'pdf_images': [],
        'raw_csv_df': None,
        'extracted_text': file_bytes.decode('utf-8-sig', errors='replace'),
        'df': None,
        'customer': '',
        'email': None,
        'confirmed': False,
    }
    with st.spinner(f"Parsing {file_name}..."):
        try:
            df, src = parse_shipstation_csv(file_bytes)
            inv['raw_csv_df'] = src
            inv['df'] = df
            # If every row resolved to the same Sage customer, show it in the selector
            vendors = [v for v in df.get('Vendor', pd.Series(dtype=str)).unique() if str(v).strip()]
            if len(vendors) == 1:
                inv['customer'] = vendors[0]
            st.success(f"✅ {file_name}: {len(df)} line item(s) imported")
        except Exception as e:
            st.error(f"Error parsing {file_name}: {e}")
            inv['df'] = pd.DataFrame(columns=["Purchase Order Number", "Date of Order", "Ship By Date", "Ship To", "Invoice Address", "Vendor", "Shipping Instructions", "Comments", "Inventory Item", "Description", "Quantity", "Unit Price", "Total"])
    return inv

def _fmt_ss_date(value):
    """ShipStation ISO date '2026-10-12T13:00:00.0000000' -> '10/12/2026'."""
    if not value:
        return ''
    m = re.match(r'(\d{4})-(\d{2})-(\d{2})', str(value))
    return f"{int(m.group(2))}/{int(m.group(3))}/{int(m.group(1))}" if m else str(value)


def build_shipstation_order_invoice(order, doc_key, store_map=None):
    """Map a ShipStation API order to a queue invoice dict."""
    channel = ss_order_channel(order, store_map)
    num = str(order.get('orderNumber') or '')
    ship_to = order.get('shipTo') or {}
    ship_str = ', '.join(x for x in [
        ship_to.get('name'),
        ship_to.get('street1'),
        ship_to.get('street2'),
        ' '.join(p for p in [ship_to.get('city'), ship_to.get('state'),
                             ship_to.get('postalCode')] if p),
    ] if x)
    item_aliases = get_item_aliases()
    rows = []
    for it in (order.get('items') or []):
        qty = it.get('quantity') or 0
        try:
            qty_f = float(qty)
        except (TypeError, ValueError):
            qty_f = 0.0
        try:
            price_f = float(it.get('unitPrice'))
        except (TypeError, ValueError):
            price_f = None
        # Amazon listings carry an 'AM' SKU prefix; Sage items use 'ATV'
        sku = str(it.get('sku') or '').strip()
        if channel == 'Amazon':
            sku = re.sub(r'^AM', 'ATV', sku)
        sku = item_aliases.get(sku.upper(), sku)
        rows.append({
            'Purchase Order Number': num,
            'Date of Order': _fmt_ss_date(order.get('orderDate')),
            'Ship By Date': _fmt_ss_date(order.get('shipByDate') or order.get('shipDate')),
            'Ship To': ship_str,
            'Invoice Address': '',
            'Vendor': guess_customer(channel),
            'Shipping Instructions': order.get('requestedShippingService')
                                     or order.get('serviceCode') or '',
            'Comments': f"{channel} order via ShipStation API | status: {order.get('orderStatus', '')}",
            'Inventory Item': sku,
            'Description': str(it.get('name') or '').strip(),
            'Quantity': qty,
            'Unit Price': price_f if price_f is not None else '',
            'Total': round(qty_f * price_f, 2) if price_f is not None else '',
        })
    df = pd.DataFrame(rows, columns=[
        "Purchase Order Number", "Date of Order", "Ship By Date", "Ship To",
        "Invoice Address", "Vendor", "Shipping Instructions", "Comments",
        "Inventory Item", "Description", "Quantity", "Unit Price", "Total"])
    vendors = [v for v in df['Vendor'].unique() if str(v).strip()] if not df.empty else []
    return {
        'key': doc_key,
        'name': f"ShipStation order {num}",
        'pdf_bytes': None,
        'pdf_images': [],
        'raw_csv_df': None,
        'extracted_text': json.dumps(order, indent=2, default=str)[:20000],
        'df': df,
        'customer': vendors[0] if len(vendors) == 1 else '',
        'email': None,
        'confirmed': False,
        'ship_info': {
            'ship_to': ship_str,
            'requested': order.get('requestedShippingService'),
            'carrier': order.get('carrierCode'),
            'service': order.get('serviceCode'),
            'package': order.get('packageCode'),
            'dimensions': order.get('dimensions'),
            'weight': order.get('weight'),
        },
    }


# Sage 50 2019 US "Sales Order Journal" import template - column layout matches
# the company's own SO.CSV export exactly (verified against a real export).
SAGE_SO_COLUMNS = [
    'Customer ID', 'Customer Name', 'Sales Order/Proposal #', 'Date', 'Ship By', 'Proposal',
    'Proposal Accepted', 'Closed', 'Quote #', 'Drop Ship', 'Ship to Name',
    'Ship to Address-Line One', 'Ship to Address-Line Two', 'Ship to City',
    'Ship to State', 'Ship to Zipcode', 'Ship to Country', 'Customer PO',
    'Ship Via', 'Discount Amount', 'Displayed Terms', 'Sales Representative ID',
    'Accounts Receivable Account', 'Sales Tax ID', 'Invoice Note',
    'Note Prints After Line Items', 'Statement Note',
    'Stmt Note Prints Before Ref', 'Internal Note', 'Number of Distributions',
    'SO/Proposal Distribution', 'Quantity', 'Item ID', 'Description',
    'G/L Account', 'Unit Price', 'Tax Type', 'UPC / SKU', 'Weight', 'U/M ID',
    'U/M No. of Stocking Units', 'Stocking Quantity', 'Stocking Unit Price',
    'Amount', 'Job ID', 'Sales Tax Agency ID',
]


def build_pick_list_pdf(orders):
    """Printable pick list - all orders combined on one continuous sheet,
    since the batch posts to Sage as a single sales order. Lines stay in
    original order with a blank 'Packed' column the packager writes on.
    orders = [(name, df), ...]"""
    from fpdf import FPDF

    def t(v):
        return str(v if v is not None else '').encode('latin-1', 'replace').decode('latin-1')

    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()
    widths = [42, 92, 20, 22]

    def header_row():
        pdf.set_font('helvetica', 'B', 9)
        for h, w in zip(['Item', 'Description', 'Qty', 'Packed'], widths):
            pdf.cell(w, 7, h, border=1)
        pdf.ln()

    header_row()
    for name, df in orders:
        if df is None or df.empty:
            continue
        for _, r in df.iterrows():
            if pdf.get_y() > pdf.page_break_trigger - 10:
                pdf.add_page()
                header_row()
            pdf.cell(widths[0], 7, t(r.get('Inventory Item', ''))[:24], border=1)
            pdf.cell(widths[1], 7, t(r.get('Description', ''))[:38], border=1)
            pdf.cell(widths[2], 7, t(r.get('Quantity', '')), border=1)
            pdf.cell(widths[3], 7, '', border=1)
            pdf.ln()
    return bytes(pdf.output())


def _csv_safe(v):
    """Make a field safe for Sage's line-based CSV import: collapse
    newlines and neutralize embedded double quotes (9" -> 9in)."""
    s = ' '.join(str(v).split())
    s = re.sub(r'(\d)"', r'\1in', s)
    return s.replace('"', "'")


def _split_ship_to(text):
    """Split a multiline ship-to blob into Sage's address fields.
    Layout: name / address line(s) / 'City, ST ZIP' (last line)."""
    lines = [l.strip() for l in str(text or '').split('\n') if l.strip()]
    name = l1 = l2 = city = state = zipc = ''
    if lines:
        name = lines[0]
        m = re.match(r'^(.*?),?\s+([A-Z]{2})\s+(\d{5}(?:-\d{4})?)$', lines[-1])
        addr = lines[1:-1] if m and len(lines) >= 2 else lines[1:]
        if m and len(lines) >= 2:
            city, state, zipc = m.group(1).strip(' ,'), m.group(2), m.group(3)
        l1 = addr[0] if addr else ''
        l2 = addr[1] if len(addr) > 1 else ''
    return name, l1, l2, city, state, zipc


@st.cache_data(ttl=300)
def _sage_item_descs():
    """item_id -> Ratech description, synced from Sage via Supabase.
    Empty dict until the table exists / first bridge sync lands."""
    try:
        return get_item_descriptions()
    except Exception:
        return {}


def build_sage_sales_orders(df):
    """Transform the internal order table into the Sage 50 Sales Order
    Journal (SO.CSV) layout, matching the company's export template.

    - SO/Proposal # is left blank so Sage auto-assigns order numbers;
      the source order number goes in Customer PO
    - Amount is negative (sales order lines credit income)
    - Rows are grouped by order so each transaction's distribution
      lines stay contiguous
    """
    ar_acct = os.getenv('SAGE_AR_ACCOUNT', '12000')
    gl_acct = os.getenv('SAGE_GL_ACCOUNT', '30500')
    mkt_cust = os.getenv('SAGE_MARKETPLACE_CUSTOMER', '100B')
    cust_names = dict(zip(load_customers()['Customer Number'].astype(str),
                          load_customers()['Customer Name'].astype(str)))
    tax_id = os.getenv('SAGE_TAX_ID', '')
    tax_type = os.getenv('SAGE_TAX_TYPE', '1')
    terms = os.getenv('SAGE_TERMS', 'Net Due')

    # All ShipStation-sourced lines merge into ONE sales order (customer 100B
    # is a marketplace clearing account). Source order number and buyer ship-to
    # are preserved per-line in the Description: "[order#] ship-to - item".
    work = df.copy()
    comments = work['Comments'].astype(str).str.lower() if 'Comments' in work.columns else ''
    is_ss = comments.str.contains('via shipstation') if isinstance(comments, pd.Series) \
        else pd.Series(False, index=work.index)
    work['_group'] = work['Purchase Order Number'].astype(str)
    work.loc[is_ss, '_group'] = '__SHIPSTATION_BATCH__'

    out = []
    for grp_key, grp in work.groupby('_group', sort=False):
        is_batch = grp_key == '__SHIPSTATION_BATCH__'
        cust_po = 'ShipStation Orders' if is_batch else grp_key
        n = len(grp)
        for i, (_, r) in enumerate(grp.iterrows(), 1):
            qty = pd.to_numeric(r.get('Quantity'), errors='coerce')
            price = pd.to_numeric(r.get('Unit Price'), errors='coerce')
            total = pd.to_numeric(r.get('Total'), errors='coerce')
            if pd.notna(total) and total:
                amount = total
            elif pd.notna(qty) and pd.notna(price):
                amount = qty * price
            else:
                amount = ''
            if amount != '':
                amount = -abs(float(amount))  # sales order lines are credits
            # Prefer the Ratech (Sage) item description over the customer's
            # wording so sales orders and pick lists read consistently.
            desc = _sage_item_descs().get(
                str(r.get('Inventory Item', '')).strip().upper(),
                str(r.get('Description', '')))
            if is_batch:
                desc = (f"[{r.get('Purchase Order Number', '')}] "
                        f"{r.get('Ship To', '')} - {desc}")
            if is_batch:
                # ShipStation orders ship to the marketplace buyer - Sage
                # fills ship-to from the customer record, leave it blank.
                s_name = s_l1 = s_l2 = s_city = s_state = s_zip = ''
            else:
                s_name, s_l1, s_l2, s_city, s_state, s_zip = _split_ship_to(
                    r.get('Ship To', ''))
            cust_id = (r.get('Vendor', '') or mkt_cust) if is_batch else r.get('Vendor', '')
            out.append({
                'Customer ID': cust_id,
                'Customer Name': cust_names.get(str(cust_id), ''),
                'Sales Order/Proposal #': '',
                'Date': r.get('Date of Order', ''),
                'Ship By': r.get('Ship By Date', ''),
                'Proposal': 'FALSE',
                'Proposal Accepted': 'FALSE',
                'Closed': 'FALSE',
                'Quote #': '',
                'Drop Ship': 'FALSE',
                'Ship to Name': _csv_safe(s_name)[:30],
                'Ship to Address-Line One': _csv_safe(s_l1)[:30],
                'Ship to Address-Line Two': _csv_safe(s_l2)[:30],
                'Ship to City': _csv_safe(s_city)[:20],
                'Ship to State': _csv_safe(s_state)[:2],
                'Ship to Zipcode': _csv_safe(s_zip)[:10],
                'Ship to Country': 'USA' if s_zip else '',
                'Customer PO': _csv_safe(cust_po),
                'Ship Via': _csv_safe(str(r.get('Shipping Instructions', '')))[:12],
                'Discount Amount': '0',
                'Displayed Terms': terms,
                'Sales Representative ID': '',
                'Accounts Receivable Account': ar_acct,
                'Sales Tax ID': tax_id,
                'Invoice Note': '',
                'Note Prints After Line Items': 'FALSE',
                'Statement Note': '',
                'Stmt Note Prints Before Ref': 'FALSE',
                'Internal Note': _csv_safe(str(r.get('Comments', '')))[:2000],
                'Number of Distributions': n,
                'SO/Proposal Distribution': i,
                'Quantity': qty if pd.notna(qty) else r.get('Quantity', ''),
                'Item ID': str(r.get('Inventory Item', ''))[:20],
                'Description': _csv_safe(desc)[:160],
                'G/L Account': gl_acct,
                'Unit Price': price if pd.notna(price) else r.get('Unit Price', ''),
                'Tax Type': tax_type,
                'UPC / SKU': '',
                'Weight': '0.00',
                'U/M ID': '<Each>',
                'U/M No. of Stocking Units': '1.00',
                'Stocking Quantity': qty if pd.notna(qty) else r.get('Quantity', ''),
                'Stocking Unit Price': price if pd.notna(price) else r.get('Unit Price', ''),
                'Amount': amount,
                'Job ID': '',
                'Sales Tax Agency ID': '',
            })
    return pd.DataFrame(out, columns=SAGE_SO_COLUMNS)


def _auto_print_pdf(pdf_bytes):
    """Open the browser print dialog on a PDF.

    Chrome won't let JS call print() on the built-in PDF viewer inside a
    data: iframe (it's a cross-origin extension doc - silent no-op), so
    rasterize the pages to PNGs and print those from the component's own
    same-origin document instead."""
    import base64 as _b64
    try:
        import fitz as _fitz
        _doc = _fitz.open(stream=pdf_bytes, filetype='pdf')
        _pages = [(pg.rect.width, pg.rect.height,
                   _b64.b64encode(
                       pg.get_pixmap(matrix=_fitz.Matrix(200 / 72, 200 / 72))
                       .tobytes('png')).decode())
                  for pg in _doc]
        _doc.close()
    except Exception:
        _pages = []
    if not _pages:
        st.warning("Couldn't render the print preview - use Download instead.")
        return
    _css = ''.join('@page _p%d {size:%.2fin %.2fin;margin:0} '
                   % (i, w / 72, h / 72)
                   for i, (w, h, _b) in enumerate(_pages))
    _divs = ''.join(
        '<div style="page:_p%d;width:%.2fin;height:%.2fin;'
        'page-break-after:always"><img src="data:image/png;base64,%s" '
        'style="width:100%%;height:100%%"></div>'
        % (i, w / 72, h / 72, b64)
        for i, (w, h, b64) in enumerate(_pages))
    components.html(
        '<style>body{margin:0}img{display:block}' + _css + '</style>' + _divs
        + '<script>Promise.all(Array.from(document.images).map(function(i){'
          'return i.decode?i.decode():Promise.resolve()}))'
          '.then(function(){window.print()})</script>',
        height=0)


def _auto_print_html(html_doc):
    """Fire the browser print dialog on an HTML document in a hidden
    component iframe (waits for images before printing)."""
    components.html(
        html_doc
        + '<script>Promise.all(Array.from(document.images).map(function(i){'
          'return i.decode?i.decode():Promise.resolve()}))'
          '.then(function(){window.print()})</script>',
        height=0)


def _orders_print_html(sage_df):
    """Print-ready pick sheet — one page per Sage transaction, with an
    in-page Print button (opens the browser print dialog)."""
    import html as _h
    pages = []
    for tx in transactions_from_sage_df(sage_df):
        lines = ''.join(
            "<tr>"
            f"<td>{_h.escape(str(l['item_id']))}</td>"
            f"<td>{_h.escape(str(l['description']))}</td>"
            f"<td class='num'>{_h.escape(str(l['quantity']))}</td>"
            "<td class='packed'></td></tr>"
            for l in tx['lines'])
        city_state_zip = ' '.join(p for p in [tx.get('ship_to_city', ''),
                                              tx.get('ship_to_state', ''),
                                              tx.get('ship_to_zip', '')] if p)
        ship_addr = '<br>'.join(
            _h.escape(x) for x in [tx['ship_to_name'],
                                   tx.get('ship_to_line1', ''),
                                   tx.get('ship_to_line2', ''),
                                   city_state_zip] if x)
        pages.append(
            "<div class='page'>"
            "<h2>RATECH — Sales Order Pick Sheet</h2>"
            "<table class='hdr'><tr>"
            f"<td><b>Customer:</b> {_h.escape(tx['customer_id'])}</td>"
            f"<td><b>PO:</b> {_h.escape(tx['customer_po'])}</td>"
            f"<td><b>Date:</b> {_h.escape(tx['order_date'])}</td>"
            f"<td><b>Ship by:</b> {_h.escape(tx['ship_by'])}</td>"
            f"<td><b>Via:</b> {_h.escape(tx['ship_via'])}</td></tr></table>"
            f"<p><b>Ship to:</b><br>{ship_addr}</p>"
            "<table class='lines'><tr><th>Item</th><th>Description</th>"
            "<th>Qty</th><th>Packed</th></tr>"
            f"{lines}</table></div>")
    return ("<!doctype html><html><head><style>"
            "body{font-family:Arial,sans-serif;margin:8px}"
            ".page{break-after:page;page-break-after:always;padding:12px}"
            ".page:last-child{break-after:auto;page-break-after:auto}"
            ".hdr{width:100%;border-collapse:collapse}"
            ".hdr td{padding:2px 10px 2px 0;font-size:13px;white-space:nowrap}"
            ".lines{width:100%;border-collapse:collapse;margin-top:10px}"
            ".lines th,.lines td{border:1px solid #999;padding:5px;font-size:13px;text-align:left}"
            ".num{text-align:right}.packed{width:70px}"
            "#printbtn{position:fixed;top:8px;right:14px;padding:8px 18px;font-size:15px}"
            "@media print{#printbtn{display:none}}"
            "</style></head><body>"
            "<button id='printbtn' onclick='window.print()'>Print</button>"
            + ''.join(pages) + "</body></html>")


def _addr_key(order):
    """Normalized ship-to key for grouping orders going to the same address."""
    s = order.get('shipTo') or {}
    parts = [s.get('name'), s.get('street1'), s.get('city'),
             s.get('state'), s.get('postalCode')]
    key = '|'.join(str(p or '').strip().lower() for p in parts)
    return key if key.strip('|') else ''


def _merge_pdfs(pdf_blobs):
    """Merge a list of PDF byte-strings into a single PDF."""
    from pypdf import PdfReader, PdfWriter
    from io import BytesIO
    writer = PdfWriter()
    for b in pdf_blobs:
        for pg in PdfReader(BytesIO(b)).pages:
            writer.add_page(pg)
    buf = BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _label_sheet(orders, label_pdf, dims=None, pkg_name=None):
    """ShipStation-style combined sheet on portrait 8.5x11: carrier label
    rotated into the top half; a 'Packing Slip' below - return address,
    ship-to, order meta, box dims and an item table (thumbnails, prices,
    ext. price, sub total). Falls back to the raw label on any failure."""
    try:
        import fitz
        import requests as _rq
        src = fitz.open(stream=label_pdf, filetype='pdf')
        sheet = fitz.open()
        page = sheet.new_page(width=612, height=792)
        W, M, GRAY = 612, 40, (0.45, 0.45, 0.45)

        # --- carrier label, rotated into the top half ---
        # Scaled down ~80% so it fits sticky label stock with margin.
        page.show_pdf_page(fitz.Rect(70, 28, W - 70, 356), src, 0, rotate=90)

        # --- packing slip ---
        bar = fitz.Rect(M, 416, W - M, 440)
        page.draw_rect(bar, fill=GRAY, color=None)
        page.insert_textbox(bar, "Packing Slip", fontsize=13, fontname='hebo',
                            color=(1, 1, 1), align=1)
        y = 458
        page.insert_text((M, y), os.getenv('FEDEX_SHIPPER_STREET',
                                           '11110 Adwood Drive'), fontsize=11)
        page.insert_text((M, y + 14),
                         f"{os.getenv('FEDEX_SHIPPER_CITY', 'Cincinnati')}, "
                         f"{os.getenv('FEDEX_SHIPPER_STATE', 'OH')} "
                         f"{os.getenv('FEDEX_SHIPPER_ZIP', '45240')}",
                         fontsize=11)

        y += 44
        page.insert_text((M, y), "Ship To:", fontsize=11, fontname='hebo')
        st_ = orders[0].get('shipTo') or {}
        st_y = y
        for ln in [st_.get('name'), st_.get('street1'), st_.get('street2'),
                   ' '.join(p for p in [st_.get('city'), st_.get('state'),
                                        st_.get('postalCode')] if p) + ' US']:
            if ln:
                page.insert_text((M + 60, st_y), str(ln), fontsize=11)
                st_y += 15
        # order meta, right side
        from datetime import date as _dd
        nums = ', '.join(str(o.get('orderNumber') or '') for o in orders)
        meta = [('Order #', nums),
                ('Date', _fmt_ss_date(orders[0].get('orderDate'))),
                ('Ship Date', _dd.today().strftime('%-m/%-d/%Y')
                 if os.name != 'nt' else
                 _dd.today().strftime('%m/%d/%Y').lstrip('0').replace('/0', '/'))]
        my = y
        for lab, val in meta:
            page.insert_text((W - M - 200, my), lab, fontsize=11, fontname='hebo')
            page.insert_text((W - M - 150, my), str(val), fontsize=11)
            my += 18

        # box dims line under ship-to
        if not dims:
            dims = orders[0].get('dimensions') or {}
        try:
            _dl = float(str(dims.get('length') or 0) or 0)
            _dw = float(str(dims.get('width') or 0) or 0)
            _dh = float(str(dims.get('height') or 0) or 0)
        except (TypeError, ValueError):
            _dl = _dw = _dh = 0.0
        _box = f"Box {_dl:g} x {_dw:g} x {_dh:g}" if _dl else ""
        if pkg_name:
            _box = (_box + " — " if _box else "Box ") + str(pkg_name)
        if _box:
            st_y += 8
            page.insert_text((M, st_y), _box, fontsize=11)
            st_y += 6
        y = max(st_y, my) + 22

        # --- item table: explicit column rects inside the margins ---
        cols = [('Item', M, M + 65, 0), ('Image', M + 65, M + 115, 0),
                ('Description', M + 115, 370, 0), ('Price', 370, 440, 2),
                ('Qty', 440, 490, 2), ('Ext. Price', 490, W - M, 2)]
        C = {n: (x1, x2) for n, x1, x2, _a in cols}
        hdr = fitz.Rect(M, y, W - M, y + 20)
        page.draw_rect(hdr, fill=GRAY, color=None)
        for h, x1, x2, al in cols:
            page.insert_textbox(fitz.Rect(x1, y, x2, y + 20), h,
                                fontsize=10, fontname='hebo', color=(1, 1, 1),
                                align=al)
        y += 20
        sub_total = 0.0
        for o in orders:
            for it in (o.get('items') or []):
                if y > 720:
                    page = sheet.new_page(width=612, height=792)
                    y = 60
                rh = 40
                qty = it.get('quantity') or 0
                price = it.get('unitPrice')
                ext = qty * price if isinstance(price, (int, float)) else None
                if ext is not None:
                    sub_total += ext
                page.insert_textbox(
                    fitz.Rect(C['Item'][0], y + 2, C['Item'][1], y + rh),
                    str(it.get('sku', '')), fontsize=10)
                url = it.get('imageUrl')
                if url:
                    try:
                        r = _rq.get(url, timeout=8)
                        if r.status_code == 200 and len(r.content) > 100:
                            page.insert_image(
                                fitz.Rect(C['Image'][0] + 2, y + 2,
                                          C['Image'][0] + 36, y + 36),
                                stream=r.content)
                    except Exception:
                        pass
                page.insert_textbox(
                    fitz.Rect(C['Description'][0], y + 2,
                              C['Description'][1], y + rh),
                    str(it.get('name', '')), fontsize=10)
                if isinstance(price, (int, float)):
                    page.insert_textbox(
                        fitz.Rect(C['Price'][0], y + 8, C['Price'][1], y + rh - 2),
                        f"${price:.2f}", fontsize=10, align=2)
                page.insert_textbox(
                    fitz.Rect(C['Qty'][0], y + 8, C['Qty'][1], y + rh - 2),
                    f"{qty:g}", fontsize=10, align=2)
                if ext is not None:
                    page.insert_textbox(
                        fitz.Rect(C['Ext. Price'][0], y + 8,
                                  C['Ext. Price'][1], y + rh - 2),
                        f"${ext:.2f}", fontsize=10, align=2)
                page.draw_line(fitz.Point(M, y + rh), fitz.Point(W - M, y + rh),
                               color=(0.8, 0.8, 0.8), width=0.4)
                y += rh
        # sub total, bottom right
        y += 12
        page.insert_textbox(fitz.Rect(W - M - 200, y, W - M - 100, y + 16),
                            "Sub Total:", fontsize=11, fontname='hebo', align=2)
        page.insert_textbox(fitz.Rect(W - M - 90, y, W - M, y + 16),
                            f"${sub_total:.2f}", fontsize=11, align=2)
        return sheet.tobytes()
    except Exception:
        return label_pdf


# ---- Login gate (only active when users are configured) ----
_users = get_users()
@st.fragment
def _order_data(inv, wkey, cust_numbers, cust_names):
    """Right-hand column of an order card - customer select, line-item
    editor, row buttons. Its own fragment so table interactions rerun
    only this small region; the PDF preview and page scroll stay put."""
    # Shipping summary for ShipStation-loaded orders - the
    # preset service/package plus ship-to, so everything the
    # packer needs is on the card.
    si = inv.get('ship_info')
    if si:
        _d = si.get('dimensions') or {}
        _w = si.get('weight') or {}
        _bits = [si.get('carrier'), si.get('service')]
        if si.get('package'):
            _bits.append(si['package'])
        if _d.get('length'):
            _bits.append(f"{_d.get('length')}x{_d.get('width')}x{_d.get('height')}in")
        if _w.get('value'):
            _bits.append(f"{_w.get('value'):g}oz")
        st.markdown(f"**Ship to:** {si.get('ship_to', '')}")
        st.caption(
            f"requested: {si.get('requested') or '—'} • "
            f"preset: {' / '.join(str(b) for b in _bits if b) or '—'}")

    # Sage customer selector - applies the customer number to the
    # Vendor column of every row in this order
    cust_opts = [''] + cust_numbers
    sel_idx = cust_opts.index(inv['customer']) if inv.get('customer', '') in cust_opts else 0
    sel_cust = st.selectbox(
        "Sage Customer #",
        options=cust_opts,
        index=sel_idx,
        format_func=lambda n: f"{n} — {cust_names.get(n, '')}" if n else "Select customer...",
        key=f"custsel_{wkey}"
    )
    if sel_cust and sel_cust != inv.get('customer', ''):
        inv['customer'] = sel_cust
        if 'Vendor' in inv['df'].columns:
            inv['df']['Vendor'] = sel_cust
        # Rebase the editor: fresh widget key + new input so
        # stale state can't write the old vendor back. No rerun
        # needed - the editor below mounts fresh in this pass.
        bump_editor(inv)

    # Mount the editor on a stable input df - feeding the edited
    # result back as `data` re-inits the widget and eats the
    # user's next cell edit (upstream streamlit#7749). Any code
    # that changes inv['df'] must call bump_editor() to rebase.
    if inv.get('editor_input') is None:
        inv['editor_input'] = inv['df']
    # Total stays OUT of the grid - it's computed, not typed, and a
    # stale computed cell is worse than none. It is recomputed below on
    # every edit and lives in inv['df'] for export.
    _disp = inv['editor_input'].drop(columns=['Total'], errors='ignore')
    edited_df = st.data_editor(
        _disp,
        num_rows="dynamic",
        use_container_width=True,
        key=f"editor_{wkey}_{inv.get('editor_version', 0)}"
    )
    # Editor widget state can hand back a duplicated column
    # (e.g. two 'Vendor' cols) after key collisions - collapse
    # to the first occurrence so df['Vendor'] stays a Series.
    if edited_df.columns.duplicated().any():
        edited_df = edited_df.loc[:, ~edited_df.columns.duplicated()]
    # Recompute Total: rows whose Quantity/Price changed get qty*price;
    # untouched rows keep the document's original totals so the OCR
    # mismatch check still works.
    _pc = ('Unit Price' if 'Unit Price' in edited_df.columns
           else ('Price' if 'Price' in edited_df.columns else None))
    if _pc and 'Quantity' in edited_df.columns:
        _q = pd.to_numeric(edited_df['Quantity'], errors='coerce').fillna(0)
        _p = pd.to_numeric(edited_df[_pc], errors='coerce').fillna(0)
        _prev = inv['df']
        if (_prev is not None and len(_prev) == len(edited_df)
                and 'Quantity' in _prev.columns and _pc in _prev.columns
                and 'Total' in _prev.columns):
            _qo = pd.to_numeric(_prev['Quantity'], errors='coerce').fillna(0)
            _po = pd.to_numeric(_prev[_pc], errors='coerce').fillna(0)
            _chg = (_q != _qo) | (_p != _po)
            edited_df['Total'] = pd.to_numeric(_prev['Total'], errors='coerce').values
            edited_df.loc[_chg, 'Total'] = (_q * _p)[_chg]
        else:
            edited_df['Total'] = _q * _p
    inv['df'] = edited_df
    if 'Total' in edited_df.columns:
        _tot = pd.to_numeric(edited_df['Total'], errors='coerce').fillna(0).sum()
        st.markdown(
            f'<div style="text-align:right; font-size:0.875rem; '
            f'font-weight:600; padding:0.25rem 0.5rem 0 0;">'
            f'Order total: ${_tot:,.2f}</div>',
            unsafe_allow_html=True)
    # Re-resolve AFTER the editor hands data back - its cached
    # widget state can still carry the stale vendor string.
    resolve_vendor(inv)

    qc1, qc2, qc3 = st.columns(3)
    with qc1:
        if st.button("📋 Copy Header to All Rows", key=f"copyhdr_{wkey}"):
            if not edited_df.empty:
                header_cols = ['Purchase Order Number', 'Date of Order', 'Ship By Date', 'Ship To', 'Invoice Address', 'Vendor', 'Shipping Instructions', 'Comments']
                for col in header_cols:
                    if col in edited_df.columns:
                        first_value = edited_df[col].dropna().iloc[0] if not edited_df[col].dropna().empty else ""
                        if first_value:
                            edited_df[col] = first_value
                inv['df'] = edited_df
                bump_editor(inv)
                st.rerun()
    with qc2:
        if st.button("➕ Add Row", key=f"addrow_{wkey}"):
            if not edited_df.empty:
                new_row = {col: "" for col in edited_df.columns}
                header_cols = ['Purchase Order Number', 'Date of Order', 'Ship By Date', 'Ship To', 'Invoice Address', 'Vendor', 'Shipping Instructions', 'Comments']
                for col in header_cols:
                    if col in edited_df.columns:
                        first_value = edited_df[col].dropna().iloc[0] if not edited_df[col].dropna().empty else ""
                        if first_value:
                            new_row[col] = first_value
                inv['df'] = pd.concat([edited_df, pd.DataFrame([new_row])], ignore_index=True)
                bump_editor(inv)
                st.rerun()
    with qc3:
        st.download_button(
            "📥 This order → SO.CSV",
            data=build_sage_sales_orders(edited_df).to_csv(index=False)
                 if not edited_df.empty else "",
            file_name=f"SO_{inv['name'].rsplit('.', 1)[0]}.csv",
            mime="text/csv",
            key=f"ordercsv_{wkey}",
            disabled=edited_df.empty,
        )

@st.fragment
def _order_card(idx, inv, cust_numbers, cust_names):
    """One review-queue order card. Runs as a fragment so widget
    interactions (cell edits, buttons) rerun only this card instead
    of the whole page - keeps scroll position and avoids re-rendering
    every PDF image on each click."""
    wkey = str(inv['key'])
    # NOTE: resolve_vendor() deliberately runs only AFTER the
    # data_editor below - it bumps editor_version (new widget key),
    # which would discard a cell edit submitted on this same rerun.
    try:
        card = st.container(border=True)
    except TypeError:
        card = st.container()
    with card:
        title_cols = st.columns([6, 1])
        with title_cols[0]:
            cust_label = cust_names.get(inv.get('customer', ''), '')
            st.subheader(f"📄 {inv['name']}"
                         + (f"  ·  👤 {inv['customer']} {cust_label}" if inv.get('customer') else ""))
            if inv.get('email'):
                st.caption(f"✉️ Email: \"{inv['email']['subject']}\" — "
                           f"{inv['email']['sender']} • {inv['email']['date']}")
        with title_cols[1]:
            if st.button("🗑 Remove", key=f"remove_{wkey}"):
                st.session_state.invoices.pop(idx)
                st.session_state.upload_version += 1
                # Full app rerun - a fragment rerun would re-render this
                # card even though the order was popped from the list.
                st.rerun(scope="app")

        col_pdf, col_data = st.columns([1, 1])

        with col_pdf:
            if inv.get('raw_csv_df') is not None:
                # Source CSV shown in a scrollable table for verification
                try:
                    src_container = st.container(height=600)
                except TypeError:
                    src_container = st.container()
                with src_container:
                    st.caption("Source CSV data")
                    st.dataframe(inv['raw_csv_df'], use_container_width=True)
            elif inv['pdf_images']:
                # Scrollable container - PDF scrolls independently
                try:
                    pdf_container = st.container(height=600)
                except TypeError:
                    pdf_container = st.container()
                with pdf_container:
                    for page_num, img in enumerate(inv['pdf_images']):
                        try:
                            st.image(img, width='stretch',
                                     caption=f"Page {page_num + 1} of {len(inv['pdf_images'])}")
                        except TypeError:
                            st.image(img, use_container_width=True,
                                     caption=f"Page {page_num + 1} of {len(inv['pdf_images'])}")
            elif inv['pdf_bytes']:
                try:
                    st.pdf(inv['pdf_bytes'], height=600)
                except TypeError:
                    st.pdf(inv['pdf_bytes'])
                except Exception:
                    st.download_button(
                        label="📥 Download PDF to view",
                        data=inv['pdf_bytes'],
                        file_name=inv['name'],
                        mime="application/pdf",
                        key=f"dl_{wkey}"
                    )
            if inv.get('extracted_text'):
                # Expand by default when there's no document preview to show
                no_preview = inv['pdf_bytes'] is None and inv.get('raw_csv_df') is None
                with st.expander("📧 Email / Raw Text", expanded=no_preview):
                    st.text_area(
                        "Raw Extracted Text",
                        inv['extracted_text'],
                        height=250,
                        label_visibility="collapsed",
                        key=f"raw_{wkey}"
                    )

        with col_data:
            _order_data(inv, wkey, cust_numbers, cust_names)

        # Order confirmation - only for orders loaded from the inbox
        if inv.get('email'):
            if inv.get('confirmed'):
                st.caption("✅ Order confirmation email sent")
            else:
                if st.button("✉️ Send Order Confirmation", key=f"confirm_{wkey}"):
                    smtp_host = os.getenv('EMAIL_SMTP_HOST', 'smtp.mail.yahoo.com')
                    smtp_port = os.getenv('EMAIL_SMTP_PORT', '465')
                    to_addr = extract_email_address(inv['email']['sender'])
                    if not email_user or not email_pass:
                        st.warning("Email credentials not configured.")
                    elif not to_addr:
                        st.error(f"Could not determine sender address from '{inv['email']['sender']}'")
                    else:
                        po = ''
                        if inv['df'] is not None and 'Purchase Order Number' in inv['df'].columns and not inv['df'].empty:
                            pos = inv['df']['Purchase Order Number'].dropna()
                            po = str(pos.iloc[0]) if not pos.empty else ''
                        n = len(inv['df']) if inv['df'] is not None else 0
                        total_str = ''
                        if inv['df'] is not None and 'Total' in inv['df'].columns:
                            s = pd.to_numeric(inv['df']['Total'], errors='coerce').fillna(0).sum()
                            total_str = f"${s:,.2f}"
                        body = (
                            "Hello,\n\n"
                            "Your purchase order has been received and entered into our system.\n\n"
                            f"PO Number: {po}\n"
                            f"Line Items: {n}\n"
                            f"Order Total: {total_str}\n\n"
                            "If anything looks incorrect, please reply to this email.\n\n"
                            "Thank you,\nRatech Manufacturing\n"
                            f"{email_user}"
                        )
                        with st.spinner("Sending confirmation..."):
                            try:
                                send_email(smtp_host, smtp_port, email_user, email_pass,
                                           to_addr, f"RE: {inv['email']['subject']}", body)
                                inv['confirmed'] = True
                                st.rerun()
                            except Exception as e:
                                st.error(f"Failed to send confirmation: {e}")
    st.markdown("")

if _users and st.session_state.user is None:
    _c1, _c2, _c3 = st.columns([1, 1.1, 1])
    with _c2:
        st.markdown("### 🔐 Sign In")
        st.caption("Enter your credentials to continue")
        _uname = st.text_input("Username", key="login_user")
        _pw = st.text_input("Password", type="password", key="login_pass")
        if st.button("Sign In", type="primary", use_container_width=True):
            _u = check_login(_uname.strip(), _pw)
            if _u:
                st.session_state.user = _u
                st.rerun()
            else:
                st.error("Invalid username or password")
                st.caption(f"Configured users: {', '.join(get_users()) or 'none found'}")
        st.stop()

_allowed_pages = st.session_state.user['pages'] if (_users and st.session_state.user) else ALL_PAGES

# Sidebar navigation
st.sidebar.markdown("""
<div style="padding: 0.2rem 0.2rem 0.4rem;">
    <div style="font-size:1.5rem; font-weight:700; color:#2460A7;">📦 Ratech</div>
    <div style="font-size:0.8rem; color:#8a93a0;">Order Management</div>
</div>
""", unsafe_allow_html=True)
_nav_labels = [
    f"Order Processing :red[({len(st.session_state.invoices)})]"
    if p == "Order Processing" else p
    for p in _allowed_pages
]
_choice = st.sidebar.radio("Select Page", _nav_labels)
page = _allowed_pages[_nav_labels.index(_choice)]

st.sidebar.divider()
st.sidebar.caption("Connections")
for _label, _ok in [
    ("Vision OCR", os.getenv('GOOGLE_CREDENTIALS')),
    ("FedEx", os.getenv('FEDEX_CLIENT_ID')),
    ("Gemini parser", os.getenv('GEMINI_API_KEY')),
    ("Email inbox", os.getenv('EMAIL_USER') and os.getenv('EMAIL_PASSWORD')),
    ("ShipStation", os.getenv('SHIPSTATION_API_KEY') and os.getenv('SHIPSTATION_API_SECRET')),
    ("Sage queue", sage_queue_configured()),
]:
    st.sidebar.markdown(f"{'🟢' if _ok else '⚪'} {_label}")
st.sidebar.caption(f"🗂 {len(st.session_state.invoices)} order(s) in queue")

# Sage bridge pause switch: the bridge keeps Sage open all day, which Sage
# counts as another user - single-user tasks (bulk price changes, backups)
# refuse to run. Pausing makes the bridge release Sage; it reports back via
# bridge_control so we only say "Sage is free" once it actually let go.
def _bridge_ctl(fresh=False):
    import time as _time
    c = st.session_state.get('_bridge_ctl')
    if fresh or not c or _time.time() - c[0] > 30:
        try:
            v = get_bridge_control()
        except Exception:
            v = None
        c = (_time.time(), v)
        st.session_state['_bridge_ctl'] = c
    return c[1]


def _bridge_pause_panel(fresh=False):
    """Renders the pause/resume control; returns True while waiting for the
    bridge to confirm a change (so the caller keeps polling)."""
    import time as _time
    from datetime import datetime as _dt, timezone as _tz
    ctl = _bridge_ctl(fresh=fresh)
    if ctl is None:
        st.caption("⏸ Bridge pause unavailable - run the `bridge_control` "
                   "SQL from `sage_bridge/supabase_setup.sql` in Supabase")
        return False

    def _age(ts):
        try:
            return (_dt.now(_tz.utc) - _dt.fromisoformat(
                str(ts).replace('Z', '+00:00'))).total_seconds()
        except Exception:
            return None

    _who = (st.session_state.get('user') or {}).get('name', '')
    want = bool(ctl.get('paused'))
    seen = _age(ctl.get('bridge_seen_at')) if ctl.get('bridge_seen_at') else None
    alive = seen is not None and seen < 180
    is_paused = alive and ctl.get('bridge_state') == 'paused'
    # Only poll for ~2 min after a click - an offline bridge never confirms.
    clicked = _time.time() - st.session_state.get('_bridge_poll', 0) < 120
    waiting = False

    if want:
        if is_paused:
            mins = int((_age(ctl.get('paused_at')) or 0) // 60)
            by = f" by {ctl['paused_by']}" if ctl.get('paused_by') else ''
            st.success(f"⏸ Bridge paused{by} ({mins} min) - Sage is free for "
                       "single-user tasks. Orders to Sage wait until you resume.")
        elif alive and clicked:
            st.info("⏳ Pausing - waiting for the bridge to release Sage...")
            waiting = True
        else:
            st.warning("⏸ Pause requested, but the bridge hasn't reported in "
                       "recently - it may be offline (if so, Sage is already "
                       "free).")
        if st.button("▶️ Resume Sage bridge", use_container_width=True,
                     key='_bridge_resume_btn'):
            set_bridge_paused(False, _who)
            st.session_state['_bridge_poll'] = _time.time()
            _bridge_ctl(fresh=True)
            st.rerun()
    else:
        if is_paused and clicked:
            st.info("⏳ Resuming - waiting for the bridge to reopen Sage...")
            waiting = True
        elif is_paused:
            st.info("⏸ Bridge is paused on the Sage PC (PAUSE file or quiet "
                    "window).")
        if st.button("⏸ Pause Sage bridge", use_container_width=True,
                     key='_bridge_pause_btn',
                     help="Releases the bridge's Sage connection so tasks that "
                          "need everyone out of Sage (bulk price changes, "
                          "backups) can run. Orders queue up and post when "
                          "you resume."):
            set_bridge_paused(True, _who)
            st.session_state['_bridge_poll'] = _time.time()
            _bridge_ctl(fresh=True)
            st.rerun()
    return waiting


@st.fragment(run_every=5)
def _bridge_pause_live():
    # Poll until the bridge confirms, then one full rerun drops back to
    # the static (non-polling) panel.
    if not _bridge_pause_panel(fresh=True):
        st.session_state.pop('_bridge_poll', None)
        st.rerun()


@st.fragment
def _bridge_pause_static():
    _bridge_pause_panel()


if sage_queue_configured():
    st.sidebar.divider()
    st.sidebar.caption("Sage bridge")
    with st.sidebar:
        if st.session_state.get('_bridge_poll'):
            _bridge_pause_live()
        else:
            _bridge_pause_static()

# Bridge health: jobs stuck 'pending' >30 min usually means the Sage PC's
# poller is down (reboot, or a Sage update needing a first manual open).
# Checked every 5 min so a banner shows before someone misses an SO.
if sage_queue_configured():
    _bh = st.session_state.setdefault('_bridge_health', {'t': 0, 'n': 0})
    import time as _time
    from datetime import datetime as _dt, timezone as _tz
    if _time.time() - _bh['t'] > 300:
        _bh['t'] = _time.time()
        try:
            _bh['n'] = sum(
                1 for j in sage_queue_status()
                if j.get('status') == 'pending'
                and (_dt.now(_tz.utc)
                     - _dt.fromisoformat(
                         str(j['created_at']).replace('Z', '+00:00')))
                .total_seconds() > 1800)
        except Exception:
            _bh['n'] = 0
    if _bh['n']:
        _c = _bridge_ctl()
        st.sidebar.warning(
            f"⚠️ {_bh['n']} Sage job(s) pending >30 min — "
            + ("the bridge is paused; resume it above" if _c and _c.get('paused')
               else "check the bridge on the Sage PC"))

if _users and st.session_state.user:
    st.sidebar.divider()
    st.sidebar.caption(f"Signed in as **{st.session_state.user['name']}**")
    if st.sidebar.button("🚪 Sign Out", use_container_width=True):
        st.session_state.user = None
        st.rerun()

if page == "Order Processing":
    st.header("📥 Order Processing")

    # Queue metrics
    _n_lines = sum(len(inv['df']) for inv in st.session_state.invoices
                   if inv.get('df') is not None)
    _n_matched = sum(1 for inv in st.session_state.invoices if inv.get('customer'))
    _m1, _m2, _m3 = st.columns(3)
    _m1.metric("Orders in queue", len(st.session_state.invoices))
    _m2.metric("Line items", _n_lines)
    _m3.metric("Customers assigned", _n_matched)

    # --- Inbox orders ---
    # Reads stay read-only; an email is marked read only after it has been
    # loaded into the queue or explicitly ignored. Emails received before
    # EMAIL_START_DATE are never shown (go-live cutoff).
    st.subheader("📥 Inbox Orders")
    email_host = os.getenv('EMAIL_HOST', 'imap.mail.yahoo.com')
    email_port = os.getenv('EMAIL_PORT', '993')
    email_user = os.getenv('EMAIL_USER')
    email_pass = os.getenv('EMAIL_PASSWORD')
    email_since = os.getenv('EMAIL_START_DATE', '12-Oct-2026')
    st.caption(f"Showing unread emails received on/after {email_since}. "
               "Load or Ignore marks an email read; untouched mail stays unread.")

    accounts = _email_accounts()
    if st.button("🔍 Check Inbox for New Orders"):
        if not accounts:
            st.warning("Email credentials not configured. Add them in the Settings page.")
        else:
            with st.spinner("Checking inbox for unread emails..."):
                items, acct_errs = [], []
                for ai, acct in enumerate(accounts):
                    try:
                        got = list_unseen_orders(acct['host'], acct['port'],
                                                 acct['user'], acct['password'],
                                                 since=email_since)
                        for it in got:
                            it['acct'] = acct
                            it['key'] = f"{ai}:{it['uid']}"
                            it['mailbox'] = acct['user']
                        items.extend(got)
                    except Exception as e:
                        acct_errs.append(f"{acct['user']}: {e}")
                rules = load_email_rules()
                for i in items:
                    i['classification'] = classify_email(i, rules)
                items = [i for i in items if i['key'] not in st.session_state.loaded_uids]
                st.session_state.inbox_items = items
                if items:
                    st.success(f"Found {len(items)} unread email(s)")
                elif not acct_errs:
                    st.info("No unread emails in the inbox.")
                for e in acct_errs:
                    st.error(f"Inbox check failed - {e}")

    for item in st.session_state.inbox_items:
        try:
            item_card = st.container(border=True)
        except TypeError:
            item_card = st.container()
        with item_card:
            item_cols = st.columns([5, 1, 1])
            with item_cols[0]:
                _cls = item.get('classification', 'unknown')
                _badge = {'order': '📦 order', 'ignore': '🚫 ignore'}.get(_cls, '❓ unknown')
                st.write(f"**{item['subject']}**")
                st.caption(f"{item['sender']} • {item['date']} • {_badge}"
                           + (f" • 📬 {item['mailbox']}" if item.get('mailbox')
                              and len(accounts) > 1 else ""))
            acct = item.get('acct')
            with item_cols[1]:
                if st.button("Load", key=f"load_{item.get('key', item['uid'])}"):
                    if not acct:
                        st.warning("Email credentials not configured.")
                    else:
                        with st.spinner("Loading PDF attachment(s)..."):
                            try:
                                pdfs = fetch_pdf_from_message(acct['host'], acct['port'],
                                                              acct['user'], acct['password'],
                                                              item['uid'])
                            except Exception as e:
                                st.error(f"Failed to load attachment: {e}")
                                pdfs = []
                        if not pdfs:
                            # No PDF - the email body itself may be the order
                            try:
                                body = fetch_body_from_message(acct['host'], acct['port'],
                                                               acct['user'], acct['password'],
                                                               item['uid'])
                            except Exception as e:
                                st.error(f"Failed to read email body: {e}")
                                body = ''
                            if body.strip():
                                meta = {'uid': item['uid'], 'subject': item['subject'],
                                        'sender': item['sender'], 'date': item['date'],
                                        'mailbox': item.get('mailbox')}
                                inv_key = ('inbox', item.get('key', item['uid']), 'body')
                                if inv_key not in {inv['key'] for inv in st.session_state.invoices}:
                                    st.session_state.invoices.append(
                                        build_text_invoice(body, f"Email: {item['subject']}",
                                                           inv_key, email_meta=meta))
                                save_email_rule(item['sender'], 'order')
                                try:
                                    mark_as_read(acct['host'], acct['port'], acct['user'],
                                                 acct['password'], item['uid'])
                                except Exception as e:
                                    st.warning(f"Order loaded but could not mark email read: {e}")
                                st.session_state.loaded_uids.add(item.get('key', item['uid']))
                                st.session_state.inbox_items = [i for i in st.session_state.inbox_items if i.get('key', i['uid']) != item.get('key', item['uid'])]
                                st.rerun()
                            else:
                                st.warning("No PDF attachment and no readable email body.")
                        else:
                            existing = {inv['key'] for inv in st.session_state.invoices}
                            loaded = 0
                            for pdf in pdfs:
                                inv_key = ('inbox', item.get('key', item['uid']), pdf['filename'])
                                if inv_key not in existing:
                                    meta = {'uid': item['uid'], 'subject': item['subject'],
                                            'sender': item['sender'], 'date': item['date'],
                                            'mailbox': item.get('mailbox')}
                                    st.session_state.invoices.append(
                                        build_invoice(pdf['bytes'], pdf['filename'], inv_key,
                                                      email_meta=meta))
                                    existing.add(inv_key)
                                    loaded += 1
                            save_email_rule(item['sender'], 'order')
                            try:
                                mark_as_read(acct['host'], acct['port'], acct['user'],
                                             acct['password'], item['uid'])
                            except Exception as e:
                                st.warning(f"Order loaded but could not mark email read: {e}")
                            st.session_state.loaded_uids.add(item.get('key', item['uid']))
                            st.session_state.inbox_items = [i for i in st.session_state.inbox_items if i.get('key', i['uid']) != item.get('key', item['uid'])]
                            if loaded:
                                st.rerun()
            with item_cols[2]:
                if st.button("Ignore", key=f"ignore_{item.get('key', item['uid'])}"):
                    save_email_rule(item['sender'], 'ignore')
                    if acct:
                        try:
                            mark_as_read(acct['host'], acct['port'], acct['user'],
                                         acct['password'], item['uid'])
                        except Exception as e:
                            st.warning(f"Could not mark email read: {e}")
                    st.session_state.loaded_uids.add(item.get('key', item['uid']))
                    st.session_state.inbox_items = [i for i in st.session_state.inbox_items if i.get('key', i['uid']) != item.get('key', item['uid'])]
                    st.rerun()

    st.divider()
    st.subheader("🛒 ShipStation Orders")
    ss_key = os.getenv('SHIPSTATION_API_KEY')
    ss_secret = os.getenv('SHIPSTATION_API_SECRET')
    if not ss_key or not ss_secret:
        st.caption("Add SHIPSTATION_API_KEY and SHIPSTATION_API_SECRET in Settings or secrets to pull orders from the API.")
    else:
        ss1, ss2, ss3 = st.columns([2, 1, 1])
        with ss1:
            ss_status = st.selectbox(
                "Status",
                ["awaiting_shipment", "shipped", "awaiting_payment", "on_hold", "(all)"],
                key='ss_status')
        with ss2:
            ss_days = st.number_input("Days back", min_value=1, max_value=90,
                                      value=7, key='ss_days')
        with ss3:
            st.write("")  # align button
            fetch_clicked = st.button("🔄 Fetch Orders", use_container_width=True)
        if fetch_clicked:
            from datetime import datetime, timedelta
            since = (datetime.now() - timedelta(days=int(ss_days))
                     ).strftime('%Y-%m-%dT%H:%M:%S')
            with st.spinner("Fetching ShipStation orders..."):
                try:
                    try:
                        stores = ss_list_stores(ss_key, ss_secret)
                        st.session_state.ss_store_map = {
                            s.get('storeId'): s.get('marketplaceName') or s.get('storeName')
                            for s in stores}
                    except Exception:
                        pass  # store names are a nicety, not required
                    st.session_state.ss_orders = ss_list_orders(
                        ss_key, ss_secret,
                        status=None if ss_status == "(all)" else ss_status,
                        order_date_start=since)
                    # Auto-load every fetched order into the review queue -
                    # pulling is read-only, ShipStation is only touched when
                    # a label is created.
                    for _o in st.session_state.ss_orders:
                        _oid = str(_o.get('orderId') or _o.get('orderKey') or '')
                        if _oid and _oid not in st.session_state.loaded_ss:
                            st.session_state.invoices.append(
                                build_shipstation_order_invoice(
                                    _o, ('shipstation', _oid),
                                    st.session_state.ss_store_map))
                            st.session_state.loaded_ss.add(_oid)
                    if st.session_state.ss_orders:
                        st.success(f"Found {len(st.session_state.ss_orders)} order(s) "
                                   "- loaded into the review queue below")
                    else:
                        st.info("No ShipStation orders matched.")
                except Exception as e:
                    st.error(f"ShipStation fetch failed: {e}")

        _addr_counts = {}
        _addr_nums = {}
        for _o in st.session_state.ss_orders:
            _k = _addr_key(_o)
            if _k:
                _addr_counts[_k] = _addr_counts.get(_k, 0) + 1
                _addr_nums.setdefault(_k, []).append(str(_o.get('orderNumber') or ''))

        _sa1, _sa2, _ = st.columns([1, 1, 6])
        with _sa1:
            if st.button("☑ Select all", key='ss_sel_all',
                         use_container_width=True):
                for _o in st.session_state.ss_orders:
                    _id = str(_o.get('orderId') or _o.get('orderKey') or '')
                    if _id not in st.session_state.ss_labels:
                        st.session_state.ss_selected.add(_id)
                        st.session_state[f"sel_{_id}"] = True
                st.rerun()
        with _sa2:
            if st.button("☐ Clear selection", key='ss_sel_none',
                         use_container_width=True):
                st.session_state.ss_selected = set()
                for _o in st.session_state.ss_orders:
                    _id = str(_o.get('orderId') or _o.get('orderKey') or '')
                    st.session_state[f"sel_{_id}"] = False
                st.rerun()

        for order in st.session_state.ss_orders:
            oid = str(order.get('orderId') or order.get('orderKey') or '')
            if oid in st.session_state.ss_labels:
                continue  # already labeled - leaves the processing list
            _ldinv = next((i for i in st.session_state.invoices
                           if i['key'] == ('shipstation', oid)), None)
            n_items = len(order.get('items') or [])
            _units = sum(float(it.get('quantity') or 0)
                         for it in (order.get('items') or []))
            _multi = n_items > 1 or _units > 1
            _ak2 = _addr_key(order)
            _shared = bool(_ak2) and _addr_counts.get(_ak2, 0) > 1
            try:
                oc = st.container(
                    border=True, key=("ocm_" if (_multi or _shared) else "occ_") + oid)
            except TypeError:
                try:
                    oc = st.container(border=True)
                except TypeError:
                    oc = st.container()
            with oc:
                oc_cols = st.columns([5, 1])
                with oc_cols[0]:
                    st.write(f"**{order.get('orderNumber', '(no number)')}** — "
                             f"{ss_order_channel(order, st.session_state.ss_store_map)}")
                    _sibs = [n for n in _addr_nums.get(_ak2, [])
                             if n != str(order.get('orderNumber') or '')]
                    st.caption(
                        f"{(order.get('shipTo') or {}).get('name', '')} • "
                        f"{_fmt_ss_date(order.get('orderDate'))} • "
                        f"{order.get('orderStatus', '')} • {n_items} item(s)"
                        + (f" • 🔗 **same address as {' + '.join(_sibs)} — keep in one batch**"
                           if _shared else "")
                        + (" • ⚠️ **multi-item — edit box dims**" if _multi else ""))
                with oc_cols[1]:
                    if _ldinv is None and st.button(
                            "Load", key=f"ss_load_{oid}",
                            use_container_width=True):
                        st.session_state.invoices.append(
                            build_shipstation_order_invoice(order, ('shipstation', oid),
                                                            st.session_state.ss_store_map))
                        st.session_state.loaded_ss.add(oid)
                        st.rerun()
                    if oid not in st.session_state.ss_labels:
                        _sel = st.checkbox("Batch", key=f"sel_{oid}",
                                           help="Include in batch label printing")
                        if _sel:
                            st.session_state.ss_selected.add(oid)
                        else:
                            st.session_state.ss_selected.discard(oid)

                # Loaded order + shipping details, inline - no menus needed.
                if _ldinv is not None:
                    si = _ldinv.get('ship_info')
                    if si:
                        st.markdown(f"**Ship to:** {si.get('ship_to', '')}")
                    if _ldinv['df'] is not None and not _ldinv['df'].empty:
                        for _, _r in _ldinv['df'].iterrows():
                            _pr = str(_r.get('Unit Price', '')).strip()
                            st.caption(
                                f"{_r.get('Quantity', '')}× "
                                f"{_r.get('Inventory Item', '')} — "
                                f"{_r.get('Description', '')}"
                                + (f" @ ${_pr}" if _pr else ""))

                # --- Shipping label (billable: buys postage, marks shipped,
                #     notifies the marketplace) ---
                st.markdown("**🏷️ Shipping label**")
                with st.container():
                    _lbl = st.session_state.ss_labels.get(oid)
                    if _lbl:
                        st.success(f"✅ Label created — tracking {_lbl['tracking']}")
                        st.download_button(
                            "📥 Download label PDF",
                            _lbl['pdf'],
                            file_name=f"label-{order.get('orderNumber', oid)}.pdf",
                            mime="application/pdf",
                            key=f"lbl_dl_{oid}")
                    else:
                        if not st.session_state.ss_carriers:
                            try:
                                st.session_state.ss_carriers = ss_list_carriers(ss_key, ss_secret)
                            except Exception as e:
                                st.error(f"Could not load carriers: {e}")
                        _carriers = {c.get('name', c.get('code')): c.get('code')
                                     for c in st.session_state.ss_carriers}
                        if _carriers:
                            # Preselect whatever carrier/service/package is
                            # already preset on the order in ShipStation.
                            _pre_car = order.get('carrierCode')
                            _pre_svc = order.get('serviceCode')
                            _pre_pkg = order.get('packageCode')
                            _pre_dims = order.get('dimensions') or {}
                            lc1, lc2 = st.columns(2)
                            with lc1:
                                _ci = (list(_carriers.values()).index(_pre_car)
                                       if _pre_car in _carriers.values() else 0)
                                _cname = st.selectbox("Carrier", list(_carriers),
                                                      index=_ci,
                                                      key=f"lbl_car_{oid}")
                                _ccode = _carriers[_cname]
                            try:
                                _svc = st.session_state.ss_opts_cache.get(_ccode + '_svc') or \
                                    ss_list_services(ss_key, ss_secret, _ccode)
                                st.session_state.ss_opts_cache[_ccode + '_svc'] = _svc
                                _pkg = st.session_state.ss_opts_cache.get(_ccode + '_pkg') or \
                                    ss_list_packages(ss_key, ss_secret, _ccode)
                                st.session_state.ss_opts_cache[_ccode + '_pkg'] = _pkg
                            except Exception as e:
                                st.error(f"Carrier options failed: {e}")
                                _svc, _pkg = [], []
                            _svc_map = {s.get('name', s.get('code')): s.get('code') for s in _svc}
                            # Standard carrier packages + account custom
                            # boxes (name -> (code, dims)).
                            _pk_opts = _package_options(ss_key, ss_secret, _ccode)
                            _pdk = (_dims_key(_pre_dims.get('length'),
                                              _pre_dims.get('width'),
                                              _pre_dims.get('height'))
                                    if _pre_dims else '')
                            if _pdk and not any(
                                    _dd and _dims_key(_dd['length'], _dd['width'],
                                                      _dd['height']) == _pdk
                                    for _, _dd in _pk_opts.values()):
                                _pk_opts[
                                    f"{_pre_dims.get('length')} x {_pre_dims.get('width')} x "
                                    f"{_pre_dims.get('height')} in box (order preset)"] = (
                                        _pre_pkg or 'package', dict(_pre_dims))
                            elif not _pdk and _pre_pkg and _pre_pkg not in [
                                    _c2 for _c2, _ in _pk_opts.values()]:
                                _pk_opts[f"{_pre_pkg} (order preset)"] = (_pre_pkg, None)
                            with lc2:
                                _si = (list(_svc_map.values()).index(_pre_svc)
                                       if _svc_map and _pre_svc in _svc_map.values() else 0)
                                # Multi-item orders usually outgrow the preset
                                # Priority Mail box - default those to Ground
                                # Advantage when the carrier offers it.
                                if _multi and (not _pre_svc or
                                               'priority' in str(_pre_svc).lower()):
                                    _ga = next(
                                        (_k for _k, _c2 in _svc_map.items()
                                         if 'ground advantage' in str(_k).lower()
                                         or 'ground_advantage' in str(_c2).lower()
                                         or 'first_class' in str(_c2).lower()), None)
                                    if _ga is not None:
                                        _si = list(_svc_map).index(_ga)
                                _sname = st.selectbox("Service", list(_svc_map) or ['(none)'],
                                                      index=_si,
                                                      key=f"lbl_svc_{oid}")
                                _pi = 0
                                if _pdk:
                                    for _i2, (_pn2, (_pc2, _dd)) in enumerate(_pk_opts.items()):
                                        if _dd and _dims_key(
                                                _dd['length'], _dd['width'],
                                                _dd['height']) == _pdk:
                                            _pi = _i2
                                            break
                                elif _pre_pkg:
                                    for _i2, (_pn2, (_pc2, _dd)) in enumerate(_pk_opts.items()):
                                        if _pc2 == _pre_pkg:
                                            _pi = _i2
                                            break
                                _pname = st.selectbox("Package", list(_pk_opts) or ['(none)'],
                                                      index=_pi,
                                                      key=f"lbl_pkg_{oid}")
                            if _pre_svc and _pre_svc not in _svc_map.values():
                                st.caption(f"ShipStation preset '{_pre_svc}' isn't offered "
                                           f"by {_cname} here - pick manually.")
                            _w = (order.get('weight') or {}).get('value') or 16
                            lw1, lw2 = st.columns(2)
                            with lw1:
                                _wt = st.number_input("Weight (oz)", min_value=0.0,
                                                      value=float(_w), key=f"lbl_w_{oid}")
                            with lw2:
                                _test = st.checkbox("Test label (no postage)",
                                                    value=False, key=f"lbl_test_{oid}",
                                                    help="USPS/Stamps.com supports free test labels")
                            if st.button(f"Create label for {order.get('orderNumber', oid)}",
                                         type="primary", key=f"lbl_go_{oid}"):
                                if not _svc_map or not _pk_opts:
                                    st.error("Pick a carrier that has services/packages available.")
                                else:
                                    with st.spinner("Purchasing label..."):
                                        try:
                                            _pcode, _pdims = _pk_opts.get(
                                                _pname, (None, None))
                                            resp = ss_create_label(
                                                ss_key, ss_secret, oid,
                                                carrier_code=_ccode,
                                                service_code=_svc_map[_sname],
                                                package_code=_pcode,
                                                weight_oz=_wt, test=_test,
                                                dimensions=_pdims)
                                            _lpdf = label_pdf_bytes(resp)
                                            if _lpdf[:4] == b'%PDF':
                                                _lpdf = _label_sheet(
                                                    [order], _lpdf, dims=_pdims,
                                                    pkg_name=(_pname
                                                              if _pname != '(none)'
                                                              else None))
                                            if _test:
                                                # Test label - print only. No
                                                # Sage order, no packing row;
                                                # order stays in the list.
                                                st.session_state._print_test_pdf = _lpdf
                                                st.session_state._card_info = (
                                                    "Test label for "
                                                    f"{order.get('orderNumber', oid)}"
                                                    " - no Sage order created.")
                                            else:
                                                st.session_state.ss_labels[oid] = {
                                                    'tracking': resp.get(
                                                        'trackingNumber', ''),
                                                    'pdf': _lpdf}
                                                # Queue the Sage sales order +
                                                # packing row, same as batch.
                                                if sage_queue_configured():
                                                    try:
                                                        _sdf = build_sage_sales_orders(
                                                            build_shipstation_order_invoice(
                                                                order,
                                                                ('shipstation', oid),
                                                                st.session_state
                                                                .ss_store_map)['df'])
                                                        sage_queue_push(_sdf)
                                                        create_open_orders(_sdf)
                                                    except Exception as e2:
                                                        st.session_state._card_warn = (
                                                            "Label created but the "
                                                            f"Sage push failed: {e2}")
                                                st.session_state._print_card = oid
                                            st.rerun()
                                        except Exception as e:
                                            st.error(f"Label failed: {label_error_message(e)}")
                                            st.markdown(
                                                f"[🔧 Fix order in ShipStation]({order_web_url(oid)}) "
                                                f"— search order **{order.get('orderNumber', oid)}** "
                                                "and correct the ship-to address")

        # Labeled orders leave the list above; their PDFs stay reachable
        # here for reprints until cleared.
        if st.session_state.get('_card_info'):
            st.success(st.session_state.pop('_card_info'))
        if st.session_state.get('_card_warn'):
            st.warning(st.session_state.pop('_card_warn'))
        _pc = st.session_state.pop('_print_card', None)
        if _pc and _pc in st.session_state.ss_labels:
            _auto_print_pdf(st.session_state.ss_labels[_pc]['pdf'])
        _tpdf = st.session_state.pop('_print_test_pdf', None)
        if _tpdf:
            _auto_print_pdf(_tpdf)
        if st.session_state.ss_labels:
            with st.expander(f"✅ {len(st.session_state.ss_labels)} labeled order(s)",
                             expanded=False):
                for _oid, _lb in st.session_state.ss_labels.items():
                    _num = next(
                        (str(o.get('orderNumber')) for o in st.session_state.ss_orders
                         if str(o.get('orderId') or o.get('orderKey') or '') == _oid),
                        _oid)
                    _rc1, _rc2 = st.columns([4, 1])
                    with _rc1:
                        st.download_button(
                            f"📥 {_num} — {_lb.get('tracking','')}", _lb['pdf'],
                            file_name=f"label-{_num}.pdf", mime="application/pdf",
                            key=f"re_{_oid}")
                    with _rc2:
                        if st.button("🖨️ Print", key=f"rp_{_oid}"):
                            st.session_state._print_card = _oid
                            st.rerun()
                if st.button("Clear labeled list", key="clear_labeled"):
                    st.session_state.ss_labels = {}
                    st.rerun()

        # --- Batch label printing ---
        _sel_orders = [
            o for o in st.session_state.ss_orders
            if str(o.get('orderId') or o.get('orderKey') or '') in st.session_state.ss_selected
            and str(o.get('orderId') or o.get('orderKey') or '') not in st.session_state.ss_labels]
        if st.session_state.ss_selected or st.session_state.ss_batch_pdf:
            st.divider()
            st.subheader("🏷️ Batch Labels")
            for kind, line in st.session_state.ss_batch_results:
                st.write(line)
                if kind == 'fail':
                    st.markdown(
                        f"&nbsp;&nbsp;&nbsp;&nbsp;[🔧 Fix in ShipStation]({order_web_url('')}) "
                        "— correct the ship-to address, then retry")
            if st.session_state.ss_batch_pdf:
                st.download_button(
                    "📥 Download batch labels PDF",
                    st.session_state.ss_batch_pdf,
                    file_name="batch-labels.pdf",
                    mime="application/pdf",
                    type="primary")
                if st.button("🖨️ Print labels", key="batch_print"):
                    st.session_state._print_batch = True
                    st.rerun()
                # Fire the browser print dialog on the merged PDF once -
                # set right after the batch completes and via the button.
                if st.session_state.get('_print_batch'):
                    _auto_print_pdf(st.session_state.ss_batch_pdf)
                    st.session_state._print_batch = False
                if st.button("Clear batch"):
                    st.session_state.ss_batch_pdf = None
                    st.session_state.ss_batch_results = []
                    st.session_state.ss_selected = set()
                    st.rerun()
            # The new-batch options render whether or not a finished batch is
            # still in reprint mode above - no Clear-batch ritual needed to
            # start the next run. Running a new batch replaces the printable
            # PDF, so warn when one is still hanging around.
            if not _sel_orders:
                if not st.session_state.ss_batch_pdf:
                    st.info("Selected orders already have labels.")
            else:
                if st.session_state.ss_batch_pdf:
                    st.divider()
                    st.write("**Start a new batch** ⬇ — print or download the "
                             "finished batch above first; a new run replaces it.")
                st.caption(f"{len(_sel_orders)} order(s) selected — each ships with "
                           "the carrier/service/package preset already set in "
                           "ShipStation.")
                _btest = st.checkbox("Test labels (no postage)", value=False,
                                     key='batch_test')
                _bcombine = st.checkbox(
                    "Combine same-address orders into single labels",
                    value=True, key='batch_combine',
                    help="Orders going to the same ship-to get one label; "
                         "siblings are marked shipped with the same tracking")
                _bso = sage_queue_configured() and st.checkbox(
                    "Create sales orders in Sage",
                    value=True, key='batch_sage_so',
                    help="Queue each shipped order's sales order into Sage "
                         "when the labels are created")
                _bpick = st.checkbox(
                    "Include pick list (last page of labels PDF)",
                    value=True, key='batch_picklist',
                    help="Append a combined pick sheet as the final page of "
                         "the batch PDF so it prints with the labels")
                _groups = {}
                for o in _sel_orders:
                    _ak = (_addr_key(o) if _bcombine else None) or (
                        '__solo__' + str(o.get('orderId') or o.get('orderKey') or ''))
                    _groups.setdefault(_ak, []).append(o)
                work_groups = list(_groups.values())

                # Combined orders share one box - the single-order preset
                # weight/dims no longer apply, so make them editable here.
                _comb = {k: g for k, g in _groups.items() if len(g) > 1}
                if _comb:
                    st.write("**Combined shipments** — set the shared box's "
                             "weight and dimensions:")
                    for _ak, _g in _comb.items():
                        _nums = ' + '.join(str(x.get('orderNumber')) for x in _g)
                        _nm = (_g[0].get('shipTo') or {}).get('name', '')
                        _pd = _g[0].get('dimensions') or {}
                        _aw = sum(float((x.get('weight') or {}).get('value') or 0)
                                  for x in _g)
                        st.caption(f"📦 {_nums} → {_nm}")
                        _pk_opts = _package_options(
                            ss_key, ss_secret, _g[0].get('carrierCode') or '')
                        # Preselect the package matching the primary order's
                        # preset dims (usually its single-order box).
                        _pdef = 0
                        _pdk = _dims_key(_pd.get('length'), _pd.get('width'),
                                         _pd.get('height'))
                        for _pi2, (_pn, (_pc2, _dd)) in enumerate(_pk_opts.items()):
                            if _dd and _dims_key(_dd['length'], _dd['width'],
                                                 _dd['height']) == _pdk:
                                _pdef = _pi2
                                break
                        cw, cp = st.columns([1, 3])
                        with cw:
                            st.number_input("Weight (oz)", min_value=0.0,
                                            value=float(_aw or 0.0),
                                            key=f"cbw_{_ak}")
                        with cp:
                            st.selectbox("Package", list(_pk_opts) or ['(none)'],
                                         index=_pdef, key=f"cbp_{_ak}")

                _n_labels = len(work_groups)
                if st.button(
                        f"Create {_n_labels} label(s) for {len(_sel_orders)} order(s)",
                        type="primary", key='batch_go'):
                    results, pdfs = [], []
                    so_orders = []  # orders whose labels succeeded - for the Sage push
                    total_units = sum(len(g) for g in work_groups)
                    done = 0
                    prog = st.progress(0, text="Creating labels...")
                    for grp in work_groups:
                        primary = grp[0]
                        oid2 = str(primary.get('orderId') or primary.get('orderKey') or '')
                        nums = ', '.join(str(x.get('orderNumber')) for x in grp)
                        _ak = (_addr_key(primary) if _bcombine else None) or (
                            '__solo__' + oid2)
                        _dims = primary.get('dimensions')
                        _pkg_code = primary.get('packageCode')
                        if len(grp) > 1:
                            # Combined box: packer-set weight + picked package.
                            wt = st.session_state.get(f"cbw_{_ak}") or 0
                            _pk_opts = _package_options(
                                ss_key, ss_secret, primary.get('carrierCode') or '')
                            _choice = _pk_opts.get(
                                st.session_state.get(f"cbp_{_ak}"))
                            if _choice:
                                _pkg_code, _dims = _choice
                        else:
                            wt = sum(float((x.get('weight') or {}).get('value') or 0)
                                     for x in grp)
                        _car = primary.get('carrierCode')
                        _svc = primary.get('serviceCode')
                        if not (_car and _svc and _pkg_code):
                            # Preset incomplete - use this order's card picks
                            # (the per-order label section above the batch).
                            if not st.session_state.ss_carriers:
                                try:
                                    st.session_state.ss_carriers = ss_list_carriers(ss_key, ss_secret)
                                except Exception:
                                    pass
                            _car = _car or {c.get('name', c.get('code')): c.get('code')
                                            for c in st.session_state.ss_carriers}.get(
                                                st.session_state.get(f"lbl_car_{oid2}"))
                            if _car:
                                _sv2 = st.session_state.ss_opts_cache.get(str(_car) + '_svc') or []
                                _svc = _svc or {s.get('name', s.get('code')): s.get('code')
                                                for s in _sv2}.get(
                                                    st.session_state.get(f"lbl_svc_{oid2}"))
                                _ppn = st.session_state.get(f"lbl_pkg_{oid2}")
                                if _ppn and _ppn != '(none)':
                                    _pkc = _package_options(
                                        ss_key, ss_secret, _car).get(_ppn)
                                    if _pkc:
                                        _pkg_code, _dims = _pkc
                            if len(grp) == 1:
                                wt = float(st.session_state.get(f"lbl_w_{oid2}") or wt)
                        if not (_car and _svc and _pkg_code):
                            results.append(('fail',
                                f"⚠️ {nums}: no shipping preset in ShipStation — "
                                "set carrier/service/package there first"))
                        else:
                            # Resolve a display name (and dims for standard
                            # packages) for the sheet's box line. _sdims is
                            # display-only - the API call keeps _dims as-is.
                            _pname2 = (st.session_state.get(f"cbp_{_ak}")
                                       if len(grp) > 1 else None)
                            if _pname2 == '(none)':
                                _pname2 = None
                            _sdims = _dims
                            if not _pname2 and _pkg_code != 'package':
                                for _n2, (_c2, _d2) in _package_options(
                                        ss_key, ss_secret, _car).items():
                                    if _c2 == _pkg_code:
                                        _pname2 = _n2
                                        if not _sdims:
                                            _sdims = _d2
                                        break
                            if not _pname2 and _sdims:
                                _pname2 = custom_package_names().get(_dims_key(
                                    _sdims.get('length'), _sdims.get('width'),
                                    _sdims.get('height')))
                            try:
                                resp = ss_create_label(
                                    ss_key, ss_secret, oid2,
                                    carrier_code=_car,
                                    service_code=_svc,
                                    package_code=_pkg_code,
                                    weight_oz=wt, test=_btest,
                                    dimensions=_dims)
                                track = resp.get('trackingNumber', '')
                                pdf = label_pdf_bytes(resp)
                                if pdf[:4] == b'%PDF':
                                    pdf = _label_sheet(grp, pdf, dims=_sdims,
                                                       pkg_name=_pname2)
                                    pdfs.append(pdf)
                                if not _btest:
                                    # Test labels leave orders listed and
                                    # unshipped - no Sage/marketplace effects.
                                    st.session_state.ss_labels[oid2] = {
                                        'tracking': track, 'pdf': pdf}
                                    for sib in grp[1:]:
                                        sib_id = str(sib.get('orderId') or sib.get('orderKey') or '')
                                        try:
                                            ss_mark_as_shipped(
                                                ss_key, ss_secret, sib_id,
                                                _car, track,
                                                notify_marketplace=True)
                                            st.session_state.ss_labels[sib_id] = {
                                                'tracking': track, 'pdf': pdf}
                                        except Exception as e2:
                                            results.append(('fail',
                                                f"⚠️ {sib.get('orderNumber')}: label created but "
                                                f"not marked shipped - {label_error_message(e2)}"))
                                tag = f" (combined {len(grp)} orders)" if len(grp) > 1 else ""
                                results.append(('ok',
                                    f"✅ {'TEST ' if _btest else ''}{nums}{tag}: {track}"))
                                so_orders.extend(grp)
                            except Exception as e:
                                results.append(('fail', f"❌ {nums}: {label_error_message(e)}"))
                        done += len(grp)
                        prog.progress(done / total_units)
                    prog.empty()
                    if _bso and not _btest and so_orders:
                        try:
                            _sdf = build_sage_sales_orders(pd.concat(
                                [build_shipstation_order_invoice(
                                    _o2,
                                    ('shipstation', str(_o2.get('orderId')
                                                      or _o2.get('orderKey') or '')),
                                    st.session_state.ss_store_map)['df']
                                 for _o2 in so_orders], ignore_index=True))
                            _sent, _skipped = sage_queue_push(_sdf)
                            _packed, _ = create_open_orders(_sdf)
                            results.append(('ok',
                                f"🧾 Sage: {len(_sent)} sales order(s) queued"
                                + (f" ({len(_skipped)} already queued)"
                                   if _skipped else "")))
                        except Exception as e3:
                            results.append(('fail',
                                f"⚠️ Sage sales orders failed: {e3}"))
                    if pdfs:
                        # Append a pick list of the shipped orders so the
                        # one print job carries labels + pick sheet. Each
                        # order rebuilds independently - one bad order drops
                        # out of the sheet instead of silently killing it.
                        if _bpick:
                            try:
                                _pl_in = []
                                _pl_bad = []
                                for _o in so_orders:
                                    try:
                                        _pl_in.append((
                                            str(_o.get('orderNumber', '')),
                                            build_shipstation_order_invoice(
                                                _o, ('shipstation',
                                                     str(_o.get('orderId')
                                                          or _o.get('orderKey') or '')),
                                                st.session_state.ss_store_map)['df']))
                                    except Exception:
                                        _pl_bad.append(str(_o.get('orderNumber', '')))
                                _pl = build_pick_list_pdf(_pl_in) if _pl_in else None
                                if _pl:
                                    pdfs.append(_pl)
                                    results.append(('ok',
                                        "📋 Pick list appended - last page(s) "
                                        "of the labels PDF"))
                                if _pl_bad:
                                    results.append(('fail',
                                        f"⚠️ Pick list missing order(s): "
                                        f"{', '.join(_pl_bad)} - print it from "
                                        "the Download button below"))
                            except Exception as _epl:
                                results.append(('fail',
                                    f"⚠️ Pick list page failed to build: {_epl} "
                                    "- use the Download button below"))
                        st.session_state.ss_batch_pdf = _merge_pdfs(pdfs)
                        st.session_state._print_batch = True
                    else:
                        for kind, line in results:
                            st.write(line)
                    st.session_state.ss_batch_results = results
                    st.rerun()

        _ss_pick = [(inv['name'], inv['df']) for inv in st.session_state.invoices
                    if inv['df'] is not None and not inv['df'].empty and (
                        inv['name'].startswith('ShipStation')
                        or ('Comments' in inv['df'].columns
                            and inv['df']['Comments'].astype(str).str.contains(
                                'shipstation', case=False).any()))]
        if _ss_pick:
            st.download_button(
                "🖨 Download pick list PDF (ShipStation orders)",
                data=build_pick_list_pdf(_ss_pick),
                file_name="pick-list.pdf",
                mime="application/pdf",
                help="Printable pick list of the ShipStation orders in the queue")

    st.divider()
    st.subheader("Upload Order File(s)")
    uploaded_files = st.file_uploader(
        "Choose PDF order(s) or ShipStation CSV export(s)",
        type=['pdf', 'csv'],
        accept_multiple_files=True,
        key=f"pdf_uploader_{st.session_state.upload_version}",
        help="Upload PDF order documents or ShipStation CSV exports - each becomes a card below, all export to one CSV"
    )

    if uploaded_files:
        existing = {inv['key'] for inv in st.session_state.invoices}
        for uf in uploaded_files:
            file_key = ('upload', uf.name, uf.size)
            if file_key not in existing:
                raw = bytes(uf.getbuffer())
                if uf.name.lower().endswith('.csv'):
                    inv = build_csv_invoice(raw, uf.name, file_key)
                else:
                    inv = build_invoice(raw, uf.name, file_key)
                st.session_state.invoices.append(inv)
                existing.add(file_key)

    # --- Invoice queue: one card per order, PDF left / data right ---
    if st.session_state.invoices:
        st.divider()
        st.subheader(f"Orders in Queue ({len(st.session_state.invoices)})")

        # Sage customer list for the per-card selector
        customers_df = load_customers()
        cust_numbers = [n for n in customers_df['Customer Number'] if str(n).strip()]
        cust_names = dict(zip(customers_df['Customer Number'], customers_df['Customer Name']))



        _lbl_ids = st.session_state.ss_labels
        for idx, inv in enumerate(st.session_state.invoices):
            # Labeled ShipStation orders are processed - out of the queue.
            if inv['key'][:1] == ('shipstation',) and inv['key'][1] in _lbl_ids:
                continue
            _order_card(idx, inv, cust_numbers, cust_names)

        # --- Combined validation & export ---
        # Last-chance vendor resolution so the export always carries Sage
        # customer numbers even if a card's table state is stale.
        for inv in st.session_state.invoices:
            resolve_vendor(inv)
        all_dfs = [inv['df'] for inv in st.session_state.invoices
                   if inv['df'] is not None and not inv['df'].empty
                   and not (inv['key'][:1] == ('shipstation',)
                            and inv['key'][1] in _lbl_ids)]
        if all_dfs:
            combined = pd.concat(all_dfs, ignore_index=True)

            # Numeric coercion + fill missing totals
            for col in ['Quantity', 'Unit Price', 'Price', 'Total']:
                if col in combined.columns:
                    combined[col] = pd.to_numeric(combined[col], errors='coerce').fillna(0)
            price_col = 'Unit Price' if 'Unit Price' in combined.columns else ('Price' if 'Price' in combined.columns else None)
            if price_col and 'Quantity' in combined.columns and 'Total' in combined.columns:
                mask = (combined['Total'].isna()) | (combined['Total'] == 0)
                combined.loc[mask, 'Total'] = combined.loc[mask, 'Quantity'] * combined.loc[mask, price_col]

            # Calculation error check across all invoices
            errors = []
            if price_col and 'Quantity' in combined.columns and 'Total' in combined.columns:
                for ridx, row in combined.iterrows():
                    try:
                        qty = float(row['Quantity']) if pd.notna(row['Quantity']) else 0
                        price = float(row[price_col]) if pd.notna(row[price_col]) else 0
                        total = float(row['Total']) if pd.notna(row['Total']) else 0
                        calculated_total = qty * price
                        if abs(calculated_total - total) > 0.01:
                            errors.append({
                                'Row': ridx,
                                'Item': row.get('Description', 'Unknown'),
                                'Quantity': qty,
                                'Price': price,
                                'Total Listed': total,
                                'Total Calculated': calculated_total,
                                'Difference': calculated_total - total
                            })
                    except (ValueError, TypeError):
                        continue

            try:
                export_card = st.container(border=True)
            except TypeError:
                export_card = st.container()
            with export_card:
                if errors:
                    st.error(f"⚠️ Found {len(errors)} calculation error(s):")
                    st.dataframe(pd.DataFrame(errors), use_container_width=True)
                    if st.button("🧮 Auto-Calculate All Totals", type="primary"):
                        for inv in st.session_state.invoices:
                            df2 = inv['df']
                            if df2 is not None and not df2.empty and price_col and 'Quantity' in df2.columns:
                                df2['Quantity'] = pd.to_numeric(df2['Quantity'], errors='coerce').fillna(0)
                                df2[price_col] = pd.to_numeric(df2[price_col], errors='coerce').fillna(0)
                                df2['Total'] = df2['Quantity'] * df2[price_col]
                                inv['df'] = df2
                                bump_editor(inv)
                        st.rerun()
                else:
                    st.success(f"✅ All calculations correct across {len(all_dfs)} order(s), {len(combined)} line item(s)")

                st.subheader("Export Combined CSV")
                sage_df = build_sage_sales_orders(combined)
                n_tx = int((sage_df['SO/Proposal Distribution'] == 1).sum())
                st.caption(f"{len(sage_df)} line item(s) across {n_tx} Sage sales order(s) "
                           "- Sage 50 Sales Order Journal (SO.CSV) layout. "
                           "ShipStation orders merge into one sales order under customer 100B.")
                if not os.getenv('SAGE_AR_ACCOUNT') or not os.getenv('SAGE_GL_ACCOUNT'):
                    st.caption("Using built-in defaults: AR account 12000, G/L account 30500 "
                               "- override in Settings if needed.")
                # Cell edits rerun only their card fragment, so this
                # preview can lag the editor until a full rerun. The
                # actual download/send always rebuilds from the latest
                # data - the refresh button just forces a render.
                _pc1, _pc2 = st.columns([5, 1])
                with _pc1:
                    st.caption("Preview may lag behind in-table edits - "
                               "download and Send to Sage always use your "
                               "latest data.")
                with _pc2:
                    st.button("↻ Refresh", key="refresh_export",
                              use_container_width=True)
                with st.expander("Preview SO.CSV data (Sage format)", expanded=False):
                    st.dataframe(sage_df, use_container_width=True)
                ec1, ec2, ec3 = st.columns(3)
                with ec1:
                    st.download_button(
                        label="📥 Download SO.CSV for Sage 50",
                        data=sage_df.to_csv(index=False),
                        file_name="SO.CSV",
                        mime="text/csv",
                        type="primary",
                        use_container_width=True
                    )
                with ec2:
                    if sage_queue_configured():
                        if st.button("🚀 Send to Sage", use_container_width=True,
                                     help="Queue these orders for the desktop "
                                          "bridge to post into Sage 50"):
                            bad = set()
                            for _col in ('Date of Order', 'Ship By Date'):
                                if _col in combined.columns:
                                    for _v in combined[_col]:
                                        _s = str(_v).strip()
                                        if not _s or _s.lower() in ('nan', 'none', 'nat'):
                                            continue
                                        try:
                                            pd.to_datetime(_s)
                                        except Exception:
                                            bad.add(f"{_col} '{_s}'")
                            if bad:
                                st.error("Invalid date(s) — fix before sending: "
                                         + "; ".join(sorted(bad)[:6]))
                            else:
                                try:
                                    sent, skipped = sage_queue_push(sage_df)
                                    msg = f"Queued {len(sent)} order(s) for Sage."
                                    if skipped:
                                        msg += (f" {len(skipped)} already in the queue "
                                                "(unchanged orders are never re-posted).")
                                    packed_new, _ = create_open_orders(sage_df)
                                    if packed_new:
                                        msg += f" {len(packed_new)} released to packing."
                                    # Keep each order's source document so the
                                    # packing page can display it for the
                                    # packer's ship-to double-check. PDF orders
                                    # store the PDF; plain-email orders (e.g.
                                    # Summit - no attachment) store the email
                                    # body text instead.
                                    doc_map = {}
                                    for _inv in st.session_state.invoices:
                                        if _inv.get('df') is None or 'Purchase Order Number' not in _inv['df'].columns:
                                            continue
                                        if _inv.get('pdf_bytes'):
                                            _doc = (_inv['name'], _inv['pdf_bytes'], None)
                                        elif _inv.get('extracted_text'):
                                            _em = _inv.get('email') or {}
                                            _hdr = ''
                                            if _em:
                                                _hdr = (f"From: {_em.get('sender', '')}\n"
                                                        f"Date: {_em.get('date', '')}\n"
                                                        f"Subject: {_em.get('subject', '')}\n"
                                                        + '-' * 40 + '\n\n')
                                            _doc = (_inv['name'], None,
                                                    _hdr + _inv['extracted_text'])
                                        else:
                                            continue
                                        for _po in _inv['df']['Purchase Order Number'].astype(str):
                                            doc_map[_po] = _doc
                                    try:
                                        store_order_docs(sage_df, doc_map)
                                    except Exception:
                                        pass
                                    st.success(msg)
                                    # Auto-open the print dialog on the
                                    # order pick sheets right after send.
                                    _auto_print_html(
                                        _orders_print_html(sage_df))
                                except Exception as e:
                                    st.error(f"Queue push failed: {e}")
                    else:
                        st.caption("Supabase not configured - see sage_bridge/README.md")
                with ec3:
                    if st.button("🧹 Clear All Orders", use_container_width=True):
                        st.session_state.invoices = []
                        st.session_state.upload_version += 1
                        st.rerun()

                if sage_queue_configured():
                    with st.expander("🖨️ Print order sheets"):
                        st.caption("One printable page per sales order — "
                                   "click the Print button inside the sheet.")
                        components.html(_orders_print_html(sage_df),
                                        height=520, scrolling=True)

                if sage_queue_configured():
                    with st.expander("📤 Sage queue status"):
                        try:
                            rows = sage_queue_status()
                            if rows:
                                qdf = pd.DataFrame([{
                                    'Status': r['status'],
                                    'Sage SO #': r.get('sage_order_no') or '',
                                    'Customer PO': (r.get('payload') or {}).get('customer_po', ''),
                                    'Error': (r.get('error') or '')[:120],
                                    'Queued': str(r.get('created_at', ''))[:19],
                                } for r in rows])
                                st.dataframe(qdf, use_container_width=True,
                                             hide_index=True)
                            else:
                                st.caption("Queue is empty.")
                        except Exception as e:
                            st.error(f"Could not load queue: {e}")

elif page == "Create Invoices":
    st.header("📦 Create Invoices")
    st.caption("Packing list: enter the quantity actually packaged on each "
               "line, then mark the order. Partial shipments invoice what's "
               "packed — the balance stays open in Sage as a backorder, and "
               "the order stays here until the last item ships.")

    if not sage_queue_configured():
        st.warning("Supabase not configured - see sage_bridge/README.md")
    else:
        show_done = st.checkbox("Show completed orders", value=False)
        try:
            open_orders = list_open_orders(include_done=show_done)
        except Exception as e:
            open_orders = []
            st.error(f"Could not load open orders: {e}")
        if not open_orders:
            st.info("No open sales orders.")
        badge = {'open': '🟡', 'short': '🟠', 'partial': '🟠', 'complete': '✅'}
        for o in open_orders:
            so_no = o.get('sage_order_no') or '—'
            title = (f"{badge.get(o['status'], '⚪')} SO {so_no} · "
                     f"{o.get('customer_id', '')} · {o.get('customer_po', '')}")
            if o.get('packed_by'):
                title += f" · packed by {o['packed_by']}"
            with st.expander(title, expanded=(o['status'] != 'complete')):
                raw_lines = o.get('lines') or []
                for l in raw_lines:
                    if l.get('stock_warning'):
                        st.warning(f"⚠️ {l.get('item_id')}: {l['stock_warning']}")
                        for c in (l.get('stock_components') or []):
                            ac1, ac2, ac3 = st.columns([4, 2, 2])
                            ac1.markdown(f"**{c['item']}** — need {c['need']:g}, have {c['have']:g}")
                            adj_q = ac2.number_input(
                                "receive qty", min_value=0.0, step=1.0,
                                value=max(0.0, float(c['need']) - float(c['have'])),
                                key=f"stadj_{o['order_key']}_{l['item_id']}_{c['item']}",
                                label_visibility="collapsed")
                            if ac3.button("Adjust", key=f"stbtn_{o['order_key']}_{l['item_id']}_{c['item']}"):
                                if adj_q > 0:
                                    try:
                                        queue_inventory_adjustment(
                                            str(c['item']), float(adj_q),
                                            f"stock for {o.get('customer_po') or o['order_key']}")
                                        note_line_adjustment(o['order_key'], str(l['item_id']),
                                                             str(c['item']), float(adj_q))
                                        st.success(f"Queued +{adj_q:g} for {c['item']} — "
                                                   "re-save packed qty after it imports.")
                                    except Exception as e:
                                        st.error(f"Could not queue adjustment: {e}")
                        if l.get('adjust_note'):
                            st.caption(f"✓ {l['adjust_note']} — warning clears when the build imports")
                # Invoice preview prices come from the order's create-job
                # payload (cached per order).
                o_pl = st.session_state.setdefault('order_payloads', {})
                if o['order_key'] not in o_pl:
                    try:
                        o_pl[o['order_key']] = get_order_payload(o['order_key'])
                    except Exception:
                        o_pl[o['order_key']] = {}
                _unit = {str(l.get('item_id', '')): pd.to_numeric(l.get('unit_price'), errors='coerce')
                         for l in (o_pl[o['order_key']].get('lines') or [])}
                def _line_amt(item, pk):
                    p = pd.to_numeric(pk, errors='coerce')
                    pr = _unit.get(str(item), float('nan'))
                    return (round(float(p) * float(pr), 2)
                            if pd.notna(p) and pd.notna(pr) else None)
                # Ship-now model: the editable column is what ships in THIS
                # round - not cumulative. qty_packed on a line tracks the
                # in-flight quantity (queued/invoiced but not yet confirmed
                # shipped in Sage); the bridge decrements it as QuantityShipped
                # lands. Unshipped remainder stays open like Sage's SO view.
                _lp = st.session_state.get(f"lastpack_{o['order_key']}")
                def _pk(i, l):
                    if _lp and i < len(_lp) and _lp[i] not in (None, ''):
                        return _lp[i]
                    return None
                df = pd.DataFrame([{
                    'Item': l.get('item_id'),
                    'Description': ('⚙ ' if l.get('assembly') else '')
                                   + str(l.get('description') or ''),
                    'Ordered': l.get('qty_required'),
                    'Shipped': (l.get('qty_shipped') or 0),
                    'Ship Now': _pk(i, l),
                    'Line Total Amount': _line_amt(l.get('item_id'), _pk(i, l)),
                } for i, l in enumerate(raw_lines)])
                # Fully-covered check: every line's ordered qty is already
                # shipped or in flight. In that state there is nothing valid
                # left to enter - lock the editor and say loudly WHY the
                # order is still here (invoice held/failed/in transit),
                # instead of looking identical to an untouched order.
                _remaining = [max(0.0, float(l.get('qty_required') or 0)
                                  - float(l.get('qty_shipped') or 0)
                                  - float(l.get('qty_packed') or 0))
                              for l in raw_lines]
                _all_covered = (bool(raw_lines)
                                and all(r <= 0.0001 for r in _remaining))
                _any_inflight = any(float(l.get('qty_packed') or 0) > 0
                                    for l in raw_lines)
                _locked = (_all_covered and o['status'] != 'complete')
                if _any_inflight and o['status'] != 'complete':
                    import time as _time
                    _qs_key = f"qstate_{o['order_key']}"
                    _qs = st.session_state.get(_qs_key)
                    if not _qs or (_time.time() - _qs[0]) > 30:
                        try:
                            _qs = (_time.time(),
                                   get_order_queue_state(o['order_key']))
                        except Exception:
                            _qs = (_time.time(), [])
                        st.session_state[_qs_key] = _qs
                    _jobs = _qs[1]
                    _failed = [j for j in _jobs
                               if j.get('status') in ('error', 'failed')]
                    _held = [j for j in _jobs
                             if j.get('status') == 'pending' and j.get('error')]
                    _pending = [j for j in _jobs
                                if j.get('status') == 'pending'
                                and not j.get('error')]
                    if _failed:
                        st.error("❌ Invoice job failed in Sage — it will NOT "
                                 "post by itself and needs attention: "
                                 + str(_failed[0].get('error') or '(no error text)'))
                    elif _held:
                        st.warning("⏳ Invoice queued but held — "
                                   + str(_held[0].get('error') or '')
                                   + ". The order completes itself once this clears.")
                    elif _locked and _pending:
                        st.info("⏳ Invoice queued — the Sage bridge posts it on "
                                "its next sweep. Nothing more to enter: this "
                                "order closes itself when the invoice posts.")
                    elif _locked:
                        st.info("⏳ Everything on this order is shipped or "
                                "queued — it closes itself once Sage confirms. "
                                "Nothing more to enter.")
                _dis = (list(df.columns) if (o['status'] == 'complete' or _locked)
                        else ['Shipped', 'Line Total Amount'])
                _pv = st.session_state.setdefault(f"packver_{o['order_key']}", 0)
                _fc1, _fc2 = st.columns([4, 1])
                with _fc2:
                    if st.button("✅ Ship all remaining",
                                 key=f"fulfill_{o['order_key']}",
                                 help="Set every line's Ship Now = its unshipped remainder",
                                 disabled=(o['status'] == 'complete' or _locked),
                                 use_container_width=True):
                        st.session_state[f"lastpack_{o['order_key']}"] = [
                            max(0.0, float(l.get('qty_required') or 0)
                                - float(l.get('qty_shipped') or 0)
                                - float(l.get('qty_packed') or 0))
                            for l in raw_lines]
                        st.session_state[f"packver_{o['order_key']}"] = _pv + 1
                        st.rerun()
                ed = st.data_editor(
                    df, use_container_width=True,
                    key=f"open_{o['order_key']}_{_pv}",
                    disabled=_dis,
                    column_config={'Line Total Amount': st.column_config.NumberColumn(
                        format='$%.2f')})
                # If Ship Now changed vs what the table was built with, bump
                # the editor key and repaint once - the widget only returns
                # edited cells reliably, so the Line Total column would
                # otherwise lag one cell behind (last row staying blank).
                _norm = lambda v: [None if pd.isna(x) else x for x in v]
                st.session_state[f"lastpack_{o['order_key']}"] = list(ed['Ship Now'])
                if _norm(list(ed['Ship Now'])) != _norm(list(df['Ship Now'])):
                    st.session_state[f"packver_{o['order_key']}"] = _pv + 1
                    st.rerun()
                _inflight = [(str(l.get('item_id')), float(l.get('qty_packed') or 0))
                             for l in raw_lines if float(l.get('qty_packed') or 0) > 0]
                if _inflight:
                    st.caption("🚚 already queued for shipment: "
                               + ", ".join(f"{i} ×{q:g}" for i, q in _inflight))
                packed_by = ((st.session_state.user or {}).get('name', '')
                             if st.session_state.get('user') else '')

                # Freight + total stacked beneath the Ship Now column.
                inv_total = 0.0
                for _, _r in ed.iterrows():
                    _a = _line_amt(_r['Item'], _r['Ship Now'])
                    if _a is not None:
                        inv_total += float(_a)
                fr_q0 = st.session_state.get('freight_quotes', {}).get(o['order_key'])
                _fr = None
                if fr_q0:
                    _pick = st.session_state.get(f"frr_{o['order_key']}")
                    _lbl0 = {f"{q['name']} — ${q['amount']:.2f}"
                             + (f" ({q['transit']})" if q.get('transit') else ""): q
                             for q in fr_q0['quotes']}
                    _fr = _lbl0.get(_pick or '') if _pick != '(no freight)' else None
                _tc1, _tc2 = st.columns([3, 1])
                with _tc2:
                    st.markdown(f"Lines: ${inv_total:,.2f}")
                    st.markdown(f"Freight: ${(_fr['amount'] if _fr else 0):,.2f}")
                    st.markdown(f"**Total: ${inv_total + (_fr['amount'] if _fr else 0):,.2f}**")

                # --- Freight: quote FedEx negotiated rates, the selected
                # service's price rides onto the Sage invoice at Mark Complete.
                fr_q = st.session_state.setdefault('freight_quotes', {})
                fr_res = st.session_state.setdefault('freight_resid', {})
                fr_lbl = st.session_state.setdefault('freight_labels', {})
                fr_to = st.session_state.setdefault('freight_ship_to', {})
                if o['status'] != 'complete' and not fedex_configured():
                    st.caption("📦 FedEx freight not configured - set "
                               "FEDEX_CLIENT_ID / FEDEX_CLIENT_SECRET / "
                               "FEDEX_ACCOUNT_NUMBER in Secrets")
                if o['status'] != 'complete' and fedex_configured():
                    # Ship-to is editable - the fetched address prefills it and
                    # corrections feed the quote/label directly.
                    if o['order_key'] not in fr_to:
                        try:
                            fr_to[o['order_key']] = get_order_ship_to(o['order_key'])
                        except Exception:
                            fr_to[o['order_key']] = {}
                    a = fr_to[o['order_key']]
                    st.markdown("**📦 Ship via FedEx**")
                    fr_col, _sp = st.columns([1, 2])
                    with fr_col:
                        a['name'] = st.text_input("Name", a.get('name', ''),
                                                  key=f"frad0_{o['order_key']}")
                        a['line1'] = st.text_input("Address", a.get('line1', ''),
                                                   key=f"frad1_{o['order_key']}")
                        a['line2'] = st.text_input("Address 2", a.get('line2', ''),
                                                   key=f"frad2_{o['order_key']}")
                        _c1, _c2, _c3 = st.columns([3, 1, 2])
                        a['city'] = _c1.text_input("City", a.get('city', ''),
                                                   key=f"frad3_{o['order_key']}")
                        a['state'] = _c2.text_input("ST", a.get('state', ''),
                                                    key=f"frad4_{o['order_key']}")
                        a['zip'] = _c3.text_input("ZIP", a.get('zip', ''),
                                                  key=f"frad5_{o['order_key']}")
                        resid = st.checkbox("Residential",
                                            value=bool(fr_res.get(o['order_key'])),
                                            key=f"frre_{o['order_key']}")
                        # Saved third-party billing for this customer
                        # auto-fills before the widgets render.
                        _profs = st.session_state.setdefault('fedex_profiles', {})
                        _ck = str(o.get('customer_id') or '')
                        if _ck and _ck not in _profs:
                            try:
                                _profs[_ck] = get_fedex_profile(_ck)
                            except Exception:
                                _profs[_ck] = {}
                        _prof = _profs.get(_ck) or {}
                        if _prof.get('acct'):
                            st.session_state.setdefault(
                                f"frtp_{o['order_key']}", True)
                            st.session_state.setdefault(
                                f"frtpa_{o['order_key']}", _prof['acct'])
                            st.session_state.setdefault(
                                f"frtpz_{o['order_key']}", _prof.get('zip', ''))
                        tpb = st.checkbox("Bill customer's FedEx account",
                                          key=f"frtp_{o['order_key']}",
                                          help="Third-party billing - FedEx "
                                               "charges the customer's account "
                                               "instead of ours")
                        if tpb:
                            st.text_input("Customer FedEx acct #",
                                          key=f"frtpa_{o['order_key']}")
                            st.text_input("Acct billing ZIP",
                                          key=f"frtpz_{o['order_key']}",
                                          help="ZIP on the customer's FedEx "
                                               "account - FedEx verifies it")
                            if _ck:
                                sb1, sb2 = st.columns(2)
                                with sb1:
                                    if st.button("💾 Save", key=f"frtps_{o['order_key']}",
                                                 use_container_width=True,
                                                 help="Remember this FedEx account "
                                                      "for this customer"):
                                        _a = st.session_state.get(
                                            f"frtpa_{o['order_key']}", '').strip()
                                        _z = st.session_state.get(
                                            f"frtpz_{o['order_key']}", '').strip()
                                        try:
                                            save_fedex_profile(_ck, _a, _z)
                                            _profs[_ck] = {'acct': _a, 'zip': _z}
                                            st.success(f"Saved for customer {_ck}")
                                        except Exception as e:
                                            st.error(f"Save failed: {e}")
                                with sb2:
                                    if _prof.get('acct') and st.button(
                                            "🗑 Remove", key=f"frtpd_{o['order_key']}",
                                            use_container_width=True,
                                            help="Forget this customer's saved account"):
                                        try:
                                            delete_fedex_profile(_ck)
                                        except Exception:
                                            pass
                                        _profs[_ck] = {}
                                        for _k2 in (f"frtp_{o['order_key']}",
                                                    f"frtpa_{o['order_key']}",
                                                    f"frtpz_{o['order_key']}"):
                                            st.session_state.pop(_k2, None)
                                        st.rerun()
                    with _sp:
                        # Original order PDF for the ship-to double-check.
                        _docs = st.session_state.setdefault('order_docs', {})
                        if o['order_key'] not in _docs:
                            try:
                                _docs[o['order_key']] = get_order_doc(o['order_key'])
                            except Exception as _e:
                                _docs[o['order_key']] = {'_err': str(_e)}
                        _doc = _docs[o['order_key']]
                        if _doc.get('pdf_b64'):
                            try:
                                import base64 as _b
                                import fitz
                                _pdf = fitz.open(stream=_b.b64decode(_doc['pdf_b64']),
                                                 filetype='pdf')
                                _pm = _pdf[0].get_pixmap(dpi=100)
                                st.image(_pm.tobytes('png'),
                                         caption=_doc.get('file_name') or 'order document')
                            except Exception:
                                st.caption("Couldn't render the stored order PDF.")
                        elif _doc.get('body_text'):
                            # Plain-email orders (e.g. Summit) have no PDF -
                            # show the original email body in the same spot.
                            st.caption(_doc.get('file_name') or 'order email')
                            try:
                                _ec = st.container(height=400)
                            except TypeError:
                                _ec = st.container()
                            with _ec:
                                st.text(_doc['body_text'])
                        elif _doc.get('_err'):
                            st.caption(f"Order doc lookup failed: {_doc['_err']}")
                        else:
                            st.caption("No document stored for this order.")
                    # One row per box: weight required, dims optional (FedEx
                    # bills by dimensional weight when given). Wide fields.
                    n_pkg = st.number_input("Packages", min_value=1, max_value=20,
                                            value=1, step=1,
                                            key=f"frnp_{o['order_key']}")
                    pkgs = []
                    for pi in range(int(n_pkg)):
                        _p = st.columns([1.5, 1.5, 1.5, 1.5, 4])
                        pw = _p[0].number_input(
                            f"Package {pi+1} weight (lb)" if n_pkg > 1 else "Weight (lb)",
                            min_value=0.1, value=10.0, step=0.5,
                            key=f"frw{pi}_{o['order_key']}")
                        pl = _p[1].number_input(
                            "L (in)", min_value=0.0, value=0.0,
                            step=0.5, key=f"frl{pi}_{o['order_key']}")
                        pwid = _p[2].number_input(
                            "W (in)", min_value=0.0, value=0.0, step=0.5,
                            key=f"frwd{pi}_{o['order_key']}")
                        ph = _p[3].number_input(
                            "H (in)", min_value=0.0, value=0.0, step=0.5,
                            key=f"frh{pi}_{o['order_key']}")
                        pk = {'weight': pw}
                        if pl and pwid and ph:
                            pk.update({'l': pl, 'w': pwid, 'h': ph})
                        pkgs.append(pk)
                    if n_pkg > 1:
                        st.caption(f"{int(n_pkg)} packages · "
                                   f"{sum(p['weight'] for p in pkgs):g} lb total")
                    quote = st.button("🚚 Get FedEx rates",
                                      key=f"frq_{o['order_key']}")
                    if quote:
                        try:
                            pkgs = [p for p in pkgs if p['weight'] > 0]
                            if not pkgs:
                                st.error("Add at least one package with a weight.")
                            else:
                                with st.spinner("Validating address + quoting FedEx..."):
                                    # Validate first: standardizes the address
                                    # and detects residential vs commercial,
                                    # which routes Ground vs Home Delivery.
                                    v = fedex_validate_address(a)
                                    a.update(v['address'])
                                    fr_res[o['order_key']] = v['residential']
                                    fr_q[o['order_key']] = {
                                        'packages': pkgs,
                                        'ship_to': dict(a),
                                        'addr_ok': v['ok'],
                                        'addr_notes': v['notes'],
                                        'quotes': fedex_get_rates(
                                            a, pkgs, v['residential'] or resid)}
                                st.rerun()
                        except Exception as e:
                            st.error(f"FedEx quote failed: {e}")
                    fq = fr_q.get(o['order_key'])
                    if fq and fq.get('quotes'):
                        n_pkg = len(fq.get('packages') or [])
                        tot_w = sum(p['weight'] for p in fq.get('packages') or [])
                        if fq.get('addr_ok'):
                            st.caption(f"📮 {fq['ship_to'].get('line1', '')}, "
                                       f"{fq['ship_to'].get('city', '')}, "
                                       f"{fq['ship_to'].get('state', '')} "
                                       f"{fq['ship_to'].get('zip', '')}"
                                       f"{' · residential' if fr_res.get(o['order_key']) else ''}"
                                       f" · {n_pkg} pkg · {tot_w:g} lb")
                        else:
                            st.warning("FedEx could not fully verify this address - "
                                       + '; '.join(fq.get('addr_notes') or ['check it in Sage']))
                        lbl = {f"{q['name']} — ${q['amount']:.2f}"
                               + (f" ({q['transit']})" if q.get('transit') else ""): q
                               for q in fq['quotes']}
                        st.radio("Freight service", ['(no freight)'] + list(lbl),
                                 key=f"frr_{o['order_key']}",
                                 label_visibility='collapsed')
                        # Label printing for the selected service. Deliberate
                        # click - creates a real, billed shipment. (ShipStation
                        # orders keep using ShipStation labels instead.)
                        pick = st.session_state.get(f"frr_{o['order_key']}")
                        if pick and pick != '(no freight)':
                            if st.button(f"🏷 Confirm {lbl[pick]['name']} & print label",
                                         key=f"frl_{o['order_key']}",
                                         type='primary'):
                                try:
                                    _tp_acct = ''
                                    _tp_zip = ''
                                    if st.session_state.get(f"frtp_{o['order_key']}"):
                                        _tp_acct = st.session_state.get(
                                            f"frtpa_{o['order_key']}", '').strip()
                                        _tp_zip = st.session_state.get(
                                            f"frtpz_{o['order_key']}", '').strip()
                                    if st.session_state.get(f"frtp_{o['order_key']}") \
                                            and not _tp_acct:
                                        st.error("Enter the customer's FedEx "
                                                 "account number for third-party billing.")
                                    else:
                                        with st.spinner("Creating FedEx shipment..."):
                                            sh = fedex_create_shipment(
                                                fq['ship_to'], fq['packages'],
                                                lbl[pick]['service'],
                                                residential=fr_res.get(o['order_key'], False),
                                                ref=o.get('customer_po') or '',
                                                bill_account=_tp_acct or None,
                                                bill_zip=_tp_zip)
                                        fr_lbl[o['order_key']] = sh
                                        st.rerun()
                                except Exception as e:
                                    st.error(f"Label failed: {e}")
                        else:
                            st.caption("Select a FedEx service above to confirm "
                                       "shipping & print a label")
                    elif fq is not None:
                        st.caption("No account rates returned for this lane.")
                    lab = fr_lbl.get(o['order_key'])
                    if lab:
                        st.success(f"Tracking: {lab['tracking']}")
                        import base64 as _b64
                        if len(lab['labels']) == 1:
                            st.download_button(
                                "📥 Download label (PDF)",
                                data=_b64.b64decode(lab['labels'][0]),
                                file_name=f"fedex-{lab['tracking'] or o['order_key'][:8]}.pdf",
                                mime="application/pdf",
                                key=f"frdl_{o['order_key']}")
                        else:
                            import io as _io, zipfile as _zf
                            buf = _io.BytesIO()
                            with _zf.ZipFile(buf, 'w', _zf.ZIP_DEFLATED) as z:
                                for n_, l64 in enumerate(lab['labels'], 1):
                                    z.writestr(f"label-{n_}.pdf", _b64.b64decode(l64))
                            st.download_button(
                                f"📥 Download {len(lab['labels'])} labels (ZIP)",
                                data=buf.getvalue(),
                                file_name=f"fedex-{lab['tracking'] or o['order_key'][:8]}.zip",
                                mime="application/zip",
                                key=f"frdl_{o['order_key']}")
                bc1, bc2 = st.columns([4, 1])
                with bc1:
                    mark = st.button(
                        "🚚 Ship Now",
                        key=f"done_{o['order_key']}", type='primary',
                        disabled=(o['status'] == 'complete' or _locked),
                        help="Invoice the entered quantities in Sage. Whatever "
                             "isn't entered stays open as a backorder.",
                        use_container_width=True)
                with bc2:
                    if st.button("🗑", key=f"del_{o['order_key']}",
                                 help="Remove this order from the list",
                                 disabled=(o['status'] == 'complete'),
                                 use_container_width=True):
                        st.session_state[f"confirmdel_{o['order_key']}"] = True
                        st.rerun()
                if st.session_state.get(f"confirmdel_{o['order_key']}"):
                    _inflight_any = any(float(l.get('qty_packed') or 0) > 0
                                        for l in raw_lines)
                    st.warning("Remove this order — pick what applies:"
                               + (" ⚠️ quantities are still queued for shipment on "
                                  "this row!" if _inflight_any else ""))
                    rc1, rc2, rc3 = st.columns(3)
                    with rc1:
                        if st.button("🚫 Never happened — cancel it",
                                     key=f"delvoid_{o['order_key']}",
                                     help="Voids the Sage sales order AND removes "
                                          "the row. Use when the order should not exist.",
                                     use_container_width=True):
                            try:
                                if o.get('sage_order_no'):
                                    queue_order_void(o['order_key'],
                                                     o['sage_order_no'])
                                delete_open_order(o['order_key'])
                                st.session_state[f"confirmdel_{o['order_key']}"] = False
                                st.rerun()
                            except Exception as e:
                                st.error(f"Could not delete: {e}")
                    with rc2:
                        if st.button("✅ Done in Sage — just remove",
                                     key=f"delonly_{o['order_key']}",
                                     help="Use when the invoice was already entered "
                                          "manually in Sage. Nothing in Sage is touched.",
                                     use_container_width=True):
                            try:
                                delete_open_order(o['order_key'])
                                st.session_state[f"confirmdel_{o['order_key']}"] = False
                                st.rerun()
                            except Exception as e:
                                st.error(f"Could not remove: {e}")
                    with rc3:
                        if st.button("↩ Keep it",
                                     key=f"delkeep_{o['order_key']}",
                                     use_container_width=True):
                            st.session_state[f"confirmdel_{o['order_key']}"] = False
                            st.rerun()
                if mark:
                    try:
                        # Ship-now model: entries are what ships in THIS round.
                        # qty_packed on a line is the in-flight quantity
                        # (queued/invoiced but not yet confirmed in Sage's
                        # QuantityShipped - the bridge sync clears it as
                        # shipments land). Cap: ship_now + shipped + inflight
                        # can't exceed ordered. The sales order itself is
                        # never quantity-mangled - it stays open in Sage
                        # until fully shipped, and the shortage shows in
                        # Sage's backorder report.
                        over = []
                        for i, (_, r) in enumerate(ed.iterrows()):
                            prev = raw_lines[i] if i < len(raw_lines) else {}
                            if pd.notna(r['Ship Now']) and pd.notna(r['Ordered']):
                                total = (float(r['Ship Now'])
                                         + float(prev.get('qty_shipped') or 0)
                                         + float(prev.get('qty_packed') or 0))
                                if total > float(r['Ordered']) + 0.0001:
                                    over.append((str(r['Item']), total, float(r['Ordered'])))
                        if over:
                            raise ValueError(
                                "Ship Now + already shipped can't exceed Ordered: "
                                + ", ".join(f"{i} ({p:g} > {q:g})" for i, p, q in over))
                        if not o.get('sage_order_no'):
                            # Shipping before the bridge has processed the
                            # create job means no SO number (so no invoice job)
                            # and no assembly flags yet (so no builds) - the
                            # quantities would save with nothing queued behind
                            # them and the order would silently never process
                            # (SO 57434, 2026-12-18). Block instead: nothing
                            # saves, the user retries once the SO number lands.
                            raise ValueError(
                                "Sage hasn't finished creating this sales order yet "
                                "(it takes a minute or two after the batch). Nothing "
                                "was saved — wait a moment, refresh, and ship again. "
                                "If this persists beyond a few minutes, the Sage "
                                "order failed to create — check the Sage queue page.")
                        new_lines = []
                        builds = []
                        inv_lines = []
                        any_new = False
                        for i, (_, r) in enumerate(ed.iterrows()):
                            prev = raw_lines[i] if i < len(raw_lines) else {}
                            desc = re.sub(r'^⚙ ', '', str(r['Description']))
                            ship_now = (float(r['Ship Now'])
                                        if pd.notna(r['Ship Now']) else 0)
                            prev_inflight = float(prev.get('qty_packed') or 0)
                            prev_shipped = float(prev.get('qty_shipped') or 0)
                            prev_built = float(prev.get('built_qty') or 0)
                            inflight = prev_inflight + ship_now
                            new_line = {
                                'item_id': r['Item'],
                                'description': desc,
                                'qty_required': r['Ordered'],
                                'qty_packed': (inflight if inflight > 0 else None),
                                'qty_shipped': prev.get('qty_shipped'),
                                'assembly': bool(prev.get('assembly')),
                                'built_qty': prev.get('built_qty'),
                            }
                            # Assembly stock has to cover everything shipped
                            # or in flight; queue builds for the difference.
                            need_total = prev_shipped + inflight
                            if (prev.get('assembly')
                                    and need_total > prev_built):
                                builds.append({
                                    'item_id': r['Item'],
                                    'qty': need_total - prev_built,
                                    'description': desc})
                                new_line['built_qty'] = need_total
                            new_lines.append(new_line)
                            if ship_now > 0:
                                any_new = True
                                inv_lines.append({
                                    'item_id': r['Item'],
                                    'qty_packed': ship_now})
                        if not any_new:
                            st.warning("Nothing entered to ship — put quantities "
                                       "in the Ship Now column first.")
                        else:
                            update_packed(o['order_key'], new_lines,
                                          'partial',
                                          packed_by=packed_by)
                            if builds:
                                queue_assembly_build(o['order_key'], builds)
                            if o.get('sage_order_no'):
                                try:
                                    # Fold the selected FedEx service onto the
                                    # invoice job ('(no freight)' => None).
                                    freight = None
                                    fq = fr_q.get(o['order_key'])
                                    pick = st.session_state.get(f"frr_{o['order_key']}")
                                    if fq and pick and pick != '(no freight)':
                                        lbl = {f"{q['name']} — ${q['amount']:.2f}"
                                               + (f" ({q['transit']})" if q.get('transit') else ""): q
                                               for q in fq['quotes']}
                                        q = lbl.get(pick)
                                        if q:
                                            freight = {'amount': q['amount'],
                                                       'service': q['service']}
                                    queue_invoice(o['order_key'],
                                                  o['sage_order_no'], inv_lines,
                                                  freight=freight)
                                    st.info("Invoice queued for Sage — anything not "
                                            "shipped stays open as a backorder.")
                                except Exception as e:
                                    st.warning(f"Could not queue invoice: {e}")
                            # Clear the unsaved-edits cache so the next round
                            # starts blank; the inflight qty lives in qty_packed.
                            st.session_state[f"lastpack_{o['order_key']}"] = None
                            st.rerun()
                    except Exception as e:
                        st.error(f"Could not save: {e}")

elif page == "Inventory":
    st.header("🧮 Inventory")
    st.markdown("Queue a quantity adjustment (**+/−**) — the Sage bridge "
                "writes it to the Inventory Adjustments Journal and imports it.")
    with st.form("inv_adj_form", clear_on_submit=True):
        adj_item = st.text_input("Item ID")
        adj_qty = st.number_input("Quantity change (+/-)", step=1.0, format="%g")
        adj_reason = st.text_input("Reason", placeholder="e.g. physical count correction")
        if st.form_submit_button("Queue adjustment", type="primary"):
            if not adj_item.strip() or not adj_qty:
                st.error("Item ID and a nonzero quantity are required.")
            elif not sage_queue_configured():
                st.error("Supabase is not configured.")
            else:
                try:
                    queue_inventory_adjustment(
                        adj_item.strip(), float(adj_qty),
                        adj_reason.strip() or "manual adjustment")
                    st.success("Adjustment queued — the bridge will write and "
                               "import it on its next sweep.")
                except Exception as e:
                    st.error(f"Could not queue adjustment: {e}")
    if sage_queue_configured():
        try:
            adj_jobs = [r for r in sage_queue_status(50)
                        if r.get('order_key', '').startswith('adj-')][:10]
            if adj_jobs:
                st.subheader("Recent adjustments")
                st.dataframe(pd.DataFrame([{
                    'Queued': r.get('created_at', '')[:16].replace('T', ' '),
                    'Status': r.get('status'),
                    'Result': r.get('error') or r.get('sage_order_no') or '',
                } for r in adj_jobs]), use_container_width=True,
                hide_index=True)
        except Exception:
            pass

elif page == "Customers":
    st.header("👥 Customers")
    st.markdown("""
    Map customers to their **Sage 50 customer numbers** — *your* number for them,
    which is what the exported sales order needs. This is written into the
    `Vendor` column of the exported CSV.

    - **Customer Number** — YOUR Sage 50 customer ID for them (exported)
    - **Customer Name** — display name
    - **Aliases** — semicolon-separated keywords used to auto-match orders
      (e.g. `summitracing` matches any document containing that text; `amazon`/`ebay`
      match ShipStation order channels)
    - **Their Code For Us** — reference only: the number/code THEY use for Ratech
      on their documents (e.g. Ford's `DBYBA`). Not exported.
    """)

    if 'cust_override' not in st.session_state:
        st.session_state.cust_override = None
    if 'cust_editor_ver' not in st.session_state:
        st.session_state.cust_editor_ver = 0

    with st.expander("📥 Bulk load (upload a file or paste CSV text)"):
        up_file = st.file_uploader("Upload a customer CSV", type=['csv'],
                                   key="cust_csv_upload")
        pasted = st.text_area("...or paste CSV text", height=120,
                              placeholder="Customer Number,Customer Name,Aliases,Their Code For Us\n...")
        mode = st.radio("Load mode", ["Replace table", "Append to table"],
                        horizontal=True, key="cust_load_mode")
        if st.button("Load Customers"):
            try:
                text = (bytes(up_file.getbuffer()).decode('utf-8-sig', errors='replace')
                        if up_file is not None else pasted)
                new_df = pd.read_csv(StringIO(text), dtype=str).fillna('')
                # Map common header variants onto our columns
                ren = {}
                for c in new_df.columns:
                    cl = c.strip().lower()
                    if cl in ('customer number', 'customer id', 'customer no',
                              'customer #', 'cust id', 'cust number', 'id'):
                        ren[c] = 'Customer Number'
                    elif cl in ('customer name', 'name', 'customer'):
                        ren[c] = 'Customer Name'
                    elif cl in ('aliases', 'alias', 'keywords'):
                        ren[c] = 'Aliases'
                    elif cl in ('their code for us', 'their code', 'customer code',
                                'our account', 'account number', 'account #'):
                        ren[c] = 'Their Code For Us'
                new_df = new_df.rename(columns=ren)
                if 'Customer Number' not in new_df.columns and len(new_df.columns):
                    fallback = {new_df.columns[0]: 'Customer Number'}
                    if len(new_df.columns) > 1:
                        fallback[new_df.columns[1]] = 'Customer Name'
                    new_df = new_df.rename(columns=fallback)
                for c in CUSTOMER_COLS:
                    if c not in new_df.columns:
                        new_df[c] = ''
                new_df = new_df[CUSTOMER_COLS]
                if mode == "Append to table":
                    base = (st.session_state.cust_override
                            if st.session_state.cust_override is not None
                            else load_customers())
                    new_df = pd.concat([base, new_df], ignore_index=True)
                st.session_state.cust_override = new_df
                st.session_state.cust_editor_ver += 1
                st.rerun()
            except Exception as e:
                st.error(f"Could not parse CSV: {e}")

    cust_df = (st.session_state.cust_override
               if st.session_state.cust_override is not None
               else load_customers())
    edited_cust = st.data_editor(
        cust_df,
        num_rows="dynamic",
        use_container_width=True,
        key=f"customers_editor_{st.session_state.cust_editor_ver}"
    )

    c1, c2 = st.columns(2)
    with c1:
        if st.button("Save Customers", type="primary"):
            try:
                edited_cust.to_csv(CUSTOMERS_CSV, index=False)
                st.session_state.cust_override = edited_cust
                st.success("✅ Customers saved")
                st.rerun()
            except Exception as e:
                st.error(f"Could not save: {e}")
    with c2:
        st.download_button(
            label="Download customers.csv",
            data=edited_cust.to_csv(index=False),
            file_name="customers.csv",
            mime="text/csv"
        )

    st.caption("Customer data lives in the `CUSTOMERS_CSV` secret (not committed to the "
               "repo). After editing, copy the block below into Streamlit Cloud "
               "**Secrets** to make it permanent.")
    with st.expander("Copy into Streamlit secrets"):
        st.code('CUSTOMERS_CSV = """\n' + edited_cust.to_csv(index=False) + '"""',
                language="toml")

elif page == "Inventory Management":
    st.header("📋 Inventory Management")
    st.markdown("Photograph a packing slip, verify expected vs received counts, and export the inventory update.")

    if 'receipt' not in st.session_state:
        st.session_state.receipt = None
    if 'receipt_id' not in st.session_state:
        st.session_state.receipt_id = None

    st.subheader("🔢 Receive by Sage PO")
    st.caption("The PO's own item IDs and quantities - more reliable than "
               "reading the bill of lading, whose 'part number' is the "
               "vendor's description.")
    pol1, pol2 = st.columns([1, 2])
    with pol1:
        po_in = st.text_input("Purchase order #", key='po_lookup_in',
                              placeholder="e.g. 5604")
    with pol2:
        st.write("")
        st.write("")
        if st.button("🔎 Look up PO in Sage", key='po_lookup_btn',
                     type='primary', disabled=not sage_queue_configured()):
            _po = po_in.strip()
            if not _po:
                st.error("Enter a PO number.")
            else:
                try:
                    _jk = queue_po_lookup(_po)
                    import time as _t
                    _res = None
                    with st.spinner("Asking Sage for the PO lines..."):
                        _end = _t.time() + 90
                        while _t.time() < _end:
                            _j = get_queue_job(_jk)
                            if _j and _j.get('status') in ('done', 'error'):
                                _res = _j
                                break
                            _t.sleep(4)
                    if not _res:
                        st.warning("Still pending - the bridge hasn't "
                                   "answered in 90s. Check it's running, "
                                   "then try again.")
                    elif _res.get('status') == 'error':
                        st.error(f"Sage lookup failed: {_res.get('error')}")
                    else:
                        _pl = _res.get('payload') or {}
                        df = pd.DataFrame([{
                            'PO Number': _pl.get('po_number') or _po,
                            'Vendor': _pl.get('vendor') or '',
                            'Date': _pl.get('date') or '',
                            'Inventory Item': l.get('item_id'),
                            'Description': l.get('description') or '',
                            'Expected Qty': l.get('qty'),
                            'Received Qty': '',
                            'Notes': '',
                        } for l in (_pl.get('lines') or [])])
                        st.session_state.receipt = {'image': None,
                                                  'text': '', 'df': df}
                        st.session_state.receipt_id = f"po-{_po}"
                        st.session_state._receipt_posted = False
                        st.success(f"✅ PO {_po}: {len(df)} line(s) from Sage")
                        st.rerun()
                except Exception as e:
                    st.error(f"PO lookup failed: {e}")
    st.divider()
    st.subheader("📷 Capture Packing Slip")
    src = st.file_uploader("Take or upload a photo of the packing slip",
                           type=['png', 'jpg', 'jpeg', 'webp'],
                           key='packing_uploader',
                           help="On mobile, tap Browse and choose 'Take Photo' to use the camera directly")

    if src is not None:
        img_bytes = bytes(src.getbuffer())
        rid = hashlib.sha256(img_bytes).hexdigest()
        # Re-parse when the image is new OR the parser changed since the
        # receipt was built - otherwise an old (bad) result gets replayed.
        _pver = 2
        _stale = ((st.session_state.receipt or {}).get('v') or 0) < _pver
        if st.session_state.receipt_id != rid or _stale:
            google_credentials = os.getenv('GOOGLE_CREDENTIALS')
            if not google_credentials:
                st.warning("Google Cloud credentials not configured - needed to read photos. Add them in Settings.")
            else:
                with st.spinner("Reading packing slip..."):
                    try:
                        processor = VisionProcessor(credentials_json=google_credentials)
                        text = processor.extract_text_from_bytes(img_bytes, file_type='image')
                        parsed = parse_packing_slip_text(text, gemini_api_key=os.getenv('GEMINI_API_KEY'))

                        cols = ['PO Number', 'Vendor', 'Date', 'Inventory Item', 'Description',
                                'Expected Qty', 'Received Qty', 'Notes']
                        items = parsed.get('items') or []
                        df = pd.DataFrame(items)
                        df = df.rename(columns={'Expected Quantity': 'Expected Qty',
                                                'Received Quantity': 'Received Qty'})
                        for c in cols:
                            if c not in df.columns:
                                df[c] = ''
                        df = df[cols]
                        # Apply slip-level header fields to all rows
                        for c, v in (('PO Number', parsed.get('po_number', '')),
                                     ('Vendor', parsed.get('vendor', '')),
                                     ('Date', parsed.get('date', ''))):
                            if v and (df[c].astype(str).str.strip() == '').all():
                                df[c] = v
                        # Authoritative items: when the slip carried a PO
                        # number, pull the PO's real item IDs/qtys from
                        # Sage - the BOL's printed 'part number' is the
                        # vendor's description, not our item.
                        _po = str(parsed.get('po_number') or '').strip()
                        if _po and sage_queue_configured():
                            try:
                                _jk = queue_po_lookup(_po)
                                import time as _t
                                _res = None
                                _end = _t.time() + 60
                                while _t.time() < _end:
                                    _j = get_queue_job(_jk)
                                    if _j and _j.get('status') in ('done', 'error'):
                                        _res = _j
                                        break
                                    _t.sleep(4)
                                _pl = (_res or {}).get('payload') or {}
                                _sl = _pl.get('lines') or []
                                if _res and _res.get('status') == 'done' and _sl:
                                    df = pd.DataFrame([{
                                        'PO Number': _pl.get('po_number') or _po,
                                        'Vendor': _pl.get('vendor') or '',
                                        'Date': _pl.get('date') or '',
                                        'Inventory Item': l.get('item_id'),
                                        'Description': l.get('description') or '',
                                        'Expected Qty': l.get('qty'),
                                        'Received Qty': '', 'Notes': '',
                                    } for l in _sl])[cols]
                                    st.info(f"Items pulled from Sage PO {_po}")
                            except Exception as _e:
                                st.caption(f"Sage PO lookup failed - "
                                           f"using slip text: {_e}")
                        st.session_state.receipt = {'image': img_bytes, 'text': text,
                                                  'df': df, 'v': _pver}
                        st.session_state.receipt_id = rid
                        st.session_state._receipt_posted = False
                        st.success(f"✅ Read {len(df)} line item(s) from the packing slip")
                        st.rerun()
                    except Exception as e:
                        st.error(f"Could not read packing slip: {e}")

    rec = st.session_state.receipt
    if rec:
        st.divider()
        col_img, col_tbl = st.columns([1, 1])

        with col_img:
            if rec.get('image'):
                st.caption("Packing slip photo")
                try:
                    img_container = st.container(height=600)
                except TypeError:
                    img_container = st.container()
                with img_container:
                    try:
                        st.image(rec['image'], width='stretch')
                    except TypeError:
                        st.image(rec['image'], use_container_width=True)
            else:
                st.caption("Receipt from Sage PO lookup (no photo)")
            if rec.get('text'):
                with st.expander("Raw Extracted Text"):
                    st.text_area("Raw Extracted Text", rec['text'], height=250,
                                 label_visibility="collapsed", key="receipt_raw")

        with col_tbl:
            _ev = st.session_state.setdefault('receipt_edver', 0)
            _rc1, _rc2 = st.columns([4, 1])
            with _rc2:
                if st.button("✅ All received", key='recv_all',
                             help="Set every line's Received Qty = Expected Qty",
                             use_container_width=True):
                    rec['df'] = rec['df'].copy()
                    rec['df']['Received Qty'] = rec['df']['Expected Qty']
                    st.session_state.receipt_edver = _ev + 1
                    st.rerun()
            edited = st.data_editor(
                rec['df'],
                num_rows="dynamic",
                use_container_width=True,
                key=f"receipt_editor_{_ev}"
            )
            rec['df'] = edited

            if not edited.empty:
                work = edited.copy()
                work['Expected Qty'] = pd.to_numeric(work['Expected Qty'], errors='coerce')
                work['Received Qty'] = pd.to_numeric(work['Received Qty'], errors='coerce')
                work['Variance'] = work['Received Qty'] - work['Expected Qty']

                pending = work[work['Received Qty'].isna()]
                disc = work[work['Received Qty'].notna() & (work['Variance'] != 0)]

                if len(pending):
                    st.info(f"⏳ {len(pending)} line(s) awaiting received count")
                if not disc.empty:
                    st.error(f"⚠️ {len(disc)} discrepancy line(s):")
                    st.dataframe(
                        disc[['Inventory Item', 'Description', 'Expected Qty', 'Received Qty', 'Variance']],
                        use_container_width=True
                    )

                    # Draft discrepancy email - requires explicit approval to send
                    st.subheader("✉️ Draft Discrepancy Email")
                    disc_to = st.text_input(
                        "Send to",
                        value=os.getenv('DISCREPANCY_EMAIL_TO', ''),
                        key="disc_to"
                    )
                    hdr = work.iloc[0]
                    lines_txt = "\n".join(
                        f"- {r['Inventory Item']} {r['Description']}: expected "
                        f"{r['Expected Qty']}, received {r['Received Qty']} "
                        f"(variance {r['Variance']:+g})"
                        for _, r in disc.iterrows()
                    )
                    default_body = (
                        "A packing slip was received with quantity discrepancies.\n\n"
                        f"PO Number: {hdr.get('PO Number', '')}\n"
                        f"Vendor: {hdr.get('Vendor', '')}\n"
                        f"Date: {hdr.get('Date', '')}\n\n"
                        "Discrepancies:\n"
                        f"{lines_txt}\n\n"
                        "Please advise on how to proceed.\n\n"
                        "Ratech Manufacturing"
                    )
                    body = st.text_area("Email body", value=default_body, height=230,
                                        key="disc_email_body")
                    if st.button("Approve & Send Discrepancy Email", type="primary",
                                 key="send_disc"):
                        smtp_host = os.getenv('EMAIL_SMTP_HOST', 'smtp.mail.yahoo.com')
                        smtp_port = os.getenv('EMAIL_SMTP_PORT', '465')
                        email_user = os.getenv('EMAIL_USER')
                        email_pass = os.getenv('EMAIL_PASSWORD')
                        if not email_user or not email_pass:
                            st.warning("Email credentials not configured.")
                        elif not disc_to.strip():
                            st.warning("Enter a recipient address.")
                        else:
                            with st.spinner("Sending discrepancy email..."):
                                try:
                                    send_email(smtp_host, smtp_port, email_user, email_pass,
                                               disc_to.strip(),
                                               f"Inventory discrepancy - PO {hdr.get('PO Number', '')}",
                                               body)
                                    st.success(f"✅ Discrepancy email sent to {disc_to.strip()}")
                                except Exception as e:
                                    st.error(f"Failed to send: {e}")
                elif not len(pending):
                    st.success("✅ All counts match expected quantities")

                # Push verified counts into Sage as +qty inventory
                # adjustments. Received Qty wins when filled in (verified
                # counts); Expected is already verified when the slip was
                # checked off with no variance notes.
                _rq = work.copy()
                _rq['_recv'] = _rq['Received Qty'].fillna(
                    _rq['Expected Qty']).fillna(0)
                _recv = _rq[(_rq['_recv'] > 0)
                            & _rq['Inventory Item'].astype(str).str.strip().ne('')]
                if len(_recv):
                    if sage_queue_configured():
                        _posted = bool(st.session_state.get('_receipt_posted'))
                        if st.button(
                                f"📥 Receive {_recv['_recv'].sum():g} unit(s) into Sage",
                                key='recv_sage', type='primary',
                                disabled=_posted,
                                help="Queues +qty inventory adjustments - the "
                                     "bridge imports them to the Inventory "
                                     "Adjustments Journal"):
                            _po = str(work.iloc[0].get('PO Number', '')).strip()
                            _vend = str(work.iloc[0].get('Vendor', '')).strip()
                            _why = ' '.join(x for x in (
                                'received',
                                f"PO {_po}" if _po else '', _vend) if x)
                            _ok, _errs = 0, []
                            for _, _r in _recv.iterrows():
                                try:
                                    queue_inventory_adjustment(
                                        str(_r['Inventory Item']).strip(),
                                        float(_r['_recv']), _why)
                                    _ok += 1
                                except Exception as _e:
                                    _errs.append(f"{_r['Inventory Item']}: {_e}")
                            if _ok:
                                st.session_state._receipt_posted = True
                                st.success(f"Queued {_ok} adjustment(s) - "
                                           "bridge imports on next sweep.")
                            for _e in _errs:
                                st.error(_e)
                        if _posted:
                            st.caption("✓ Received - clear the receipt when done.")
                    else:
                        st.caption("Sage queue not configured - receipt can "
                                   "only be exported to CSV.")

            st.divider()
            ex1, ex2 = st.columns(2)
            with ex1:
                out = work if not edited.empty else edited
                st.download_button(
                    label="📥 Download Inventory CSV",
                    data=out.to_csv(index=False),
                    file_name="inventory_update.csv",
                    mime="text/csv",
                    type="primary",
                    use_container_width=True
                )
            with ex2:
                if st.button("🧹 Clear Receipt", use_container_width=True):
                    st.session_state.receipt = None
                    st.session_state.receipt_id = None
                    st.rerun()

elif page == "Settings":
    st.header("⚙️ Settings")
    st.caption("⚠️ Saving here writes to the app's temporary `.env` — values are "
               "**lost on reboot/redeploy**. For anything permanent, add it to "
               "**Streamlit Cloud → Secrets** instead. Each section shows where its "
               "credentials are actually coming from.")

    with st.expander("🔍 Secrets diagnostic"):
        try:
            _keys = list(st.secrets.keys())
            st.write(f"st.secrets has {len(_keys)} top-level key(s): `{_keys}`")
        except Exception as e:
            st.error(f"st.secrets failed to load: {type(e).__name__}: {e}")
            st.caption("A TOML parse error in Secrets makes ALL secrets "
                       "invisible to the app - check for unclosed quotes or "
                       "a stray section header like [secrets]")

    st.subheader("Google Cloud Vision API")
    
    # Show current status
    current_creds = os.getenv('GOOGLE_CREDENTIALS')
    cred_status_caption('GOOGLE_CREDENTIALS', 'Google Cloud credentials')
    
    google_credentials = st.text_area(
        "Google Cloud Credentials JSON",
        value=current_creds if current_creds else "",
        height=200,
        help="Paste your Google Cloud service account JSON credentials here"
    )
    
    col1, col2 = st.columns(2)
    
    with col1:
        if st.button("Save Credentials"):
            if google_credentials:
                # Validate JSON format before saving
                try:
                    import json
                    json.loads(google_credentials.strip())
                except json.JSONDecodeError as e:
                    st.error(f"Invalid JSON format: {e}")
                    st.info("Please ensure you pasted the entire JSON file contents without extra characters.")
                else:
                    # Update .env file
                    env_file = ".env"
                    if os.path.exists(env_file):
                        # Read existing env
                        with open(env_file, 'r') as f:
                            lines = f.readlines()
                        
                        # Update or add GOOGLE_CREDENTIALS
                        updated = False
                        new_lines = []
                        for line in lines:
                            if line.startswith('GOOGLE_CREDENTIALS='):
                                new_lines.append(f'GOOGLE_CREDENTIALS={google_credentials}\n')
                                updated = True
                            else:
                                new_lines.append(line)
                        
                        if not updated:
                            new_lines.append(f'\nGOOGLE_CREDENTIALS={google_credentials}\n')
                        
                        with open(env_file, 'w') as f:
                            f.writelines(new_lines)
                    else:
                        # Create new .env file
                        with open(env_file, 'w') as f:
                            f.write(f'GOOGLE_CREDENTIALS={google_credentials}\n')
                    
                    # Reload environment
                    load_dotenv(override=True)
                    st.success("Credentials saved to .env file")
                    st.rerun()
            else:
                st.warning("Please enter credentials")
    
    with col2:
        if st.button("Clear Credentials"):
            if os.path.exists(".env"):
                with open(".env", 'r') as f:
                    lines = f.readlines()
                
                new_lines = [line for line in lines if not line.startswith('GOOGLE_CREDENTIALS=')]
                
                with open(".env", 'w') as f:
                    f.writelines(new_lines)
                
                load_dotenv(override=True)
                st.success("Credentials cleared")
                st.rerun()
    
    st.divider()
    
    st.subheader("Gemini AI (Optional)")
    st.info("Add a Gemini API key to enable AI-powered parsing for better accuracy with complex formats.")
    
    # Show current status
    current_gemini = os.getenv('GEMINI_API_KEY')
    cred_status_caption('GEMINI_API_KEY', 'Gemini API key')
    
    gemini_key = st.text_input(
        "Gemini API Key",
        value=current_gemini if current_gemini else "",
        type="password",
        help="Enter your Gemini API key from Google AI Studio"
    )
    
    if st.button("Save Gemini Key"):
        if gemini_key:
            # Update .env file
            env_file = ".env"
            if os.path.exists(env_file):
                # Read existing env
                with open(env_file, 'r') as f:
                    lines = f.readlines()
                
                # Update or add GEMINI_API_KEY
                updated = False
                new_lines = []
                for line in lines:
                    if line.startswith('GEMINI_API_KEY='):
                        new_lines.append(f'GEMINI_API_KEY={gemini_key}\n')
                        updated = True
                    else:
                        new_lines.append(line)
                
                if not updated:
                    new_lines.append(f'\nGEMINI_API_KEY={gemini_key}\n')
                
                with open(env_file, 'w') as f:
                    f.writelines(new_lines)
            else:
                # Create new .env file
                with open(env_file, 'w') as f:
                    f.write(f'GEMINI_API_KEY={gemini_key}\n')
            
            # Reload environment
            load_dotenv(override=True)
            st.success("Gemini API key saved")
            st.rerun()
        else:
            st.warning("Please enter a Gemini API key")
    
    st.divider()
    
    st.subheader("Sage 50 Defaults")
    st.caption("Required by the Sales Order Journal (SO.CSV) import template. "
               "Get these from your Sage chart of accounts and sales tax codes.")

    cur_ar = os.getenv('SAGE_AR_ACCOUNT', '12000')
    cur_gl = os.getenv('SAGE_GL_ACCOUNT', '30500')
    cur_tax = os.getenv('SAGE_TAX_ID', '')
    cur_ttype = os.getenv('SAGE_TAX_TYPE', '1')
    cur_terms = os.getenv('SAGE_TERMS', 'Net Due')
    if cur_ar and cur_gl:
        st.success("✅ Sage defaults configured")
    else:
        st.warning("⚠️ Sage defaults incomplete - the SO.CSV import needs all three")

    sage_ar = st.text_input("Accounts Receivable Account", value=cur_ar,
                            help="Your A/R G/L account number (your export showed 12000)")
    sage_gl = st.text_input("Sales G/L Account", value=cur_gl,
                            help="Income account for line items (your export showed 30500)")
    sage_tax = st.text_input("Sales Tax ID", value=cur_tax,
                             help="Sales tax code from Sage - your export left this blank")
    sage_ttype = st.text_input("Line Tax Type", value=cur_ttype,
                               help="0-26; your export used 1 and 2 per line")
    sage_terms = st.text_input("Displayed Terms", value=cur_terms,
                               help="Your export showed 'Net Due'")
    sage_mkt = st.text_input("Marketplace Customer", value=os.getenv('SAGE_MARKETPLACE_CUSTOMER', '100B'),
                             help="Sage customer ID for all ShipStation/marketplace orders")
    if st.button("Save Sage Defaults"):
        save_env_vars({
            'SAGE_AR_ACCOUNT': sage_ar,
            'SAGE_GL_ACCOUNT': sage_gl,
            'SAGE_TAX_ID': sage_tax,
            'SAGE_TAX_TYPE': sage_ttype or '1',
            'SAGE_TERMS': sage_terms or 'Net Due',
            'SAGE_MARKETPLACE_CUSTOMER': sage_mkt or '100B',
        })
        st.success("Sage defaults saved")
        st.rerun()
    
    st.divider()
    
    st.subheader("Email Inbox (IMAP)")
    st.info("Reading is non-destructive: the app only marks an email read after it has been "
            "loaded into the queue or explicitly ignored. Nothing is moved or deleted. "
            "For Yahoo, use an **app password** (Yahoo Account Security → Generate app password) — "
            "your regular password will be rejected.")

    cur_host = os.getenv('EMAIL_HOST', 'imap.mail.yahoo.com')
    cur_port = os.getenv('EMAIL_PORT', '993')
    cur_user = os.getenv('EMAIL_USER', '')
    cur_pass = os.getenv('EMAIL_PASSWORD', '')

    cred_status_caption('EMAIL_USER', 'Email user')
    cred_status_caption('EMAIL_PASSWORD', 'Email app password')
    if cur_user:
        st.caption(f"Configured for {cur_user}")

    email_host = st.text_input("IMAP Host", value=cur_host)
    email_port = st.text_input("IMAP Port", value=cur_port)
    email_user = st.text_input("Email Address", value=cur_user)
    email_pass = st.text_input("Email App Password", value=cur_pass, type='password',
                               help="Yahoo: generate at Account Security → Generate app password")

    if st.button("Save Email Settings"):
        save_env_vars({
            'EMAIL_HOST': email_host,
            'EMAIL_PORT': email_port,
            'EMAIL_USER': email_user,
            'EMAIL_PASSWORD': email_pass,
        })
        st.success("Email settings saved")
        st.rerun()

    with st.expander("➕ Additional mailbox (optional)"):
        st.caption("Scan a second inbox for orders. Host/port fall back to "
                   "the primary mailbox's when left as shown.")
        _h2 = os.getenv('EMAIL_HOST2', cur_host)
        _p2 = os.getenv('EMAIL_PORT2', cur_port)
        email_user2 = st.text_input("Email Address 2", value=os.getenv('EMAIL_USER2', ''),
                                    key='set_email_user2',
                                    placeholder="e.g. jm@ratech.us")
        email_pass2 = st.text_input("Email App Password 2", value=os.getenv('EMAIL_PASSWORD2', ''),
                                    type='password', key='set_email_pass2')
        ec21, ec22 = st.columns(2)
        with ec21:
            email_host2 = st.text_input("IMAP Host 2", value=_h2, key='set_email_host2')
        with ec22:
            email_port2 = st.text_input("IMAP Port 2", value=_p2, key='set_email_port2')
        if st.button("Save Second Mailbox", key='save_email2'):
            save_env_vars({
                'EMAIL_HOST2': email_host2,
                'EMAIL_PORT2': email_port2,
                'EMAIL_USER2': email_user2,
                'EMAIL_PASSWORD2': email_pass2,
            })
            st.success("Second mailbox saved" +
                       ("" if email_user2 else " (cleared - only the primary scans)"))
            st.rerun()

    st.divider()

    st.subheader("ShipStation API")
    st.info("Generate an **API key + secret** in ShipStation: "
            "Settings → Account → API Settings. This is separate from your login "
            "email/password, and requires a Standard plan or higher.")

    cur_ss_key = os.getenv('SHIPSTATION_API_KEY', '')
    cur_ss_secret = os.getenv('SHIPSTATION_API_SECRET', '')
    cred_status_caption('SHIPSTATION_API_KEY', 'ShipStation API key')
    cred_status_caption('SHIPSTATION_API_SECRET', 'ShipStation API secret')

    ss_key_in = st.text_input("ShipStation API Key", value=cur_ss_key)
    ss_secret_in = st.text_input("ShipStation API Secret", value=cur_ss_secret,
                                 type='password')
    if st.button("Save ShipStation Keys"):
        if ss_key_in and ss_secret_in:
            save_env_vars({
                'SHIPSTATION_API_KEY': ss_key_in,
                'SHIPSTATION_API_SECRET': ss_secret_in,
            })
            st.success("ShipStation keys saved")
            st.rerun()
        else:
            st.warning("Enter both the API key and secret")

st.sidebar.markdown("---")
st.sidebar.markdown("### Quick Links")
st.sidebar.markdown("[Google Cloud Console](https://console.cloud.google.com)")
st.sidebar.markdown("[Streamlit Docs](https://docs.streamlit.io)")

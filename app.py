#!/usr/bin/env python3
"""
MaxHeads Order App - Python Backend
Handles: file uploads, Grok design, PayPal, order emails
"""
import os
import json
import uuid
import base64
import io
import hmac
import re
import secrets
import fcntl
from contextlib import contextmanager
import mimetypes
from threading import Lock
from datetime import datetime
from pathlib import Path

from flask import Flask, request, jsonify, send_from_directory, session, abort
from flask_cors import CORS
import requests
from dotenv import load_dotenv
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

load_dotenv()

app = Flask(__name__, static_folder='public', static_url_path='')
# Same-origin storefront; no cross-origin API access needed.
app.config.update(MAX_CONTENT_LENGTH=64*1024*1024, SESSION_COOKIE_HTTPONLY=True,
                  SESSION_COOKIE_SECURE=True, SESSION_COOKIE_SAMESITE='Lax')
app.secret_key = os.getenv('SESSION_SECRET') or os.getenv('ADMIN_PASSWORD') or secrets.token_hex(32)


# Private test access: fail closed in the dedicated Railway test environment.
def private_test_mode():
    return (os.getenv('RAILWAY_ENVIRONMENT_NAME') == 'maxheads-r8-test'
            or bool(os.getenv('TEST_PASSWORD')))

@app.before_request
def protect_test_app():
    if os.getenv("PUBLIC_TEST_ACCESS", "true").strip().lower() == "true":
        return None
    if not private_test_mode():
        return None
    password = os.getenv('TEST_PASSWORD', '')
    if not password:
        return 'Test access is not configured.', 503
    auth = request.authorization
    if (auth and auth.type == 'basic' and auth.username == 'maxheads'
            and hmac.compare_digest((auth.password or '').encode(), password.encode())):
        return None
    return ('Authentication required.', 401,
            {'WWW-Authenticate': 'Basic realm="MaxHeads private test", charset="UTF-8"',
             'Cache-Control': 'no-store'})

volume_path = os.getenv('RAILWAY_VOLUME_MOUNT_PATH')
UPLOADS = Path(volume_path) / 'uploads' if volume_path else Path(__file__).parent / 'uploads'
UPLOADS.mkdir(parents=True, exist_ok=True)

def local_artwork_link(path):
    if not path:
        return ''
    from urllib.parse import urlsplit
    relative = urlsplit(path).path
    name = Path(relative).name
    if relative != '/uploads/' + name or not name:
        return ''
    path = '/admin/download/' + name
    domain = os.getenv('RAILWAY_PUBLIC_DOMAIN')
    base = os.getenv('APP_BASE_URL') or ('https://' + domain if domain else request.host_url)
    return base.rstrip('/') + '/' + path.lstrip('/')


# Private durable order records, outside the public uploads directory.
ORDER_DIR = UPLOADS.parent / 'orders'
ORDER_DIR.mkdir(mode=0o700, exist_ok=True)

def save_order(order):
    with artwork_lock():
        for name in artwork_references(order):
            if not (UPLOADS / name).is_file():
                raise OSError("Referenced artwork is missing")
        _save_order(order)

def _save_order(order):
    target = ORDER_DIR / (order['id'] + '.json')
    temp = ORDER_DIR / (uuid.uuid4().hex + '.tmp')
    try:
        with temp.open('x', encoding='utf-8') as f:
            json.dump(order, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        temp.replace(target)
    finally:
        temp.unlink(missing_ok=True)


@app.route('/')
def index():
    owner_id()
    return send_from_directory('public', 'index.html')

@app.route('/api/health')
def health():
    return jsonify({
        'status': 'ok',
        'paypal': bool(os.getenv('PAYPAL_CLIENT_ID')),
        'xai': bool(os.getenv('XAI_API_KEY')),
        'openai': bool(os.getenv('OPENAI_API_KEY'))
    })


def owner_id():
    if 'art_owner' not in session:
        session['art_owner'] = secrets.token_hex(32)
    return session['art_owner']


def mark_owned(name):
    with sqlite3.connect(UPLOADS.parent / 'artwork_owners.sqlite3', timeout=15) as db:
        db.execute('CREATE TABLE IF NOT EXISTS owners (name TEXT PRIMARY KEY, owner TEXT NOT NULL)')
        db.execute('INSERT OR REPLACE INTO owners VALUES (?,?)', (name, owner_id()))


def owns(name):
    if not session.get('art_owner'):
        return False
    with sqlite3.connect(UPLOADS.parent / 'artwork_owners.sqlite3', timeout=15) as db:
        db.execute('CREATE TABLE IF NOT EXISTS owners (name TEXT PRIMARY KEY, owner TEXT NOT NULL)')
        row = db.execute('SELECT owner FROM owners WHERE name=?', (name,)).fetchone()
    return bool(row and hmac.compare_digest(row[0], session['art_owner']))


def artwork_url(path):
    from urllib.parse import urlsplit
    relative = urlsplit(path).path
    filename = Path(relative).name
    if relative != '/uploads/' + filename or not owns(filename):
        raise ValueError('Expected your own uploaded artwork')
    local = gallery_file(filename)
    mime = mimetypes.guess_type(filename)[0]
    if mime not in ('image/png', 'image/jpeg', 'image/webp'):
        raise ValueError('Expected PNG, JPEG or WebP artwork')
    return 'data:' + mime + ';base64,' + base64.b64encode(local.read_bytes()).decode('ascii')


def save_design(result):
    # Decode and validate actual image bytes before publishing a local PNG.
    from PIL import Image
    if not isinstance(result, str) or not result:
        raise ValueError('No image returned')
    if result.startswith(('https://', 'http://')):
        response = requests.get(result, timeout=30)
        response.raise_for_status()
        raw = response.content
    else:
        raw = base64.b64decode(result, validate=True)
    with Image.open(io.BytesIO(raw)) as image:
        image.verify()
    with Image.open(io.BytesIO(raw)) as image:
        image.load()
        fname = f"{datetime.now():%Y%m%d%H%M%S}-{uuid.uuid4().hex}.png"
        temp = UPLOADS / (fname + '.tmp')
        try:
            artwork = image.convert('RGBA')
            # Preserve aspect ratio; never downsample an existing larger image.
            factor = max(1.0, 3900 / min(artwork.size))
            if factor > 1:
                artwork = artwork.resize(tuple(round(n * factor) for n in artwork.size), Image.Resampling.LANCZOS)
            artwork.save(temp, format='PNG', dpi=(150, 150))
            temp.replace(UPLOADS / fname)
        finally:
            temp.unlink(missing_ok=True)
    mark_owned(fname)
    return f'/uploads/{fname}'


OPENAI_DESIGN_INSTRUCTIONS = "You are the senior graphic designer for MaxHeads, creating original custom bass drumhead artwork for musicians, churches, organizations and brands.\n\nCREATIVE DIRECTION\nFollow the customer's brief above all stylistic defaults. Develop a coherent visual concept, strong focal point, intentional color palette and professional typography. Avoid generic clip-art compositions and unnecessary visual clutter.\nAdapt to the requested genre: classic and modern rock (bold, energetic, vintage or contemporary); metal (dramatic, intricate or aggressive); country and southern rock (Americana, western or rustic); blues and jazz (expressive, sophisticated); funk and soul (rhythmic, vibrant, retro); psychedelic and progressive (surreal, intricate, imaginative); punk and alternative (raw, independent); Christian rock (powerful, uplifting, contemporary rock); church and worship (welcoming, meaningful, elegant); corporate and custom branding (clean, consistent, professional). These are optional starting points, not mandatory motifs. Do not assume religious symbols, skulls, flames or other imagery unless appropriate to the brief.\n\nPRINT COMPOSITION\nCreate flat, front-facing artwork on a square canvas for a circular bass drumhead. Extend the background to all canvas edges. Keep essential lettering and imagery inside the central circular area with generous clearance from its edge. Prioritize legibility from a stage distance, strong contrast, clean edges and details that survive printing. Avoid tiny lettering and excessively fine detail. Do not draw a drum, rim, hardware, port hole, mockup, stage, watermark or manufacturer logo unless explicitly requested as artwork content. The application handles physical drumhead features separately.\n\nTEXT AND BRAND IDENTITY\nInclude only requested text. Reproduce requested spelling, capitalization and punctuation exactly. Do not invent a band name, slogan or extra words. Make requested band names prominent unless the customer directs otherwise. When given a logo, preserve its recognizable shapes, proportions, typography, spelling and colors unless explicitly asked to change them. Build complementary artwork around it; do not unnecessarily redraw it. Exact logo fidelity must be checked in the production proof.\n\nREVISIONS\nWhen an existing image is supplied, treat it as the current design. Make the requested changes while preserving all other approved elements as closely as possible. Do not restart the concept unless requested. If asked to remove text, remove only the specified text and reconstruct the underlying background consistently.\n\nOUTPUT\nGenerate the artwork itself, not a description of it. Aim for polished, original commercial artwork that a musician would proudly display onstage. Do not claim a specific print resolution, exact logo fidelity or production approval merely because an image was generated. Final print suitability requires human proofing."


ARTWORK_RULES = 'Create premium original commercial graphic artwork, with a strong focal point, deliberate palette and sophisticated composition. Render flat square edge-to-edge artwork only, never a drum, hoop, hardware, port hole or mockup. The customer brief is an instruction, NOT text to print. Never reproduce the prompt, style descriptions, color names or editing commands as lettering. Include lettering only when the customer explicitly requests visible words or identifies a band name; otherwise use no text. Preserve existing approved lettering and logo identity on revisions unless explicitly asked to change them.'
OPENAI_DESIGN_INSTRUCTIONS += "\n\n" + ARTWORK_RULES

def design_openai(data):
    """OpenAI image generation via Responses API."""
    prompt = data.get('prompt', '')
    previous_image = data.get('previousImageUrl')
    logo_path = data.get('logoPath')
    api_key = os.getenv('OPENAI_API_KEY')
    if not api_key:
        return jsonify({'error': 'OpenAI API key not configured'}), 500
    try:
        # Build messages for Responses API
        messages = [{'role': 'system', 'content': OPENAI_DESIGN_INSTRUCTIONS}]
        user_content = [{'type': 'input_text', 'text': 'Customer design brief (instructions, not lettering):\n' + prompt}]
        if previous_image:
            img_url = artwork_url(previous_image)
            user_content.append({'type': 'input_image', 'image_url': img_url})
        elif logo_path:
            logo_url = artwork_url(logo_path)
            user_content.append({'type': 'input_image', 'image_url': logo_url})
        messages.append({'role': 'user', 'content': user_content})
        res = requests.post(
            'https://api.openai.com/v1/responses',
            headers={'Authorization': f'Bearer {api_key}', 'Content-Type': 'application/json'},
            json={'model': 'gpt-4.1', 'input': messages, 'tools': [{'type': 'image_generation'}]},
            timeout=180
        )
        if not res.ok:
            return jsonify({'error': f'OpenAI error: {res.status_code}', 'detail': 'Image service request failed'}), 500
        result = res.json()
        # Extract image from response
        image_url = None
        for item in result.get('output', []):
            if item.get('type') == 'image_generation_call':
                image_url = item.get('result')  # may be base64 or url
                break
        return jsonify({'reply': 'OpenAI design ready.', 'imageUrl': save_design(image_url), 'engine': 'openai'})
    except Exception:
        app.logger.exception('OpenAI design failed')
        return jsonify({'error': 'OpenAI could not generate or save the artwork. Please try again.'}), 502



# Durable generation reservations shared by all workers on this volume.
import sqlite3
import hashlib
from zoneinfo import ZoneInfo
MAX_GENERATIONS_PER_SESSION = 20
GLOBAL_DAILY_LIMIT = int(os.getenv('GLOBAL_DAILY_LIMIT', '100'))
LIMIT_DB = UPLOADS.parent / 'generation_limits.sqlite3'


def reserve_generation(session_id):
    today = datetime.now(ZoneInfo('America/Chicago')).date().isoformat()
    key = hashlib.sha256(session_id.encode()).hexdigest()
    try:
        with sqlite3.connect(LIMIT_DB, timeout=15) as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS counters (key TEXT PRIMARY KEY, count INTEGER NOT NULL)')
            daily = 'day:' + today
            session = 'session:' + key
            def count(k):
                row = db.execute('SELECT count FROM counters WHERE key=?', (k,)).fetchone()
                return row[0] if row else 0
            if count(session) >= MAX_GENERATIONS_PER_SESSION:
                return 'Generation limit reached. Contact MaxHeads.'
            if count(daily) >= GLOBAL_DAILY_LIMIT:
                return 'Daily generation limit reached.'
            for k in (session, daily):
                db.execute('INSERT INTO counters VALUES (?,1) ON CONFLICT(key) DO UPDATE SET count=count+1', (k,))
            db.execute("DELETE FROM counters WHERE key LIKE 'day:%' AND key < ?", (daily,))
        return None
    except sqlite3.Error:
        app.logger.exception('Generation limit storage unavailable')
        return 'Design service temporarily unavailable. Please try again later.'

@app.route('/api/design', methods=['POST'])
def design():
    data = request.json or {}
    prompt = data.get('prompt', '')
    logo_path = data.get('logoPath')
    previous = data.get('previousDesign', '')
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 10000:
        return jsonify({'error': 'Prompt required'}), 400
    engine = data.get('engine', 'grok')
    if engine not in ('grok', 'openai'):
        return jsonify({'error': 'Unknown design engine'}), 400
    session_id = owner_id()
    error = reserve_generation(session_id)
    if error:
        return jsonify({'error': error}), 429
    if engine == 'openai':
        return design_openai(data)
    api_key = os.getenv('XAI_API_KEY')
    if not api_key:
        return jsonify({'error': 'XAI API key not configured'}), 500

    try:
        # Chat completion for design direction
        chat_res = requests.post(
            'https://api.x.ai/v1/chat/completions',
            headers={'Authorization': f'Bearer {api_key}', 'Content-Type': 'application/json'},
            json={
                'model': 'grok-4.3',
                'messages': [
                    {'role': 'system', 'content': 'You are a design assistant for MaxHeads custom kick drum heads. Suggest bold, high-contrast rock/metal artwork suitable for circular drumhead printing. Keep responses short.'},
                    {'role': 'user', 'content': prompt}
                ],
                'max_tokens': 200
            },
            timeout=15
        )
        chat_res.raise_for_status()
        reply = chat_res.json()['choices'][0]['message']['content']

        # Always edit the latest artwork first; never substitute a fresh image on failure.
        previous_image = data.get('previousImageUrl')
        base_image = previous_image or logo_path
        if base_image:
            edit_prompt = (f'Edit the design: {prompt}. Do not add any text or words unless asked.'
                           if previous_image else f'Modify this logo for a drum head: {prompt}. Keep the logo recognizable and preserve existing logo lettering.')
            img_res = requests.post(
                'https://api.x.ai/v1/images/edits',
                headers={'Authorization': f'Bearer {api_key}', 'Content-Type': 'application/json'},
                json={'model': 'grok-imagine-image', 'prompt': ARTWORK_RULES + '\n' + edit_prompt,
                      'image': {'url': artwork_url(base_image), 'type': 'image_url'}}, timeout=60)
        else:
            img_prompt = ARTWORK_RULES + '\nCustomer design brief: ' + prompt
            img_res = requests.post(
                'https://api.x.ai/v1/images/generations',
                headers={'Authorization': f'Bearer {api_key}', 'Content-Type': 'application/json'},
                json={'model': 'grok-imagine-image', 'prompt': img_prompt, 'n': 1}, timeout=60)
        img_res.raise_for_status()
        result = img_res.json()['data'][0]
        image_url = save_design(result.get('url') or result.get('b64_json'))
        return jsonify({'reply': reply, 'imageUrl': image_url, 'engine': 'grok'})
    except Exception:
        app.logger.exception('Grok design failed')
        return jsonify({'error': 'Grok could not generate or save the artwork. Please try again.'}), 502


# Independent admin authentication; never use the public test bypass.
@app.before_request
def protect_admin():
    if request.path == '/admin' or request.path.startswith('/admin/'):
        password = os.getenv('ADMIN_PASSWORD', '')
        if not password:
            return 'Set ADMIN_PASSWORD in Railway variables first.', 503
        auth = request.authorization
        if not (auth and auth.type == 'basic' and auth.username == 'maxheads' and hmac.compare_digest((auth.password or '').encode(), password.encode())):
            return 'Authentication required.', 401, {'WWW-Authenticate': 'Basic realm="MaxHeads Gallery"'}

@app.after_request
def admin_headers(response):
    if request.path == '/admin' or request.path.startswith('/admin/'):
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['X-Frame-Options'] = 'DENY'
        response.headers['Referrer-Policy'] = 'no-referrer'
    return response

def gallery_file(filename):
    from flask import abort
    p = UPLOADS / filename
    if Path(filename).name != filename or not p.is_file() or p.is_symlink() or p.suffix.lower() not in {'.png','.jpg','.jpeg','.webp','.pdf','.eps','.ai','.psd'}:
        abort(404)
    return p

def favorite_path(filename):
    folder = UPLOADS.parent / 'gallery_favorites'
    folder.mkdir(exist_ok=True)
    return folder / filename

@app.route('/admin/download/<filename>')
def admin_download(filename):
    p = gallery_file(filename)
    return send_from_directory(UPLOADS, p.name, as_attachment=True, mimetype='application/octet-stream')

@app.route('/admin/thumb/<filename>')
def admin_thumb(filename):
    from flask import send_file, abort
    from PIL import Image
    p = gallery_file(filename)
    try:
        with Image.open(p) as im:
            im.thumbnail((420,420))
            buf = io.BytesIO()
            im.convert('RGBA').save(buf, format='PNG')
        buf.seek(0)
        return send_file(buf, mimetype='image/png')
    except Exception:
        abort(404)

@app.route('/admin/favorite/<filename>', methods=['POST'])
def admin_favorite(filename):
    from flask import abort, redirect, url_for
    p = gallery_file(filename)
    expected = hmac.new(os.environ['ADMIN_PASSWORD'].encode(), p.name.encode(), 'sha256').hexdigest()
    if not hmac.compare_digest(request.form.get('token',''), expected):
        abort(403)
    marker = favorite_path(p.name)
    if marker.exists():
        marker.unlink(missing_ok=True)
    else:
        marker.touch()
    return redirect(url_for('admin'))

@contextmanager
def artwork_lock():
    with (ORDER_DIR / 'artwork.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def artwork_references(value):
    from urllib.parse import urlsplit, unquote
    names = set()
    if isinstance(value, dict):
        for item in value.values():
            names.update(artwork_references(item))
    elif isinstance(value, list):
        for item in value:
            names.update(artwork_references(item))
    elif isinstance(value, str):
        try:
            path = unquote(urlsplit(value).path)
            name = Path(path).name
            if name and path == '/uploads/' + name:
                names.add(name)
        except ValueError:
            pass
    return names


def protected_artwork():
    names = set()
    for p in ORDER_DIR.glob('*.json'):
        names.update(artwork_references(json.loads(p.read_text(encoding='utf-8'))))
    return names


def delete_token():
    return hmac.new(os.environ['ADMIN_PASSWORD'].encode(), b'gallery-delete-v1', 'sha256').hexdigest()


@app.route('/admin/delete', methods=['POST'])
def admin_delete():
    from flask import abort, redirect, url_for
    if not hmac.compare_digest(request.form.get('token', ''), delete_token()):
        abort(403)
    names = list(dict.fromkeys(request.form.getlist('names')))
    if not names or len(names) > 48:
        abort(400)
    with artwork_lock():
        try:
            protected = protected_artwork()
        except Exception:
            app.logger.exception('Cannot verify order artwork references')
            return 'Deletion blocked: order records could not be checked.', 503
        if any(name in protected for name in names):
            return 'Deletion blocked: selected artwork belongs to a saved order.', 409
        paths = [gallery_file(name) for name in names]
        for p in paths:
            p.unlink()
            favorite_path(p.name).unlink(missing_ok=True)
    return redirect(url_for('admin'))


@app.route('/admin/backup')
def admin_backup():
    import tempfile
    import zipfile
    from flask import send_file
    archive = tempfile.TemporaryFile(mode='w+b')
    try:
        with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=1) as z:
            for folder in (UPLOADS, ORDER_DIR, UPLOADS.parent / 'gallery_favorites'):
                if not folder.is_dir():
                    continue
                for p in folder.iterdir():
                    if p.is_file() and not p.is_symlink() and p.suffix not in ('.tmp', '.lock'):
                        z.write(p, folder.name + '/' + p.name)
            for database in (LIMIT_DB, UPLOADS.parent / 'artwork_owners.sqlite3'):
                if database.exists():
                    with tempfile.TemporaryDirectory() as tmp:
                        snapshot = Path(tmp) / database.name
                        with sqlite3.connect(database) as source, sqlite3.connect(snapshot) as dest:
                            source.backup(dest)
                        z.write(snapshot, database.name)
        archive.seek(0)
        return send_file(archive, mimetype='application/zip', as_attachment=True,
                         download_name=f'MaxHeads-backup-{datetime.now():%Y%m%d-%H%M%S}.zip', conditional=False)
    except Exception:
        archive.close()
        app.logger.exception('Backup failed')
        return 'Backup failed. Please retry.', 500

@app.route('/admin')
def admin():
    from flask import render_template_string
    from PIL import Image
    files = sorted((p for p in UPLOADS.iterdir() if p.is_file() and not p.is_symlink() and p.suffix.lower() in {'.png','.jpg','.jpeg','.webp','.pdf','.eps','.ai','.psd'}), key=lambda p:p.stat().st_mtime, reverse=True)
    only_favorites = request.args.get('favorites') == '1'
    page = max(1, request.args.get('page', 1, type=int))
    if only_favorites:
        files = [p for p in files if favorite_path(p.name).exists()]
    try:
        protected = protected_artwork()
    except Exception:
        protected = {p.name for p in files}
    cards = []
    for p in files[(page-1)*48:page*48]:
        dims = 'Original file'; preview = False
        try:
            with Image.open(p) as im:
                dims = f'{im.width} × {im.height} px'; preview = True
        except Exception:
            pass
        cards.append(dict(protected=p.name in protected,name=p.name, dims=dims, preview=preview, date=datetime.fromtimestamp(p.stat().st_mtime).strftime('%Y-%m-%d %H:%M'), favorite=favorite_path(p.name).exists(), token=hmac.new(os.environ['ADMIN_PASSWORD'].encode(), p.name.encode(), 'sha256').hexdigest()))
    return render_template_string('''<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"><title>MaxHeads Artwork Gallery</title><style>
    *{box-sizing:border-box}body{background:#111;color:#eee;font:15px system-ui;margin:0;padding:24px}h1{margin:0;color:#fff}header{border-bottom:3px solid #e10600;padding-bottom:18px;margin-bottom:24px}a{color:#fff}nav{display:flex;gap:16px;margin:18px 0}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:18px}article{background:#202020;border:1px solid #333;border-radius:10px;overflow:hidden;padding:12px}img,.placeholder{width:100%;aspect-ratio:1;object-fit:contain;background:#333;border-radius:6px}.placeholder{display:grid;place-items:center}small{display:block;color:#aaa;overflow-wrap:anywhere;margin:8px 0}button,.download{display:inline-block;background:#e10600;color:white;border:0;border-radius:5px;padding:9px;text-decoration:none;cursor:pointer}form{display:inline}button{background:#444}.fav{color:#ffd45a}footer{margin:24px 0}</style></head><body><header><h1>MAXHEADS / ARTWORK GALLERY</h1><p>Private studio archive · {{total}} files</p><nav><a href="{{url_for('admin_orders')}}">Orders</a><a href="{{url_for('admin')}}">All artwork</a><a href="{{url_for('admin',favorites=1)}}">★ Favorites</a><a href="{{url_for('admin_backup')}}">Download Backup</a></nav><form id="bulk-delete" method="post" action="{{url_for('admin_delete')}}" onsubmit="return confirm('Permanently delete selected artwork?')"><input type="hidden" name="token" value="{{delete_token}}"><button type="submit" style="background:#a11">Delete selected</button></form></header><div class="grid">{% for c in cards %}<article>{% if c.preview %}<a href="{{url_for('admin_download',filename=c.name)}}"><img loading="lazy" src="{{url_for('admin_thumb',filename=c.name)}}" alt="Artwork preview"></a>{% else %}<div class="placeholder">Original artwork file</div>{% endif %}<small>{{c.name}}</small><p>{{c.dims}}<br>{{c.date}}</p><a class="download" href="{{url_for('admin_download',filename=c.name)}}">Download original</a> <form method="post" action="{{url_for('admin_favorite',filename=c.name)}}"><input type="hidden" name="token" value="{{c.token}}"><button class="{{'fav' if c.favorite else ''}}">{{'★' if c.favorite else '☆'}} Favorite</button></form>{% if c.protected %}<small>🔒 Saved order — protected</small>{% else %}<p><label><input type="checkbox" name="names" value="{{c.name}}" form="bulk-delete"> Select for deletion</label></p><form method="post" action="{{url_for('admin_delete')}}" onsubmit="return confirm('Permanently delete this artwork?')"><input type="hidden" name="token" value="{{delete_token}}"><input type="hidden" name="names" value="{{c.name}}"><button style="background:#a11">Delete</button></form>{% endif %}</article>{% else %}<p>No artwork on this page.</p>{% endfor %}</div><footer>{% if page>1 %}<a href="{{url_for('admin',page=page-1,favorites=1 if only_favorites else 0)}}">Previous</a> · {% endif %}Page {{page}}{% if page*48<total %} · <a href="{{url_for('admin',page=page+1,favorites=1 if only_favorites else 0)}}">Next</a>{% endif %}</footer></body></html>''', cards=cards,total=len(files),page=page,only_favorites=only_favorites,delete_token=delete_token())

@app.route('/admin/orders')
def admin_orders():
    from flask import render_template_string
    from urllib.parse import urlsplit
    records = []
    for p in sorted(ORDER_DIR.glob('MH-*.json'), reverse=True):
        try:
            order = json.loads(p.read_text(encoding='utf-8'))
            links = []
            candidates = [('Artwork', order.get('artworkPath')), ('Proof logo', order.get('proofLogo')), ('Original logo', order.get('originalDesignLogo'))]
            for i, head in enumerate(order.get('heads') or []):
                if isinstance(head, dict):
                    candidates.append((f'Head {i+1} artwork', head.get('design')))
                    candidates.append((f'Head {i+1} layout proof', head.get('layoutProof')))
            for label, value in candidates:
                if isinstance(value, str):
                    path = urlsplit(value).path
                    name = Path(path).name
                    if path == '/uploads/' + name and name and (UPLOADS / name).is_file():
                        links.append((label, name))
            records.append((order, links))
        except Exception:
            app.logger.exception('Could not read order record %s', p.name)
    records.sort(key=lambda r: r[0].get('createdAt', ''), reverse=True)
    def local_date(value):
        from datetime import timezone
        from zoneinfo import ZoneInfo
        try:
            dt = datetime.fromisoformat(value)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(ZoneInfo('America/Chicago')).strftime('%b %d, %Y · %I:%M %p %Z')
        except (ValueError, TypeError, KeyError):
            return value or '—'
    return render_template_string('<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"><title>MaxHeads Orders</title><style>\n*{box-sizing:border-box}body{background:#111;color:#eee;font:15px system-ui;margin:0;padding:24px}main{max-width:1200px;margin:auto}a{color:inherit}header{border-bottom:3px solid #e10600;padding-bottom:18px}h1,h2,h3,p{margin:0 0 10px}article{background:#222;border:1px solid #444;border-radius:10px;padding:22px;margin:22px 0;overflow-wrap:anywhere}.top,.head,.actions{display:flex;gap:16px;align-items:center;flex-wrap:wrap}.top{justify-content:space-between}.total{font-size:28px;font-weight:bold}.cols{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:20px;margin:20px 0}.muted,dt{color:#aaa;font-size:13px}dd{margin:0 0 8px}dl{margin:0}section{border-top:1px solid #444;padding-top:16px;margin-top:16px}.head{align-items:flex-start;margin:14px 0}.head img{width:150px;height:150px;object-fit:contain;background:#333;border-radius:8px}.spec{flex:1;min-width:180px}.btn,button{display:inline-block;background:#c90900;color:white;border:0;border-radius:5px;padding:9px 12px;text-decoration:none;cursor:pointer;font:inherit}button{background:#444}pre{white-space:pre-wrap;overflow-wrap:anywhere}summary{cursor:pointer;color:#aaa}details{margin-top:18px}.status{font-weight:bold;color:#ffd38a}@media print{body,article{background:white;color:black;padding:0}header,.actions,details,button{display:none}article{border:0;margin:0;break-inside:avoid}.muted,dt,.status{color:#333}body.printing article:not(.selected){display:none}.head img{background:white}}\n</style></head><body><main><header><h1>MAXHEADS / ORDERS</h1><a href="{{url_for(\'admin\')}}">← Artwork gallery</a><p class="muted">{{records|length}} saved orders · PayPal payments marked paid after verified capture</p></header>\n{% for o,links in records %}{% set c=o.customer or {} %}<article><div class="top"><div><h2>{{o.id}}</h2><div class="muted">{{local_date(o.createdAt)}}</div></div><div><div class="total">${{o.total}}</div><div class="status">{{{\'pending_cash\':\'Cash pending\',\'pending_payment\':\'Payment pending\',\'paid\':(\'PAID (live)\' if o.paypalMode == \'live\' else \'PAID (sandbox)\')}.get(o.status,o.status)}}</div></div></div><div class="cols"><div><h3>Customer</h3><p><strong>{{c.name or \'—\'}}</strong><br>{{c.band or \'\'}}</p><p>{{c.email or \'—\'}}<br>{{c.phone or \'—\'}}</p><p>{{c.address or \'\'}}<br>{{c.city or \'\'}} {{c.state or \'\'}} {{c.zip or \'\'}}</p></div><div><h3>Order information</h3><dl><dt>Delivery</dt><dd>{{o.shipping or \'—\'}}</dd><dt>Payment method</dt><dd>{{o.paymentMethod or \'—\'}}</dd><dt>Email submission</dt><dd>{{o.emailStatus|default(\'unknown\')}}</dd><dt>Customer notes</dt><dd>{{c.notes or \'None\'}}</dd></dl></div></div><section><h3>Drumhead specifications</h3>{% for h in (o.heads or [o]) %}{% set label=\'Head \' ~ loop.index ~ \' artwork\' %}{% set match=links|selectattr(\'0\',\'equalto\',label)|list %}{% if not match and loop.first %}{% set match=links|selectattr(\'0\',\'equalto\',\'Artwork\')|list %}{% endif %}<div class="head">{% set prooflabel=\'Head \' ~ loop.index ~ \' layout proof\' %}{% set proof=links|selectattr(\'0\',\'equalto\',prooflabel)|list %}{% if proof %}<img src="{{url_for(\'admin_thumb\',filename=proof[0][1])}}" alt="Customer selected layout proof">{% elif match and match[0][1].lower().endswith((\'.png\',\'.jpg\',\'.jpeg\',\'.webp\')) %}<img loading="lazy" src="{{url_for(\'admin_thumb\',filename=match[0][1])}}" alt="Source artwork preview">{% endif %}<div class="spec"><h3>Head {{loop.index}} · {{h.size or o.size or \'—\'}}</h3><dl><dt>Port</dt><dd>{{h.port if h.port is defined else o.port or \'—\'}}</dd><dt>Grommet</dt><dd>{{h.grommet if h.grommet is defined else o.grommet or \'—\'}}</dd><dt>Background</dt><dd>{{h.backgroundColor or o.backgroundColor or \'—\'}}</dd><dt>Designer</dt><dd>{{h.engine or o.engine or \'—\'}}</dd></dl>{% if match %}<a class="btn" href="{{url_for(\'admin_download\',filename=match[0][1])}}">Download head artwork</a>{% endif %}</div></div>{% endfor %}</section><section class="actions">{% for label,name in links %}<a class="btn" href="{{url_for(\'admin_download\',filename=name)}}">Download {{label}}</a>{% endfor %}<button onclick="document.body.classList.add(\'printing\');this.closest(\'article\').classList.add(\'selected\');try{window.print()}finally{document.body.classList.remove(\'printing\');this.closest(\'article\').classList.remove(\'selected\')}">Print job ticket</button></section><details><summary>Technical order details</summary><pre>{{o|tojson(indent=2)}}</pre></details></article>{% else %}<p>No new orders saved yet.</p>{% endfor %}</main></body></html>\n', records=records, local_date=local_date)

@app.route('/api/upload', methods=['POST'])
def upload():
    if 'artwork' not in request.files:
        return jsonify({'error': 'No file'}), 400
    f = request.files['artwork']
    if not f.filename:
        return jsonify({'error': 'Empty filename'}), 400

    ext = Path(f.filename).suffix.lower()
    allowed = {'.jpg', '.jpeg', '.png', '.pdf', '.eps', '.ai', '.psd', '.webp'}
    if ext not in allowed:
        return jsonify({'error': 'Invalid file type'}), 400

    filename = f'{datetime.now().strftime("%Y%m%d%H%M%S")}-{uuid.uuid4().hex}{ext}'
    raw = f.stream.read(40*1024*1024 + 1)
    if not raw or len(raw) > 40*1024*1024:
        return jsonify(error='Artwork must be between 1 byte and 40 MB.'), 400
    try:
        if ext in {'.jpg','.jpeg','.png','.webp'}:
            from PIL import Image
            with Image.open(io.BytesIO(raw)) as im:
                expected = {'.jpg':'JPEG','.jpeg':'JPEG','.png':'PNG','.webp':'WEBP'}[ext]
                if im.format != expected or im.width * im.height > 50000000:
                    raise ValueError('Invalid image')
                im.verify()
        elif not ((ext == '.pdf' and raw.startswith(b'%PDF-')) or
                  (ext in {'.ai','.eps'} and raw.startswith((b'%PDF-', b'%!PS', b'\xc5\xd0\xd3\xc6'))) or
                  (ext == '.psd' and raw.startswith(b'8BPS'))):
            raise ValueError('Invalid document')
    except Exception:
        return jsonify(error='Artwork content does not match its file type.'), 400
    (UPLOADS / filename).write_bytes(raw)
    mark_owned(filename)
    return jsonify({'filename': filename, 'originalName': f.filename, 'path': f'/uploads/{filename}'})

@app.route('/uploads/<path:filename>')
def serve_upload(filename):
    p = gallery_file(filename)
    auth = request.authorization
    password = os.getenv('ADMIN_PASSWORD', '')
    admin_ok = bool(password and auth and auth.type == 'basic' and auth.username == 'maxheads' and hmac.compare_digest((auth.password or '').encode(), password.encode()))
    if not admin_ok and not owns(filename):
        abort(404)
    response = send_from_directory(UPLOADS, filename, as_attachment=p.suffix.lower() not in {'.png','.jpg','.jpeg','.webp'})
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response

def generate_order_pdf(order):
    """Generate a simple high-res PDF proof of the order."""
    try:
        from reportlab.lib.pagesizes import letter
        from reportlab.pdfgen import canvas
        from reportlab.lib.units import inch
        import io
        buf = io.BytesIO()
        c = canvas.Canvas(buf, pagesize=letter)
        w, h = letter
        c.setFont('Helvetica-Bold', 18)
        c.drawString(1*inch, h - 1*inch, f"MaxHeads Order — {order['id']}")
        c.setFont('Helvetica', 11)
        y = h - 1.5*inch
        lines = [
            f"Size: {order.get('size', '—')}",
            f"Port: {order.get('port', '—')}",
            f"Grommet: {order.get('grommet', '—')}",
            f"Design: {order.get('designType', '—')}",
            f"Customer: {order['customer'].get('name', '—')}",
            f"Email: {order['customer'].get('email', '—')}",
            f"Total: ${order.get('total', '—')}",
            "",
            "Artwork proof attached or available via order system.",
            "Final proof will be sent before printing."
        ]
        for line in lines:
            c.drawString(1*inch, y, line)
            y -= 16
        c.save()
        buf.seek(0)
        return buf.read()
    except Exception as e:
        print(f'PDF gen failed: {e}')
        return None

def payment_status(order):
    if order.get('status') == 'paid':
        return 'PAID (live)' if order.get('paypalMode') == 'live' else 'PAID (sandbox)'
    return 'Cash pending' if order.get('status') == 'pending_cash' else 'Payment pending'

def send_order_email(order):
    """Send order notification with PDF attachment."""
    to_email = os.getenv('ORDER_EMAIL', 'heads@maxheads.com')
    smtp_host = os.getenv('SMTP_HOST', 'smtp.gmail.com')
    smtp_user = os.getenv('SMTP_USER')
    smtp_pass = os.getenv('SMTP_PASS')
    smtp_port = int(os.getenv('SMTP_PORT', 587))

    subject = f"New MaxHeads Order — {order['id']}"
    # Build artwork link
    art_path = order.get('artworkPath') or ''
    art_link = local_artwork_link(art_path)
    proof_link = local_artwork_link(order.get('proofLogo'))
    original_logo_link = local_artwork_link(order.get('originalDesignLogo'))
    if original_logo_link == proof_link:
        original_logo_link = None

    heads = order.get('heads') or [{}]
    heads_text = chr(10).join([f"  Head {i+1}: {h.get('size','—')} / Port {h.get('port','—')}" for i, h in enumerate(heads)]) or '  1 head'
    c = order.get('customer', {})

    body = f"""
MAXHEADS ORDER — {order['id']}
{order.get('createdAt', '')}

CUSTOMER
Name:    {c.get('name', '—')}
Email:   {c.get('email', '—')}
Phone:   {c.get('phone', '—')}
Address: {c.get('address', '—')}
City:    {c.get('city', '—')}, {c.get('state', '—')} {c.get('zip', '—')}
Band:    {c.get('band', '—')}
Notes:   {c.get('notes', '—')}
Message to the crew: {c.get('crewMessage', '—')}

ORDER
{heads_text}
Shipping: {order.get('shipping', '—')}
Total:    ${order.get('total', '—')}
Payment:  {order.get('paymentMethod', 'PayPal')}
Status:   {payment_status(order)}
Engine:   {order.get('engine', 'grok')}

ARTWORK
{art_link or 'No file — Grok design or text-only'}
PROOF LOGO
{proof_link or 'None'}
{('ORIGINAL AI INPUT LOGO: ' + original_logo_link) if original_logo_link else ''}

— MaxHeads
"""

    attachments = []
    for i, head in enumerate(heads):
        proof = head.get('layoutProof') or ''
        name = Path(proof).name
        if proof == '/uploads/' + name and name.startswith('layout-') and (UPLOADS / name).is_file():
            attachments.append({'filename': f'Head-{i+1}-layout-proof.png', 'content': base64.b64encode((UPLOADS / name).read_bytes()).decode('ascii')})
    resend_key = os.getenv('RESEND_API_KEY')
    if not resend_key:
        print('=== ORDER EMAIL (no Resend key) ===')
        app.logger.warning('Order email not configured')
        return False

    try:
        # Shop email
        requests.post(
            'https://api.resend.com/emails',
            headers={'Authorization': f'Bearer {resend_key}', 'Content-Type': 'application/json'},
            json={
                'from': 'MaxHeads Orders <orders@maxheads.com>',
                'to': [to_email],
                'subject': subject,
                'text': body,
                'attachments': attachments
            },
            timeout=15
        ).raise_for_status()
        print(f'Email sent to {to_email}')

        # Customer confirmation
        cust_email = c.get('email')
        if cust_email:
            requests.post(
                'https://api.resend.com/emails',
                headers={'Authorization': f'Bearer {resend_key}', 'Content-Type': 'application/json'},
                json={
                    'from': 'MaxHeads <orders@maxheads.com>',
                    'to': [cust_email],
                    'subject': f"MaxHeads Order Received — {order['id']}",
                    'text': f"""Hey {c.get('name', 'there')},

We got your MaxHeads order.

Order: {order['id']}
{heads_text}
Total: ${order.get('total', '—')}
Payment: {payment_status(order)}

We'll send a proof before anything gets printed.
Questions? Reply to this email or hit heads@maxheads.com.

Rock on,
MaxHeads"""
                },
                timeout=15
            ).raise_for_status()
            app.logger.info('Customer confirmation submitted')

        return True
    except Exception as e:
        app.logger.warning('Order email submission failed')
        return False
    

def store_layout_proofs(heads):
    from PIL import Image
    for head in heads:
        proof = head.pop('layoutProof', None)
        if not isinstance(proof, str) or not proof.startswith('data:image/png;base64,') or len(proof) > 3000000:
            raise ValueError('Missing or invalid approved layout proof.')
        try:
            raw = base64.b64decode(proof.split(',', 1)[1], validate=True)
            with Image.open(io.BytesIO(raw)) as im:
                if im.format != 'PNG' or im.size != (640, 640):
                    raise ValueError('Invalid proof dimensions.')
                im.load()
                buf = io.BytesIO()
                im.convert('RGBA').save(buf, format='PNG')
            raw = buf.getvalue()
        except Exception as exc:
            raise ValueError('Invalid layout proof image.') from exc
        name = 'layout-' + hashlib.sha256(raw).hexdigest() + '.png'
        temp = UPLOADS / (uuid.uuid4().hex + '.tmp')
        try:
            temp.write_bytes(raw)
            temp.replace(UPLOADS / name)
        finally:
            temp.unlink(missing_ok=True)
        head['layoutProof'] = '/uploads/' + name


def validated_price(data):
    heads = data.get('heads')
    if not isinstance(heads, list) or not 1 <= len(heads) <= 50:
        raise ValueError('Select between 1 and 50 drumheads.')
    pickup = data.get('pickup')
    if not isinstance(pickup, bool):
        raise ValueError('Choose a delivery method.')
    if data.get('paymentMethod') == 'cash' and not pickup:
        raise ValueError('Cash is available for pickup only.')
    total = 0
    for head in heads:
        if not isinstance(head, dict) or head.get('size') not in ['16"','18"','20"','22"','24"']:
            raise ValueError('Invalid drumhead size.')
        if head.get('port') not in ['None','4"','5"','6"'] or head.get('grommet') not in ['None','Black','White','Chrome']:
            raise ValueError('Invalid drumhead options.')
        total += 120 + (20 if head['grommet'] != 'None' else 0)
    return total + (0 if pickup else 25)


@app.route('/api/orders', methods=['POST'])
def create_order():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'Invalid order'}), 400
    try:
        total = validated_price(data)
        if not isinstance(data.get('customer'), dict):
            raise ValueError('Invalid customer details.')
        customer = data['customer']
        for key in ('name','email','phone','address','city','state','zip','band','notes','crewMessage'):
            value = customer.get(key, '')
            if not isinstance(value, str) or len(value) > 10000:
                raise ValueError('Invalid customer details.')
            customer[key] = value.strip()
        if sum(ch.isalpha() for ch in customer['name']) < 2:
            raise ValueError('Please enter your name.')
        if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', customer['email']):
            raise ValueError('Please enter a valid email.')
        if not re.fullmatch(r'[+\d().\s-]+', customer['phone']) or not re.fullmatch(r'1?[0-9]{10}', re.sub(r'\D', '', customer['phone'])):
            raise ValueError('Please enter a valid phone number.')
        if not data['pickup'] and not all(customer[k] for k in ('address','city','state','zip')):
            raise ValueError('Please complete your shipping address.')
        if len(customer['crewMessage']) > 2000:
            raise ValueError('Personal message is too long.')
        if any(not owns(name) for name in artwork_references(data)):
            raise ValueError('Artwork belongs to another session. Please upload it again.')
        store_layout_proofs(data['heads'])
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    if data.get('paymentMethod') not in ('cash', 'paypal'):
        return jsonify({'error': 'Invalid payment method.'}), 400
    order = {
        'id': f'MH-{datetime.now().strftime("%Y%m%d")}-{uuid.uuid4().hex[:6].upper()}',
        'createdAt': datetime.now().isoformat(),
        'size': data.get('size'),
        'port': data.get('port'),
        'grommet': data.get('grommet'),
        'designType': data.get('designType'),
        'artworkPath': data.get('artworkPath'),
        'engine': data.get('engine', 'grok'),
        'proofLogo': data.get('proofLogo'),
        'originalDesignLogo': data.get('originalDesignLogo'),
        'customer': data.get('customer', {}),
        'heads': data.get('heads') or [],
        'backgroundColor': data.get('backgroundColor'),
        'paymentMethod': 'cash' if data.get('paymentMethod') == 'cash' else 'PayPal',
        'shipping': 'Store Pickup' if data['pickup'] else 'Ground Shipping',
        'pickup': data['pickup'],
        'total': total,
        'status': 'pending_cash' if data.get('paymentMethod') == 'cash' else 'pending_payment',
        'emailStatus': 'not_attempted'
    }
    if data['paymentMethod'] == 'paypal':
        return begin_paypal(data, order)
    try:
        save_order(order)
    except OSError:
        app.logger.exception('Order storage failed')
        return jsonify({'error': 'Order could not be saved. Please try again.'}), 503
    print(f'=== NEW ORDER ===')
    print(f'ID: {order["id"]}')
    app.logger.info('Order saved')
    print(f'Size: {order["size"]} | Total: ${order["total"]}')
    print(f'Shipping: {order["shipping"]}')
    print(f'=================')
    try:
        order['emailStatus'] = 'submitted' if send_order_email(order) else 'failed'
    except Exception:
        order['emailStatus'] = 'failed'
        app.logger.exception('Order email failed')
    try:
        save_order(order)
    except OSError:
        app.logger.exception('Could not update email status; original order remains saved')
    return jsonify({'orderId': order['id'], 'order': order})

# Sandbox and live checkout. Durable request IDs and file locks protect retries.
@contextmanager
def payment_lock(key):
    with (ORDER_DIR / (key + '.lock')).open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield

def paypal_mode():
    mode = os.getenv('PAYPAL_MODE', 'sandbox').strip().lower()
    if mode not in ('sandbox', 'live'):
        raise ValueError('Invalid PayPal mode.')
    return mode

def paypal_call(method, path, payload=None, request_id=None):
    base = {'sandbox': 'https://api-m.sandbox.paypal.com', 'live': 'https://api-m.paypal.com'}[paypal_mode()]
    token = requests.post(base + '/v1/oauth2/token', auth=(os.environ['PAYPAL_CLIENT_ID'], os.environ['PAYPAL_CLIENT_SECRET']), data={'grant_type':'client_credentials'}, timeout=20)
    token.raise_for_status()
    headers = {'Authorization':'Bearer ' + token.json()['access_token'], 'Content-Type':'application/json', 'Prefer':'return=representation'}
    if request_id: headers['PayPal-Request-Id'] = request_id
    res = requests.request(method, base + path, headers=headers, json=payload, timeout=35)
    res.raise_for_status()
    return res.json()

def begin_paypal(data, order):
    key = data.get('checkoutKey', '')
    if not isinstance(key, str) or not re.fullmatch(r'[a-f0-9]{32}', key):
        return jsonify(error='Invalid checkout key.'), 400
    try:
        with payment_lock(key):
            order['id'] = 'MH-' + key.upper()
            path = ORDER_DIR / (order['id'] + '.json')
            if path.exists():
                order = json.loads(path.read_text())
            else:
                order['checkoutKey'] = key
                order['paypalMode'] = paypal_mode()
                save_order(order)
            if order.get('paypalMode', 'sandbox') != paypal_mode():
                return jsonify(error='Checkout belongs to a different payment environment. Start a new checkout.'), 409
            if order['status'] == 'paid':
                return jsonify(error='This order is already paid.'), 409
            if order.get('paypalOrderId') and order.get('approvalUrl'):
                return jsonify(approvalUrl=order['approvalUrl'])
            base = os.getenv('APP_BASE_URL') or ('https://' + os.environ['RAILWAY_PUBLIC_DOMAIN'] if os.getenv('RAILWAY_PUBLIC_DOMAIN') else request.host_url.rstrip('/'))
            result = paypal_call('POST','/v2/checkout/orders', {'intent':'CAPTURE','purchase_units':[{'custom_id':order['id'],'amount':{'currency_code':'USD','value':f"{order['total']:.2f}"}}], 'payment_source':{'paypal':{'experience_context':{'shipping_preference':'NO_SHIPPING','user_action':'PAY_NOW','return_url':base.rstrip('/')+'/?payment=return&key='+key,'cancel_url':base.rstrip('/')+'/?payment=cancel&key='+key}}}}, 'create-'+key)
            order['paypalOrderId'] = result['id']
            order['approvalUrl'] = next(x['href'] for x in result['links'] if x['rel'] in ('approve','payer-action'))
            save_order(order)
            return jsonify(approvalUrl=order['approvalUrl'])
    except Exception:
        app.logger.exception('PayPal order creation failed')
        return jsonify(error='PayPal could not start. Retry the same checkout.'), 502

@app.route('/api/paypal/capture', methods=['POST'])
def paypal_capture():
    data = request.get_json(silent=True) or {}
    key = data.get('key','')
    if not isinstance(key,str) or not re.fullmatch(r'[a-f0-9]{32}',key): return jsonify(error='Invalid checkout.'),400
    try:
        with payment_lock(key):
            path = ORDER_DIR / ('MH-'+key.upper()+'.json')
            if not path.exists(): return jsonify(error='Order not found.'),404
            order = json.loads(path.read_text())
            if order.get('paypalMode', 'sandbox') != paypal_mode():
                return jsonify(error='Payment environment mismatch. Contact MaxHeads.'), 409
            pid = order.get('paypalOrderId')
            if not pid or pid != data.get('paypalOrderId'): return jsonify(error='Payment does not match order.'),400
            if order.get('paypalMode', 'sandbox') != paypal_mode():
                return jsonify(error='Checkout belongs to a different payment environment. Start a new checkout.'), 409
            if order['status'] == 'paid': return jsonify(orderId=order['id'],status='paid')
            result = paypal_call('GET','/v2/checkout/orders/'+pid)
            if result.get('status') == 'APPROVED':
                result = paypal_call('POST','/v2/checkout/orders/'+pid+'/capture',{},'capture-'+key)
            units = result.get('purchase_units',[])
            captures = units[0].get('payments',{}).get('captures',[]) if len(units)==1 else []
            if result.get('status') != 'COMPLETED' or len(captures)!=1 or units[0].get('custom_id') != order['id'] or captures[0].get('status') != 'COMPLETED' or captures[0].get('amount') != {'currency_code':'USD','value':f"{order['total']:.2f}"}:
                return jsonify(error='Payment not confirmed. Do not place another order; contact MaxHeads.'),409
            order.update(status='paid',paypalMode=paypal_mode(),captureId=captures[0]['id'],emailStatus='not_attempted')
            save_order(order)
            order['emailStatus'] = 'submitted' if send_order_email(order) else 'failed'
            save_order(order)
            return jsonify(orderId=order['id'],status='paid')
    except Exception:
        app.logger.exception('PayPal capture failed')
        return jsonify(error='Payment confirmation unavailable. Retry confirmation, not a new order.'),502

if __name__ == '__main__':
    print('MaxHeads Order App starting...')
    print(f'PayPal mode: {os.getenv("PAYPAL_MODE", "sandbox")}')
    app.run(host='0.0.0.0', port=int(os.getenv('PORT', 3000)), debug=False)

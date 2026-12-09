import os, sqlite3, csv, io, shutil, tempfile, time, threading, json, urllib.request, urllib.error, secrets, re, math, mimetypes, base64, xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from urllib.parse import urlencode, quote
from flask import has_request_context as flask_has_request_context
from flask import Flask, render_template, request, redirect, url_for, Response, abort, flash, session, g, send_from_directory, jsonify
import requests

from werkzeug.security import generate_password_hash, check_password_hash

APP_DIR=os.path.dirname(os.path.abspath(__file__))
# Preserve the legacy Windows layout by default. Docker explicitly sets
# MYCOUCH_DATA_DIR=/app/data in docker-compose.yml / Dockerfile.
DATA_DIR=os.path.abspath(os.environ.get('MYCOUCH_DATA_DIR') or APP_DIR)
os.makedirs(DATA_DIR,exist_ok=True)
_SECRET_FILE=os.path.join(DATA_DIR,'.pla-secret')
def _app_secret():
    env=os.environ.get('MYCOUCH_SECRET') or os.environ.get('PLA_SECRET')
    if env: return env
    try:
        if os.path.exists(_SECRET_FILE): return open(_SECRET_FILE,'r',encoding='utf-8').read().strip()
        value=secrets.token_hex(32)
        with open(_SECRET_FILE,'w',encoding='utf-8') as f: f.write(value)
        return value
    except OSError:
        return secrets.token_hex(32)

app=Flask(__name__); app.secret_key=_app_secret()
app.config.update(SESSION_COOKIE_HTTPONLY=True,SESSION_COOKIE_SAMESITE='Lax',SESSION_COOKIE_SECURE=(os.environ.get('MYCOUCH_SECURE_COOKIE') or os.environ.get('PLA_SECURE_COOKIE','0'))=='1',PERMANENT_SESSION_LIFETIME=timedelta(days=30))
BUILD_LOCK=threading.Lock()
APP_VERSION='3.1.1-dev.2'
PLEX_UPDATE_STATUS={'running':False,'last_update':None,'error':None}
SMART_LOCK=threading.Lock(); SMART_MODEL=None; SMART_VECTORS=None; SMART_IDS=None
BUILD_STATUS={'running':False,'stage':'Idle','percent':0,'current':0,'total':0,'message':'','started_at':None,'elapsed':0,'error':None,'complete':False}
ARR_LOCK=threading.Lock()
TAUTULLI_LOCK=threading.Lock()
BACKUP_LOCK=threading.Lock()
BACKUP_STATUS={'running':False,'last_backup':None,'error':None}
DISCORD_BOT_STATUS={'running':False,'connected':False,'user':'','error':'','commands_synced':False,'sync_count':0,'guild_id':''}
PLEX_ITEM_VALIDITY={}
TAUTULLI_STATUS={'running':False,'stage':'Idle','percent':0,'current':0,'total':0,'message':'','started_at':None,'elapsed':0,'error':None,'complete':False}
ARR_STATUS={'running':False,'stage':'Idle','percent':0,'current':0,'total':0,'message':'','started_at':None,'elapsed':0,'error':None,'complete':False,'radarr':{},'sonarr':{}}
DEFAULT_DB_PATH=os.environ.get('PLEX_DB','')
CONFIG_DB=os.path.join(DATA_DIR,'auditor.db')
CACHE_DB=os.path.join(DATA_DIR,'auditor-cache.db')

def get_db_path():
    c=config(); row=c.execute("select value from settings where key='plex_db'").fetchone(); c.close()
    return row['value'] if row and row['value'] else DEFAULT_DB_PATH

def discover_plex_backup():
    """Find the newest stable, readable Plex library backup."""
    backup_dir = os.environ.get('PLEX_BACKUP_DIR', '').strip()

    if not backup_dir:
        return None

    if not os.path.isdir(backup_dir):
        raise RuntimeError(
            f"Plex backup directory unavailable: {backup_dir}"
        )

    pattern = re.compile(
        r'^com\.plexapp\.plugins\.library\.db-(\d{4}-\d{2}-\d{2})$'
    )

    candidates = []

    for name in os.listdir(backup_dir):
        match = pattern.fullmatch(name)
        if not match:
            continue

        try:
            datetime.strptime(match.group(1), '%Y-%m-%d')
            path = os.path.join(backup_dir, name)
            stat = os.stat(path)

            # Ignore empty or recently modified files.
            if stat.st_size == 0:
                continue
            if time.time() - stat.st_mtime < 3600:
                continue

            candidates.append((match.group(1), path))

        except (OSError, ValueError):
            continue

    candidates.sort(reverse=True)

    for date, path in candidates:
        try:
            before = os.stat(path)

            uri = (
                'file:' + quote(os.path.abspath(path), safe='/')
                + '?mode=ro&immutable=1'
            )

            with sqlite3.connect(uri, uri=True, timeout=30) as db:

                # Plex uses custom SQLite tokenizers that prevent
                # standard Python SQLite from running quick_check.
                # Validate essential tables using readable records.
                required_tables = (
                    'library_sections',
                    'metadata_items',
                    'media_items',
                    'media_parts'
                )

                for table in required_tables:
                    count = db.execute(
                        f'SELECT COUNT(*) FROM {table}'
                    ).fetchone()[0]
                    if count < 1:
                        raise ValueError(
                            f'Empty Plex database table: {table}'
                        )

                tables = {
                    row[0] for row in db.execute(
                        "SELECT name FROM sqlite_master "
                        "WHERE type='table'"
                    )
                }

                if not {
                    'library_sections',
                    'metadata_items',
                    'media_items',
                    'media_parts'
                }.issubset(tables):
                    continue

                libraries = db.execute(
                    'SELECT COUNT(*) FROM library_sections'
                ).fetchone()[0]

                if libraries < 1:
                    continue

            after = os.stat(path)

            # Reject a file that changed during validation.
            if (
                before.st_size != after.st_size
                or before.st_mtime_ns != after.st_mtime_ns
            ):
                continue

            return path

        except (sqlite3.Error, OSError):
            continue

    raise RuntimeError(
        f"No valid Plex library backup found in {backup_dir}"
    )

def plex():
    db_path=get_db_path()
    uri='file:'+db_path.replace('\\','/')+'?mode=ro'
    try: return sqlite3.connect(uri,uri=True)
    except Exception: return sqlite3.connect(db_path)
def config():
    c=sqlite3.connect(CONFIG_DB); c.row_factory=sqlite3.Row
    c.execute('create table if not exists protected(kind text,title text,note text,primary key(kind,title))')
    c.execute('create table if not exists review(kind text,item_id integer,title text,action text default "review",note text,added_at text default current_timestamp,primary key(kind,item_id))')
    c.execute('create table if not exists settings(key text primary key,value text)')
    c.execute("create table if not exists smart_search_history(id integer primary key autoincrement,query text not null,owner_key text not null default 'shared',searched_at integer not null)")
    # v2.9.12: migrate the original globally-unique history so Plex users can have personal histories.
    history_cols={r[1] for r in c.execute('pragma table_info(smart_search_history)').fetchall()}
    if 'owner_key' not in history_cols:
        c.execute('alter table smart_search_history rename to smart_search_history_legacy')
        c.execute("create table smart_search_history(id integer primary key autoincrement,query text not null,owner_key text not null default 'shared',searched_at integer not null)")
        c.execute("insert into smart_search_history(query,owner_key,searched_at) select query,'shared',searched_at from smart_search_history_legacy")
        c.execute('drop table smart_search_history_legacy')
    c.execute('create unique index if not exists idx_smart_search_history_owner_query on smart_search_history(owner_key,query)')
    c.execute('create index if not exists idx_smart_search_history_recent on smart_search_history(owner_key,searched_at desc)')
    c.execute('create table if not exists mobile_auth_pending(state text primary key,pin_id integer not null,created_at integer not null)')
    c.execute('create table if not exists mobile_auth_codes(code text primary key,profile_json text not null,expires_at integer not null)')
    # Plex user tokens are kept server-side only so user-specific Plex actions (such as playlists) never expose tokens to the browser.
    c.execute('create table if not exists plex_user_tokens(owner_key text primary key,token text not null,updated_at integer not null)')
    c.execute("create table if not exists smart_playlists(id integer primary key autoincrement,owner_key text not null,name text not null,media_type text not null default 'movie',rule text not null,created_at integer not null)")
    smart_cols={r[1] for r in c.execute('pragma table_info(smart_playlists)').fetchall()}
    for col,ddl in [('query','text'),('plex_playlist_id','text'),('sync_enabled','integer not null default 0'),('last_synced','integer'),('last_sync_error','text')]:
        if col not in smart_cols: c.execute(f'alter table smart_playlists add column {col} {ddl}')
    c.execute('create table if not exists security_events(id integer primary key autoincrement,event_type text not null,ip text,path text,method text,user_agent text,detail text,created_at integer not null)')
    c.execute('create index if not exists idx_security_events_created on security_events(created_at desc)')

    c.execute('create table if not exists discord_posts(id integer primary key autoincrement,category text,item_key text,message text,posted_at integer)')
    c.execute('create index if not exists idx_discord_posts_recent on discord_posts(posted_at)')
    c.execute('create table if not exists leaving_soon(kind text,item_id integer,title text,size_gb real,deadline integer,status text default "announced",discord_posted integer default 0,added_at integer,primary key(kind,item_id))')
    c.execute('create table if not exists tautulli_activity(kind text,item_id integer,plays integer default 0,last_watched integer,last_user text,users_json text,synced_at text default current_timestamp,primary key(kind,item_id))')
    c.execute('create table if not exists tautulli_history(event_key text primary key,kind text,item_id integer,watched_at integer,user text,duration integer default 0,media_type text,transcode_decision text)')
    c.execute('create table if not exists tautulli_media_identity(kind text,item_id integer,title text,year integer,current_item_id integer,updated_at text default current_timestamp,primary key(kind,item_id))')
    c.execute('create index if not exists idx_tautulli_history_date on tautulli_history(watched_at)')
    c.execute('create index if not exists idx_tautulli_history_item on tautulli_history(kind,item_id)')
    c.execute('create table if not exists arr_matches(kind text,item_id integer,arr_id integer,title_slug text,arr_title text,arr_path text,matched_by text,synced_at text default current_timestamp,primary key(kind,item_id))')
    c.commit(); return c

def source_conn(path=None):
    db_path = path or get_db_path()
    from pathlib import Path
    uri = Path(db_path).resolve().as_uri() + '?mode=ro&immutable=1'
    c = sqlite3.connect(uri, uri=True)
    c.row_factory = sqlite3.Row
    return c

def setting(key, default=''):
    started=time.perf_counter()
    c=config(); r=c.execute('select value from settings where key=?',(key,)).fetchone(); c.close()
    if flask_has_request_context() and hasattr(g,'requests_timing'):
        g.requests_timing['settings']+= (time.perf_counter()-started)*1000
        g.requests_timing['settings_count']+=1
    return r['value'] if r and r['value'] is not None else default

def set_setting(key,value):
    c=config(); c.execute('insert or replace into settings(key,value) values(?,?)',(key,value)); c.commit(); c.close()


def admin_configured():
    return bool(setting('admin_password_hash',''))

def is_admin():
    return bool(session.get('admin')) and admin_configured()

def csrf_token():
    token=session.get('_csrf')
    if not token:
        token=secrets.token_urlsafe(32); session['_csrf']=token
    return token

app.jinja_env.globals.update(is_admin=is_admin, csrf_token=csrf_token, app_version=APP_VERSION)


@app.route('/sw.js')
def service_worker():
    response = send_from_directory(app.static_folder, 'service-worker.js')
    response.headers['Cache-Control'] = 'no-cache'
    response.headers['Service-Worker-Allowed'] = '/'
    return response

def plex_user():
    return session.get('plex_user') or {}

def _plex_user_owner_key(profile=None):
    profile=profile or plex_user()
    return str(profile.get('uuid') or profile.get('id') or profile.get('username') or profile.get('email') or '').strip()

def _save_plex_user_token(profile, token):
    owner=_plex_user_owner_key(profile)
    if not owner or not token: return
    c=config(); c.execute('insert or replace into plex_user_tokens(owner_key,token,updated_at) values(?,?,?)',(owner,token,int(time.time()))); c.commit(); c.close()

def _plex_user_token(profile=None):
    owner=_plex_user_owner_key(profile)
    if not owner: return ''
    c=config(); row=c.execute('select token from plex_user_tokens where owner_key=?',(owner,)).fetchone(); c.close()
    return (row['token'] if row else '') or ''

def _forget_plex_user_token(profile=None):
    owner=_plex_user_owner_key(profile)
    if not owner: return
    c=config(); c.execute('delete from plex_user_tokens where owner_key=?',(owner,)); c.commit(); c.close()

def has_plex_access():
    machine=setting('plex_machine_id','').strip()
    return bool(plex_user()) and bool(machine) and session.get('plex_server_access')==machine

def _request_ip():
    # MyCouch is normally reached through Cloudflare Tunnel. CF-Connecting-IP is
    # Cloudflare's original-client header; fall back to Flask's peer address.
    return (request.headers.get('CF-Connecting-IP') or request.remote_addr or '')[:64]

def security_log(event_type, detail='', path=None):
    try:
        now=int(time.time()); c=config()
        c.execute('insert into security_events(event_type,ip,path,method,user_agent,detail,created_at) values(?,?,?,?,?,?,?)',
                  ((event_type or '')[:48],_request_ip(),(path if path is not None else request.path)[:300],
                   request.method[:12],(request.headers.get('User-Agent') or '')[:300],(detail or '')[:500],now))
        # Security Activity is deliberately lightweight: retain 30 days only.
        c.execute('delete from security_events where created_at<?',(now-30*86400,))
        c.commit(); c.close()
    except Exception:
        pass

def _plex_account_has_server_access(token):
    """Verify that a Plex login can see this configured Plex Media Server.

    Authentication alone is not authorization: the account must receive the
    configured machineIdentifier from plex.tv's resource list. Fail closed.
    """
    machine=setting('plex_machine_id','').strip()
    if not machine:
        return False, 'MyCouch has not detected the Plex server identity yet. An admin must Save & Test Plex in Settings.'
    headers=dict(_plex_auth_headers()); headers['X-Plex-Token']=token
    try:
        r=requests.get('https://plex.tv/api/v2/resources',params={'includeHttps':'1','includeRelay':'1','includeIPv6':'1'},headers=headers,timeout=15)
        r.raise_for_status()
        resources=[]
        try:
            data=r.json()
            resources=data if isinstance(data,list) else (data.get('MediaContainer',{}).get('Device',[]) if isinstance(data,dict) else [])
        except ValueError:
            root=ET.fromstring(r.content)
            resources=[node.attrib for node in root.findall('.//Device')]
        for resource in resources or []:
            rid=str(resource.get('clientIdentifier') or resource.get('clientidentifier') or resource.get('machineIdentifier') or '')
            provides=str(resource.get('provides') or '')
            if secrets.compare_digest(rid,machine) and ('server' in provides.lower() or not provides):
                return True, ''
        return False, 'This Plex account does not have access to this Plex server.'
    except Exception as e:
        return False, 'MyCouch could not verify access to this Plex server ('+type(e).__name__+').'

def sort_url(column):
    args=request.args.to_dict(flat=True)
    current=args.get('sort','')
    direction=args.get('dir','desc').lower()
    args['sort']=column
    args['dir']='desc' if current==column and direction=='asc' else 'asc'
    args['page']='1'
    return request.path+'?'+urlencode(args)

def sort_mark(column):
    if request.args.get('sort')!=column: return ''
    return ' ▲' if request.args.get('dir','desc').lower()=='asc' else ' ▼'

app.jinja_env.globals.update(plex_user=plex_user, has_plex_access=has_plex_access, sort_url=sort_url, sort_mark=sort_mark)
app.jinja_env.filters['timestamp_date']=lambda v: datetime.fromtimestamp(int(v)).strftime('%d %b %Y') if v else '—'
app.jinja_env.filters['timestamp_datetime']=lambda v: datetime.fromtimestamp(int(v)).strftime('%d %b %Y %H:%M:%S') if v else '—'

# Endpoints that expose library/history data require a verified Plex account.
PLEX_ENDPOINTS={'seerr_request_art','seerr_my_requests','seerr_movie_request','seerr_verify_session','seerr_account','dashboard_section','request_page','request_detail','seerr_discovery','dashboard','movie_page','tv_page','movie_detail','show_detail','smart_search','tonight_on_mycouch','tonight_playlist_add','my_playlist','playlist_add_api','playlist_remove_api','playlist_list_api','smart_playlist_create_api','smart_search_history_clear','smart_search_poster','now_playing_api','media_preview_api','cleanup','my_history','services','services_status_api','file_processing','changelog'}
# These are reachable before Plex authorization. Dashboard renders only the landing page while signed out.
ANON_ENDPOINTS={'dashboard','setup_admin','login','logout','static','service_worker','robots_txt','plex_signin','plex_callback','plex_mobile_callback','plex_mobile_finalize','plex_logout'}

@app.after_request
def security_headers(response):
    started=time.perf_counter()
    response.headers.setdefault('X-Content-Type-Options','nosniff')
    response.headers.setdefault('X-Frame-Options','SAMEORIGIN')
    response.headers.setdefault('Referrer-Policy','same-origin')
    response.headers.setdefault('Permissions-Policy','camera=(), microphone=(), geolocation=()')
    response.headers.setdefault('X-Robots-Tag','noindex, nofollow, noarchive, nosnippet')
    if has_plex_access() or is_admin():
        response.headers.setdefault('Cache-Control','private, no-store')
    if hasattr(g,'requests_timing') and response.status_code==200 and has_plex_access():
        timings=g.requests_timing
        timings['headers']=(time.perf_counter()-started)*1000
        timings['total']=(time.perf_counter()-g.requests_started)*1000
        response.headers['Server-Timing']=', '.join(f'{key};dur={value:.1f}' for key,value in timings.items() if key!='settings_count')+f", settings_calls;desc=\"{timings['settings_count']}\""
    return response

@app.get('/robots.txt')
def robots_txt():
    return Response('User-agent: *\\nDisallow: /\\n',mimetype='text/plain',headers={'Cache-Control':'public, max-age=3600'})

# Development-only readiness marker, captured once at process startup.
_DEV_BUILD = None
if os.name == 'nt' and os.path.normcase(APP_DIR) == os.path.normcase(r'C:\Scripts\MyCouchDev'):
    try:
        import subprocess
        _DEV_BUILD = subprocess.check_output(
            ['git', 'rev-parse', 'HEAD'], cwd=APP_DIR,
            timeout=5, stderr=subprocess.DEVNULL
        ).decode('ascii').strip()
        if not re.fullmatch(r'[0-9a-f]{40}', _DEV_BUILD):
            _DEV_BUILD = None
    except (OSError, ValueError, subprocess.SubprocessError):
        _DEV_BUILD = None

@app.get('/_dev/health')
def dev_health():
    if not _DEV_BUILD or request.remote_addr != '127.0.0.1' or request.host != '127.0.0.1:8090':
        abort(404)
    response = jsonify(status='ok', build=_DEV_BUILD)
    response.headers['Cache-Control'] = 'no-store'
    return response

# Development update API: fixed commands only, protected by security_gate.
@app.get('/api/dev-update/status')
def dev_update_status():
    if not _DEV_BUILD or not is_admin():
        abort(404)
    state = {}
    try:
        with open(r'C:\Scripts\MyCouchDev-Worker\status.json', encoding='utf-8-sig') as f:
            raw = json.load(f)
        state = {k: raw.get(k) for k in ('state', 'message', 'timestamp')}
    except (OSError, ValueError):
        pass
    return jsonify(build=_DEV_BUILD, worker=state)

@app.post('/api/dev-update/check')
def dev_update_check():
    if not _DEV_BUILD or not is_admin():
        abort(404)
    try:
        result = subprocess.run(
            ['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
             '-File', os.path.join(APP_DIR, 'tools', 'check-dev-update.ps1')],
            cwd=APP_DIR, capture_output=True, text=True, timeout=60, check=True)
        plan = json.loads(result.stdout)
        if plan.get('Installed') != _DEV_BUILD:
            return jsonify(error='Running build differs from installed commit. Restart required.'), 409
        target = plan.get('Available', '')
        if not re.fullmatch(r'[0-9a-f]{40}', target):
            raise ValueError('Invalid target')
        session['dev_update_target'] = target
        return jsonify(installed=_DEV_BUILD, available=target,
                       update_available=bool(plan.get('UpdateAvailable')),
                       changed_files=plan.get('ChangedFiles', []))
    except (OSError, ValueError, subprocess.SubprocessError):
        return jsonify(error='Development update check failed. Inspect locally.'), 503

@app.post('/api/dev-update/install')
def dev_update_install():
    if not _DEV_BUILD or not is_admin():
        abort(404)
    target = request.form.get('target', '')
    if not re.fullmatch(r'[0-9a-f]{40}', target) or target != session.get('dev_update_target') or target == _DEV_BUILD:
        return jsonify(error='Check for updates again before installing.'), 409
    root = r'C:\Scripts\MyCouchDev-Worker'
    pending = os.path.join(root, 'request.json')
    temp = None
    try:
        # Hold the same exclusive Windows file lock used by the worker.
        import msvcrt
        with open(os.path.join(root, 'worker.lock'), 'a+b') as lock:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            try:
                if os.path.exists(pending):
                    return jsonify(error='An update request is already pending.'), 409
                fd, temp = tempfile.mkstemp(dir=root, suffix='.tmp')
                with os.fdopen(fd, 'w', encoding='utf-8') as f:
                    json.dump({'action': 'install', 'target': target}, f)
                os.rename(temp, pending)
                temp = None
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        subprocess.run(['schtasks.exe', '/Run', '/TN', 'MyCouchDev-Updater'],
                       capture_output=True, timeout=15, check=True)
        session.pop('dev_update_target', None)
        return jsonify(accepted=True), 202
    except (OSError, subprocess.SubprocessError):
        return jsonify(error='Unable to queue or start worker. Inspect locally before retrying.'), 503
    finally:
        if temp and os.path.exists(temp):
            os.unlink(temp)

@app.before_request
def security_gate():
    if _DEV_BUILD and request.endpoint=='request_page':
        g.requests_started=time.perf_counter()
        g.requests_timing={'settings':0.0,'settings_count':0}
    if request.endpoint == 'dev_health':
        return None
    g.is_admin=is_admin()
    endpoint=request.endpoint
    # First run: require creation of an admin account before exposing the site.
    if not admin_configured() and endpoint not in {'setup_admin','static','service_worker','robots_txt'}:
        return redirect(url_for('setup_admin'))

    # Unknown/probe URLs are useful security signals and should not be redirected to a login form.
    if endpoint is None:
        suspicious=any(x in request.path.lower() for x in ('.env','wp-admin','wp-login','phpmyadmin','.git','xmlrpc','cgi-bin','actuator'))
        security_log('probe' if suspicious else 'not_found','Unknown path')
        abort(404)

    # Library/data pages require BOTH a Plex identity and verified access to this exact server.
    if endpoint in PLEX_ENDPOINTS and endpoint!='dashboard' and not has_plex_access():
        security_log('access_denied','Plex server authorization required')
        if request.method=='GET': return redirect(url_for('dashboard',next=request.path))
        abort(403)

    # Everything not explicitly public or Plex-user-facing remains admin-only.
    if endpoint not in ANON_ENDPOINTS and endpoint not in PLEX_ENDPOINTS and not is_admin():
        security_log('admin_denied','Admin authorization required')
        if request.method=='GET': return redirect(url_for('login',next=request.path))
        abort(403)

    # CSRF protection for every state-changing browser request.
    if request.method in ('POST','PUT','PATCH','DELETE'):
        sent=request.form.get('_csrf') or request.headers.get('X-CSRF-Token')
        if not sent or not secrets.compare_digest(sent,session.get('_csrf','')):
            security_log('csrf_rejected','Missing or invalid CSRF token')
            abort(400,'Invalid CSRF token')

@app.route('/setup-admin',methods=['GET','POST'])
def setup_admin():
    if admin_configured(): return redirect(url_for('login'))
    if request.method=='POST':
        username=(request.form.get('username') or 'admin').strip()[:64]
        password=request.form.get('password') or ''
        confirm=request.form.get('confirm') or ''
        if len(password)<12:
            flash('Use an admin password of at least 12 characters.','danger')
        elif password!=confirm:
            flash('Passwords do not match.','danger')
        else:
            set_setting('admin_username',username or 'admin')
            set_setting('admin_password_hash',generate_password_hash(password,method='scrypt'))
            session.clear(); session['admin']=True; csrf_token()
            flash('Admin account created. Plex authorization is required for library access.','success')
            return redirect(url_for('dashboard'))
    return render_template('setup_admin.html')

@app.route('/login',methods=['GET','POST'])
def login():
    if request.method=='POST':
        username=(request.form.get('username') or '').strip()
        password=request.form.get('password') or ''
        if username==setting('admin_username','admin') and check_password_hash(setting('admin_password_hash',''),password):
            remember=request.form.get('remember')=='1'
            session.clear(); session['admin']=True; session.permanent=remember
            if remember:
                try: days=max(1,min(int(setting('remember_days','30')),365))
                except (TypeError,ValueError): days=30
                app.permanent_session_lifetime=timedelta(days=days)
            csrf_token()
            nxt=request.args.get('next','')
            security_log('admin_login','Successful admin login')
            return redirect(nxt if nxt.startswith('/') and not nxt.startswith('//') else url_for('settings'))
        flash('Invalid username or password.','danger')
    return render_template('login.html')

@app.post('/logout')
def logout():
    security_log('admin_logout','Admin session ended')
    session.clear(); return redirect(url_for('dashboard'))

PLEX_AUTH_PRODUCT='MyCouch'

def _plex_auth_headers():
    client_id=setting('plex_auth_client_id','')
    if not client_id:
        client_id='mycouch-'+secrets.token_hex(16)
        set_setting('plex_auth_client_id',client_id)
    return {'Accept':'application/json','X-Plex-Product':PLEX_AUTH_PRODUCT,'X-Plex-Version':APP_VERSION,'X-Plex-Client-Identifier':client_id}

@app.get('/plex/signin')
def plex_signin():
    try:
        headers=_plex_auth_headers()
        r=requests.post('https://plex.tv/api/v2/pins?strong=true',headers=headers,timeout=15)
        r.raise_for_status(); pin=r.json()
        pin_id=int(pin['id']); code=pin['code']
        session['plex_pin_id']=pin_id

        # MyCouch Mobile must authenticate in the system browser because Google
        # blocks OAuth sign-in inside embedded WebViews. A one-time bridge lets
        # the browser return the completed Plex identity to the existing WebView
        # session without exposing the Plex token to the app.
        is_mobile='MyCouchMobile/' in (request.headers.get('User-Agent') or '')
        if is_mobile:
            state=secrets.token_urlsafe(32)
            c=config()
            now=int(time.time())
            c.execute('delete from mobile_auth_pending where created_at<?',(now-900,))
            c.execute('delete from mobile_auth_codes where expires_at<?',(now,))
            c.execute('insert into mobile_auth_pending(state,pin_id,created_at) values(?,?,?)',(state,pin_id,now))
            c.commit(); c.close()
            forward=url_for('plex_mobile_callback',pin_id=pin_id,state=state,_external=True)
        else:
            forward=url_for('plex_callback',pin_id=pin_id,_external=True)

        params={'clientID':headers['X-Plex-Client-Identifier'],'code':code,'context[device][product]':PLEX_AUTH_PRODUCT,'forwardUrl':forward}
        return redirect('https://app.plex.tv/auth#?'+urlencode(params))
    except Exception as e:
        flash('Could not start Plex sign-in: '+str(e),'danger')
        return redirect(url_for('dashboard'))

@app.get('/plex/mobile/callback')
def plex_mobile_callback():
    try:
        pin_id=int(request.args.get('pin_id') or 0)
        state=(request.args.get('state') or '').strip()
        now=int(time.time())
        c=config()
        row=c.execute('select pin_id,created_at from mobile_auth_pending where state=?',(state,)).fetchone()
        if not row or int(row['pin_id'])!=pin_id or int(row['created_at']) < now-900:
            c.close(); raise RuntimeError('Mobile Plex sign-in request expired or did not match')
        c.execute('delete from mobile_auth_pending where state=?',(state,))
        c.commit(); c.close()

        headers=_plex_auth_headers()
        r=requests.get(f'https://plex.tv/api/v2/pins/{pin_id}',headers=headers,timeout=15); r.raise_for_status()
        token=(r.json() or {}).get('authToken')
        if not token: raise RuntimeError('Plex sign-in was not completed')
        uh=dict(headers); uh['X-Plex-Token']=token
        u=requests.get('https://plex.tv/api/v2/user',headers=uh,timeout=15); u.raise_for_status(); profile=u.json() or {}
        allowed,reason=_plex_account_has_server_access(token)
        if not allowed:
            security_log('plex_denied',reason)
            raise RuntimeError(reason)
        safe_profile={'id':profile.get('id'),'uuid':profile.get('uuid'),'username':profile.get('username') or '',
                      'title':profile.get('title') or profile.get('friendlyName') or '',
                      'email':profile.get('email') or '', 'thumb':profile.get('thumb') or '', '_server_access':setting('plex_machine_id','').strip(),
                      '_plex_token':token}

        auth_code=secrets.token_urlsafe(32)
        c=config()
        c.execute('delete from mobile_auth_codes where expires_at<?',(now,))
        c.execute('insert into mobile_auth_codes(code,profile_json,expires_at) values(?,?,?)',
                  (auth_code,json.dumps(safe_profile),now+120))
        c.commit(); c.close()
        return redirect('mycouch://auth?code='+quote(auth_code))
    except Exception as e:
        return Response('MyCouch mobile Plex sign-in failed: '+str(e),status=400,mimetype='text/plain')


@app.get('/plex/mobile/finalize')
def plex_mobile_finalize():
    code=(request.args.get('code') or '').strip()
    now=int(time.time())
    c=config()
    row=c.execute('select profile_json,expires_at from mobile_auth_codes where code=?',(code,)).fetchone()
    if not row or int(row['expires_at']) < now:
        if row: c.execute('delete from mobile_auth_codes where code=?',(code,)); c.commit()
        c.close()
        flash('Mobile Plex sign-in expired. Please try again.','danger')
        return redirect(url_for('dashboard'))
    c.execute('delete from mobile_auth_codes where code=?',(code,))
    c.commit(); c.close()
    profile=json.loads(row['profile_json'])
    session['plex_server_access']=profile.pop('_server_access','')
    user_token=profile.pop('_plex_token','')
    session['plex_user']=profile
    _save_plex_user_token(profile,user_token)
    session.pop('plex_pin_id',None)
    security_log('plex_login','Authorized Plex server user')
    flash('Signed in with Plex.','success')
    return redirect(url_for('my_history'))


@app.get('/plex/callback')
def plex_callback():
    try:
        pin_id=int(request.args.get('pin_id') or 0)
        if not pin_id or pin_id!=int(session.get('plex_pin_id') or 0): raise RuntimeError('Plex sign-in session did not match')
        headers=_plex_auth_headers()
        r=requests.get(f'https://plex.tv/api/v2/pins/{pin_id}',headers=headers,timeout=15); r.raise_for_status()
        token=(r.json() or {}).get('authToken')
        if not token: raise RuntimeError('Plex sign-in was not completed')
        uh=dict(headers); uh['X-Plex-Token']=token
        u=requests.get('https://plex.tv/api/v2/user',headers=uh,timeout=15); u.raise_for_status(); profile=u.json() or {}
        allowed,reason=_plex_account_has_server_access(token)
        if not allowed:
            security_log('plex_denied',reason)
            raise RuntimeError(reason)
        # Keep only non-secret identity details in the signed browser session. The Plex token is discarded here.
        session['plex_user']={'id':profile.get('id'),'uuid':profile.get('uuid'),'username':profile.get('username') or '',
                              'title':profile.get('title') or profile.get('friendlyName') or '',
                              'email':profile.get('email') or '', 'thumb':profile.get('thumb') or ''}
        _save_plex_user_token(session['plex_user'],token)
        session['plex_server_access']=setting('plex_machine_id','').strip()
        session.pop('plex_pin_id',None)
        security_log('plex_login','Authorized Plex server user')
        flash('Signed in with Plex.','success')
        return redirect(url_for('dashboard'))
    except Exception as e:
        session.pop('plex_pin_id',None)
        flash('Plex sign-in failed: '+str(e),'danger')
        return redirect(url_for('dashboard'))

@app.post('/plex/logout')
def plex_logout():
    security_log('plex_logout','Plex session ended'); _forget_plex_user_token(); session.pop('plex_user',None); session.pop('plex_server_access',None); session.pop('plex_pin_id',None)
    flash('Plex account signed out.','success')
    return redirect(url_for('dashboard'))

def _personal_history_user(profile):
    candidates=[]
    for key in ('title','username','email'):
        v=(profile.get(key) or '').strip()
        if v: candidates.append(v)
    if not candidates: return None
    c=config()
    for candidate in candidates:
        r=c.execute('select user,count(*) n from tautulli_history where lower(user)=lower(?) group by user order by n desc limit 1',(candidate,)).fetchone()
        if r: c.close(); return r['user']
    c.close(); return None

def _personal_stats(user):
    c=config()
    total=c.execute('select count(*) plays,coalesce(sum(duration),0) duration,min(watched_at) first_play,max(watched_at) last_play from tautulli_history where user=?',(user,)).fetchone()
    by_kind={r['kind']:r['n'] for r in c.execute('select kind,count(*) n from tautulli_history where user=? group by kind',(user,))}
    recent=[dict(r) for r in c.execute('select kind,item_id,watched_at,duration,transcode_decision from tautulli_history where user=? order by watched_at desc limit 50',(user,))]
    top=[dict(r) for r in c.execute('select kind,item_id,count(*) plays,coalesce(sum(duration),0) duration,max(watched_at) last_watched from tautulli_history where user=? group by kind,item_id order by plays desc,last_watched desc limit 20',(user,))]
    c.close()
    cc=cache_conn() if cache_ready() else None
    def label(r):
        if not cc: return None,None
        table,idcol=('movies','metadata_id') if r['kind']=='movie' else ('shows','show_id')
        x=cc.execute(f'select title,year from {table} where {idcol}=? limit 1',(r['item_id'],)).fetchone()
        return (x['title'],x['year']) if x else (None,None)
    for r in recent+top:
        r['title'],r['year']=label(r); r['plex_url']=_plex_web_link(r['item_id']) if r.get('title') else None
    if cc: cc.close()
    return {'plays':total['plays'] or 0,'hours':round((total['duration'] or 0)/3600,1),'first_play':total['first_play'],'last_play':total['last_play'],
            'movies':by_kind.get('movie',0),'episodes':by_kind.get('tv',0),'recent':recent,'top':top}

@app.get('/my-history')
def my_history():
    profile=plex_user()
    if not profile: return redirect(url_for('plex_signin'))
    history_user=_personal_history_user(profile)
    stats=_personal_stats(history_user) if history_user else None
    return render_template('my_history.html',profile=profile,history_user=history_user,stats=stats)

def arr_request(kind, endpoint):
    base=setting(kind+'_url', 'http://localhost:7878' if kind=='radarr' else 'http://localhost:7879').rstrip('/')
    key=setting(kind+'_api_key','')
    if not key: raise RuntimeError(kind.title()+' API key is not configured')
    req=urllib.request.Request(base+'/api/v3/'+endpoint.lstrip('/'),headers={'X-Api-Key':key,'Accept':'application/json'})
    # Large Sonarr libraries can take tens of seconds to serialize /api/v3/series.
    timeout = 120 if kind == 'sonarr' else 60
    with urllib.request.urlopen(req,timeout=timeout) as r:
        return json.loads(r.read().decode('utf-8'))


def tautulli_request(cmd, **params):
    base=setting('tautulli_url','http://localhost:8181').rstrip('/')
    key=setting('tautulli_api_key','')
    if not key: raise RuntimeError('Tautulli API key is not configured')
    query={'apikey':key,'cmd':cmd}; query.update(params)
    url=base+'/api/v2?'+urlencode(query)
    req=urllib.request.Request(url,headers={'Accept':'application/json'})
    with urllib.request.urlopen(req,timeout=120) as r:
        payload=json.loads(r.read().decode('utf-8'))
    response=payload.get('response',{})
    if response.get('result') not in ('success',None): raise RuntimeError(response.get('message') or 'Tautulli API error')
    return response.get('data')

def tautulli_activity(kind):
    c=config(); rows={r['item_id']:dict(r) for r in c.execute('select * from tautulli_activity where kind=?',(kind,))}; c.close(); return rows

def set_tautulli_status(**kw):
    TAUTULLI_STATUS.update(kw)
    if TAUTULLI_STATUS.get('started_at'): TAUTULLI_STATUS['elapsed']=round(time.time()-TAUTULLI_STATUS['started_at'],1)

def _history_event(h):
    mt=(h.get('media_type') or '').lower()
    if mt=='movie': kind='movie'; rid=h.get('rating_key')
    elif mt=='episode': kind='tv'; rid=h.get('grandparent_rating_key')
    else: return None
    try: item_id=int(rid)
    except (TypeError,ValueError): return None
    try: ts=int(h.get('date') or h.get('started') or 0)
    except (TypeError,ValueError): ts=0
    user=h.get('user') or h.get('friendly_name') or ''
    try: duration=int(float(h.get('play_duration') or h.get('duration') or 0))
    except (TypeError,ValueError): duration=0
    raw_id=h.get('row_id') or h.get('history_id') or h.get('id')
    key=str(raw_id) if raw_id is not None else '|'.join(map(str,(kind,item_id,ts,user,h.get('session_key') or '',h.get('reference_id') or '')))
    title=(h.get('grandparent_title') or h.get('grandparentTitle')) if mt=='episode' else (h.get('title') or h.get('full_title'))
    year=(h.get('grandparent_year') or h.get('year')) if mt=='episode' else h.get('year')
    try: year=int(year) if year not in (None,'') else None
    except (TypeError,ValueError): year=None
    return key,kind,item_id,ts,user,duration,mt,(h.get('transcode_decision') or ''),title,year

def rebuild_tautulli_activity(c):
    c.execute('delete from tautulli_activity')
    rows=c.execute('select kind,item_id,count(*) plays,max(watched_at) last_watched from tautulli_history group by kind,item_id').fetchall()
    for r in rows:
        users=[x['user'] for x in c.execute("select distinct user from tautulli_history where kind=? and item_id=? and user<>'' order by user",(r['kind'],r['item_id']))]
        last=c.execute('select user from tautulli_history where kind=? and item_id=? order by watched_at desc limit 1',(r['kind'],r['item_id'])).fetchone()
        c.execute('insert into tautulli_activity(kind,item_id,plays,last_watched,last_user,users_json) values(?,?,?,?,?,?)',(r['kind'],r['item_id'],r['plays'],r['last_watched'],last['user'] if last else '',json.dumps(users)))

def sync_tautulli(full=False):
    started=time.time(); mode='Full rescan' if full else 'Incremental update'
    set_tautulli_status(running=True,complete=False,error=None,stage=mode,percent=2,current=0,total=0,message='Requesting play history from Tautulli…',started_at=started)
    try:
        c=config(); existing=c.execute('select count(*) n from tautulli_history').fetchone()['n']
        if not full and existing==0:
            c.close(); raise RuntimeError('v2.7 needs one Full Rescan to seed detailed Tautulli history. After that, Update Now is incremental.')
        if full:
            c.execute('delete from tautulli_history'); c.commit(); newest_seen=0; start=0; total=0
            while True:
                page=tautulli_request('get_history',start=start,length=5000)
                if not isinstance(page,dict): raise RuntimeError('Unexpected Tautulli history response')
                if start==0: total=int(page.get('recordsTotal') or page.get('recordsFiltered') or 0)
                batch=list(page.get('data') or [])
                if not batch: break
                for h in batch:
                    ev=_history_event(h)
                    if not ev: continue
                    c.execute('insert or ignore into tautulli_history(event_key,kind,item_id,watched_at,user,duration,media_type,transcode_decision) values(?,?,?,?,?,?,?,?)',ev[:8])
                    if ev[8]:
                        c.execute('insert into tautulli_media_identity(kind,item_id,title,year,updated_at) values(?,?,?,?,current_timestamp) on conflict(kind,item_id) do update set title=excluded.title,year=coalesce(excluded.year,tautulli_media_identity.year),updated_at=current_timestamp',(ev[1],ev[2],ev[8],ev[9]))
                    newest_seen=max(newest_seen,ev[3])
                c.commit(); start+=len(batch)
                set_tautulli_status(stage='Loading history',percent=5+int(70*start/max(total,1)),current=start,total=total,message=f'Loaded {start:,} / {total:,} history records')
                if start>=total: break
            set_setting('tautulli_cursor_ts',str(newest_seen)); loaded=start
        else:
            cursor=int(setting('tautulli_cursor_ts','0') or 0); loaded=0; start=0; newest_seen=cursor; stop=False
            while not stop:
                page=tautulli_request('get_history',start=start,length=1000); batch=list((page or {}).get('data') or [])
                if not batch: break
                for h in batch:
                    ev=_history_event(h)
                    if not ev: continue
                    if ev[3] <= cursor: stop=True; continue
                    c.execute('insert or ignore into tautulli_history(event_key,kind,item_id,watched_at,user,duration,media_type,transcode_decision) values(?,?,?,?,?,?,?,?)',ev[:8])
                    if ev[8]:
                        c.execute('insert into tautulli_media_identity(kind,item_id,title,year,updated_at) values(?,?,?,?,current_timestamp) on conflict(kind,item_id) do update set title=excluded.title,year=coalesce(excluded.year,tautulli_media_identity.year),updated_at=current_timestamp',(ev[1],ev[2],ev[8],ev[9]))
                    newest_seen=max(newest_seen,ev[3]); loaded+=1
                c.commit(); start+=len(batch)
                set_tautulli_status(stage='Loading new history',percent=min(75,10+start//10),current=loaded,total=max(loaded,1),message=f'Found {loaded:,} new history records')
                if stop or len(batch)<1000: break
            set_setting('tautulli_cursor_ts',str(newest_seen))
        set_tautulli_status(stage='Updating activity',percent=82,current=0,total=0,message='Updating title activity and dashboard statistics…')
        rebuild_tautulli_activity(c); c.commit(); c.close()
        set_setting('tautulli_last_sync',datetime.now().strftime('%Y-%m-%d %H:%M:%S')); set_setting('tautulli_authoritative','1')
        msg=(f'Full history cache rebuilt from {loaded:,} Tautulli records' if full else f'Incremental update complete · {loaded:,} new history records')
        set_tautulli_status(running=False,complete=True,stage='Complete',percent=100,current=loaded,total=loaded,message=msg,elapsed=round(time.time()-started,1))
    except Exception as e:
        set_tautulli_status(running=False,complete=False,stage='Failed',error=str(e),message=str(e),elapsed=round(time.time()-started,1))

def tautulli_worker(full=False):
    if not TAUTULLI_LOCK.acquire(blocking=False): return
    try: sync_tautulli(full=full)
    finally: TAUTULLI_LOCK.release()

def tautulli_dashboard_stats(days=30):
    c=config(); cutoff=0 if int(days)==0 else int(time.time()-int(days)*86400)
    total=c.execute("select count(*) n,coalesce(sum(duration),0) d,count(distinct nullif(user,'')) users,count(case when kind='movie' then 1 end) movies,count(case when kind='tv' then 1 end) tvplays from tautulli_history where watched_at>=?",(cutoff,)).fetchone()
    users,movies,tvplays=total['users'],total['movies'],total['tvplays']
    pm=[dict(r) for r in c.execute("select item_id,count(*) plays,count(distinct user) viewers,coalesce(sum(duration),0) duration,max(watched_at) last_watched from tautulli_history where watched_at>=? and kind='movie' group by item_id order by viewers desc,plays desc limit 10",(cutoff,))]
    pt=[dict(r) for r in c.execute("select item_id,count(*) plays,count(distinct user) viewers,coalesce(sum(duration),0) duration,max(watched_at) last_watched from tautulli_history where watched_at>=? and kind='tv' group by item_id order by viewers desc,plays desc limit 10",(cutoff,))]
    identities={(r['kind'],r['item_id']):dict(r) for r in c.execute('select kind,item_id,title,year,current_item_id from tautulli_media_identity')}
    c.close()

    # Dashboard resolution is deliberately local-only: never call Plex/Tautulli over HTTP here.
    # Use the same resolver as Recently Watched so every historical ratingKey follows
    # one path to the current Plex item.
    if cache_ready():
        cc=cache_conn()
        try:
            for kind,rows in (('movie',pm),('tv',pt)):
                for r in rows:
                    ident=identities.get((kind,r['item_id']))
                    item=_resolve_tautulli_item(kind,r['item_id'],cc=cc,identities=identities,local_only=True)
                    if item:
                        r['title'],r['year'],r['current_item_id']=item['title'],item['year'],item['current_id']
                        if item['current_id'] != r['item_id']:
                            r['relinked']=True
                    elif ident and ident.get('title'):
                        r['title'],r['year']=ident['title'],ident.get('year'); r['removed']=True
                    else:
                        r['title']='No longer in library'; r['year']=None; r['removed']=True
        finally:
            cc.close()
    return {'days':days,'plays':total['n'],'hours':round((total['d'] or 0)/3600,1),'users':users,'movies':movies,'episodes':tvplays,'popular_movies':pm,'popular_tv':pt}

def _scheduler_loop():
    last_minute=''
    while True:
        try:
            if setting('tautulli_auto_enabled','0')=='1' and setting('tautulli_api_key') and not TAUTULLI_STATUS.get('running'):
                now=datetime.now(); freq=setting('tautulli_auto_frequency','daily'); hhmm=setting('tautulli_auto_time','01:00'); stamp=now.strftime('%Y-%m-%d %H:%M'); due=False
                if freq=='daily': due=now.strftime('%H:%M')==hhmm
                elif freq=='weekly': due=now.strftime('%a').lower()[:3]==setting('tautulli_auto_day','mon') and now.strftime('%H:%M')==hhmm
                elif freq in ('6h','12h'):
                    hours=int(freq[:-1]); due=now.minute==0 and now.hour%hours==0
                if due and stamp!=last_minute:
                    last_minute=stamp; threading.Thread(target=tautulli_worker,kwargs={'full':False},daemon=True).start()
            if setting('plex_auto_enabled','0')=='1' and not BUILD_STATUS.get('running'):
                now=datetime.now(); freq=setting('plex_auto_frequency','daily'); hhmm=setting('plex_auto_time','03:00'); stamp=now.strftime('%Y-%m-%d %H:%M'); due=False
                if freq=='daily': due=now.strftime('%H:%M')==hhmm
                elif freq=='6h': due=now.minute==0 and now.hour%6==0
                elif freq=='12h': due=now.minute==0 and now.hour%12==0
                if due and setting('plex_last_schedule_stamp','')!=stamp:
                    set_setting('plex_last_schedule_stamp', stamp)
                    threading.Thread(
                        target=scheduled_plex_refresh_worker,
                        daemon=True
                    ).start()
        except Exception: pass
        time.sleep(30)

threading.Thread(target=_scheduler_loop,daemon=True).start()


def _plex_token():
    """Return the saved Plex token, or safely discover the local server token.

    Older installs can have a persisted machineIdentifier but no plex_token row.
    On Windows Plex Media Server keeps its own token in Preferences.xml, so use
    that as a local-only fallback rather than exposing it to the browser.
    """
    token=setting('plex_token','').strip()
    if token: return token
    try:
        local=os.environ.get('LOCALAPPDATA','')
        pref=os.path.join(local,'Plex Media Server','Preferences.xml') if local else ''
        if pref and os.path.exists(pref):
            root=ET.parse(pref).getroot()
            token=(root.attrib.get('PlexOnlineToken') or '').strip()
            if token:
                # Persist it so every Plex feature uses the same local setting next time.
                set_setting('plex_token',token)
                print('[plex] recovered local Plex token from Preferences.xml', flush=True)
                return token
    except Exception as e:
        print(f'[plex] could not recover local Plex token: {type(e).__name__}: {e}', flush=True)
    return ''

def _plex_web_link(item_id):
    machine=setting('plex_machine_id','').strip()
    if not machine: return None
    key=urllib.parse.quote('/library/metadata/'+str(item_id),safe='')
    return f"https://app.plex.tv/desktop/#!/server/{machine}/details?key={key}"

def _plex_poster(item_id):
    """Resolve and proxy Plex artwork without exposing the Plex token to the browser.

    Plex servers can return either JSON or XML for metadata, so support both.
    We also fall back to Plex's direct item-thumb endpoint. Failures are logged
    with enough detail to diagnose them without ever printing the token.
    """
    base=setting('plex_url','http://localhost:32400').rstrip('/'); token=_plex_token()
    if not token:
        print(f'[poster] item {item_id}: no Plex token configured', flush=True)
        return None
    headers={'X-Plex-Token':token,'Accept':'application/json'}
    thumb=None
    try:
        meta=requests.get(f'{base}/library/metadata/{int(item_id)}',headers=headers,timeout=20)
        if meta.ok:
            try:
                data=meta.json()
                items=((data.get('MediaContainer') or {}).get('Metadata') or [])
                if items: thumb=(items[0].get('thumb') or '').strip()
            except (ValueError, TypeError, AttributeError):
                # Some Plex versions ignore Accept: application/json and return XML.
                try:
                    root=ET.fromstring(meta.content)
                    node=root.find('.//Video') or root.find('.//Directory')
                    if node is not None: thumb=(node.attrib.get('thumb') or '').strip()
                except ET.ParseError:
                    pass
        else:
            print(f'[poster] item {item_id}: metadata HTTP {meta.status_code}', flush=True)

        candidates=[]
        if thumb:
            candidates.append(thumb if thumb.startswith(('http://','https://')) else base+'/'+thumb.lstrip('/'))
        # Safe fallback used by Plex for metadata items even when metadata parsing fails.
        candidates.append(f'{base}/library/metadata/{int(item_id)}/thumb')

        seen=set()
        for art_url in candidates:
            if art_url in seen: continue
            seen.add(art_url)
            art=requests.get(art_url,headers={'X-Plex-Token':token,'Accept':'image/*'},timeout=20,allow_redirects=True)
            ctype=(art.headers.get('Content-Type') or '').split(';',1)[0].lower()
            if art.ok and art.content and ctype.startswith('image/'):
                return (art.content,ctype)
            print(f'[poster] item {item_id}: artwork HTTP {art.status_code}, content-type={ctype or "unknown"}', flush=True)
    except requests.RequestException as e:
        print(f'[poster] item {item_id}: Plex request failed: {type(e).__name__}: {e}', flush=True)
    except Exception as e:
        print(f'[poster] item {item_id}: unexpected error: {type(e).__name__}: {e}', flush=True)
    return None

def discord_webhook_send(content=None, embed=None, webhook_url=None):
    url=(webhook_url or setting('discord_webhook_url','')).strip()
    if not url: raise RuntimeError('Discord webhook URL is not configured')
    payload={'allowed_mentions':{'parse':[]}}; item_id=None
    if content: payload['content']=str(content)[:1900]
    if embed:
        e=dict(embed); item_id=e.pop('_plex_item_id',None)
        if e.get('title'): e['title']=str(e['title'])[:256]
        if e.get('description'): e['description']=str(e['description'])[:4096]
        e['fields']=[{'name':str(x.get('name',''))[:256],'value':str(x.get('value',''))[:1024],'inline':bool(x.get('inline',True))} for x in (e.get('fields') or [])][:25]
        if item_id:
            link=_plex_web_link(item_id)
            if link: e['url']=link
        payload['embeds']=[e]
    poster=_plex_poster(item_id) if item_id else None
    if poster:
        payload['embeds'][0]['thumbnail']={'url':'attachment://poster.jpg'}
        files={'files[0]':('poster.jpg',poster[0],poster[1])}
        r=requests.post(url,data={'payload_json':json.dumps(payload)},files=files,timeout=30)
    else:
        r=requests.post(url,json=payload,timeout=30)
    if r.status_code not in (200,204): raise RuntimeError(f'Discord returned HTTP {r.status_code}')

def _discord_embed(title, description='', fields=None, footer='MyCouch', colour=5793266):
    e={'title':title,'description':description,'color':colour,'fields':fields or [],'footer':{'text':footer}}
    return e

def _title_for(kind,item_id):
    if not cache_ready(): return None
    c=cache_conn()
    try:
        if kind=='movie': r=c.execute('select title,year,size_gb from movies where metadata_id=? order by size_gb desc limit 1',(item_id,)).fetchone()
        else: r=c.execute('select title,year,size_gb from shows where show_id=? limit 1',(item_id,)).fetchone()
        return dict(r) if r else None
    finally: c.close()

def _discord_recent(category,item_key,cooldown_days):
    c=config(); cutoff=int(time.time()-cooldown_days*86400)
    r=c.execute('select 1 from discord_posts where category=? and item_key=? and posted_at>=? limit 1',(category,item_key,cutoff)).fetchone(); c.close()
    return bool(r)

def _record_discord(category,item_key,message):
    c=config(); c.execute('insert into discord_posts(category,item_key,message,posted_at) values(?,?,?,?)',(category,item_key,message,int(time.time()))); c.commit(); c.close()

def _plex_ratings(kind, ids):
    """Best-effort rating lookup from the selected Plex DB without changing the cache schema."""
    ids=[int(x) for x in ids if x is not None]
    if not ids: return {}
    try:
        db=get_db_path()
        c=sqlite3.connect(db); c.row_factory=sqlite3.Row
        cols={r['name'] for r in c.execute('pragma table_info(metadata_items)')}
        rating_cols=[x for x in ('rating','audience_rating','user_rating') if x in cols]
        if not rating_cols: c.close(); return {}
        ph=','.join('?' for _ in ids)
        rows=c.execute(f"select id,{','.join(rating_cols)} from metadata_items where id in ({ph})",ids).fetchall(); c.close()
        out={}
        for r in rows:
            vals=[]
            for col in rating_cols:
                try:
                    v=float(r[col]) if r[col] is not None else None
                    if v is not None and v>0: vals.append(v)
                except (TypeError,ValueError): pass
            if vals: out[int(r['id'])]=max(vals)
        return out
    except Exception:
        return {}

def _recommendation_candidates(kind, days=30):
    """Return ranked recommendation candidates using rating + discovery + activity signals."""
    if not cache_ready() or setting('tautulli_authoritative','0')!='1': return []
    rows=movies() if kind=='movie' else shows()
    # Collapse movie versions so one title does not get multiple chances.
    if kind=='movie':
        unique={}
        for r in rows:
            key=(r.get('title'),r.get('year'))
            if key not in unique or (r.get('size_gb') or 0)>(unique[key].get('size_gb') or 0): unique[key]=r
        rows=list(unique.values())
    ratings=_plex_ratings(kind,[r['metadata_id'] if kind=='movie' else r['show_id'] for r in rows])
    now=int(time.time()); recent_cut=now-days*86400; ranked=[]
    for r in rows:
        if r.get('protected'): continue
        item_id=int(r['metadata_id'] if kind=='movie' else r['show_id'])
        a=r.get('tautulli') or {}; plays=int(a.get('plays') or 0);
        try: viewers=len(json.loads(a.get('users_json') or '[]'))
        except Exception: viewers=0
        last=int(a.get('last_watched') or 0)
        rating=ratings.get(item_id)
        # High ratings lead; zero/low discovery gets a boost; some recent popularity can also qualify.
        score=(rating or 0)*10
        if viewers==0: score+=28
        elif viewers<=3: score+=15
        if plays==0: score+=10
        if last>=recent_cut: score+=min(18,viewers*2+min(plays,10))
        age=float(r.get('age') or 0)
        if age>=0.25: score+=4
        # If no rating exists, require a useful discovery/popularity signal rather than pure randomness.
        if rating is None and viewers==0 and plays==0: score-=12
        ranked.append((score,r,rating,viewers,plays,last))
    ranked.sort(key=lambda x:x[0],reverse=True)
    return ranked[:80]

def _recommendation_pick(kind, days=30, force=False):
    category='movie_recommendation' if kind=='movie' else 'tv_recommendation'
    cooldown=int(setting('discord_cooldown_days','90') or 90)
    pool=_recommendation_candidates(kind,days)
    eligible=[]
    for x in pool:
        r=x[1]; item_id=str(r['metadata_id'] if kind=='movie' else r['show_id'])
        if force or not _discord_recent(category,item_id,cooldown): eligible.append(x)
    if not eligible: return None
    # Choose among the strongest few to keep recommendations varied while still useful.
    top=eligible[:min(12,len(eligible))]
    idx=int(time.time()//86400)%len(top); score,r,rating,viewers,plays,last=top[idx]
    item_id=str(r['metadata_id'] if kind=='movie' else r['show_id'])
    label=r['title']+(f' ({r["year"]})' if r.get('year') else '')
    if viewers==0 and rating and rating>=7: reason='Highly rated and still undiscovered across your Plex users.'
    elif viewers==0: reason='An unwatched title waiting to be discovered.'
    elif viewers<=3 and rating and rating>=7: reason='Highly rated, but only a few people have discovered it so far.'
    elif last and last>=int(time.time()-days*86400): reason='A strong pick that has been getting attention recently.'
    else: reason='A worthwhile library pick based on rating and viewing activity.'
    fields=[]
    if rating: fields.append({'name':'Rating','value':f'{rating:.1f}/10','inline':True})
    fields.extend([{'name':'Viewers','value':f'{viewers:,}','inline':True},{'name':'Plays' if kind=='movie' else 'Episode Plays','value':f'{plays:,}','inline':True}])
    if kind=='tv': fields.append({'name':'Episodes','value':f'{int(r.get("episodes") or 0):,}','inline':True})
    else:
        mins=round((r.get('duration') or 0)/60000) if r.get('duration') else 0
        if mins: fields.append({'name':'Runtime','value':f'{mins} min','inline':True})
    title=('Movie Recommendation: ' if kind=='movie' else 'TV Recommendation: ')+label
    e=_discord_embed(title,reason,fields,'MyCouch • Recommendation'); e['_plex_item_id']=item_id
    return (category,item_id,e)

def discord_stat_candidates(days=30):
    if setting('tautulli_authoritative','0')!='1': return []
    enabled=set(x for x in setting('discord_categories','popular_movie,popular_tv,viewing_hours,storage_hog,forgotten,movie_recommendation,tv_recommendation').split(',') if x)
    stats=tautulli_dashboard_stats(days); out=[]
    if 'movie_recommendation' in enabled:
        x=_recommendation_pick('movie',days);
        if x: out.append(x)
    if 'tv_recommendation' in enabled:
        x=_recommendation_pick('tv',days);
        if x: out.append(x)
    footer=f'MyCouch • Last {days} days'
    if 'viewing_hours' in enabled:
        e=_discord_embed('Plex viewing activity',f'Viewing activity across the library over the last {days} days.',[
            {'name':'Viewing Hours','value':f'{stats["hours"]:,.1f}','inline':True},
            {'name':'Plays','value':f'{stats["plays"]:,}','inline':True},
            {'name':'Active Users','value':f'{stats["users"]:,}','inline':True},
            {'name':'Movie Plays','value':f'{stats["movies"]:,}','inline':True},
            {'name':'TV Plays','value':f'{stats["episodes"]:,}','inline':True}],footer)
        out.append(('viewing_hours',f'period-{days}',e))
    if 'popular_movie' in enabled and stats['popular_movies']:
        r=stats['popular_movies'][0]; label=r['title']+(f' ({r["year"]})' if r.get('year') else '')
        e=_discord_embed(f'Popular Movie: {label}',f'One of the most watched movies on Plex over the last {days} days.',[
            {'name':'Viewers','value':f'{r["viewers"]:,}','inline':True},
            {'name':'Plays','value':f'{r["plays"]:,}','inline':True},
            {'name':'Watch Time','value':f'{(r["duration"] or 0)/3600:,.1f} hours','inline':True}],footer); e['_plex_item_id']=str(r['item_id'])
        out.append(('popular_movie',str(r['item_id']),e))
    if 'popular_tv' in enabled and stats['popular_tv']:
        r=stats['popular_tv'][0]; label=r['title']+(f' ({r["year"]})' if r.get('year') else '')
        e=_discord_embed(f'Popular TV: {label}',f'One of the most watched shows on Plex over the last {days} days.',[
            {'name':'Viewers','value':f'{r["viewers"]:,}','inline':True},
            {'name':'Episode Plays','value':f'{r["plays"]:,}','inline':True},
            {'name':'Watch Time','value':f'{(r["duration"] or 0)/3600:,.1f} hours','inline':True}],footer); e['_plex_item_id']=str(r['item_id'])
        out.append(('popular_tv',str(r['item_id']),e))
    if cache_ready() and 'storage_hog' in enabled:
        c=cache_conn(); m=c.execute('select metadata_id item_id,title,size_gb from movies order by size_gb desc limit 1').fetchone(); sh=c.execute('select show_id item_id,title,size_gb from shows order by size_gb desc limit 1').fetchone(); c.close()
        candidates=[dict(x) for x in (m,sh) if x]
        if candidates:
            r=max(candidates,key=lambda x:x['size_gb'] or 0)
            e=_discord_embed(f'Library Storage Hog: {r["title"]}','This title currently takes up the most space in the Plex library.',[{'name':'Storage','value':f'{r["size_gb"]:,.1f} GB','inline':True}],'MyCouch • Library stat')
            out.append(('storage_hog',str(r['item_id']),e))
    if cache_ready() and 'forgotten' in enabled:
        cutoff=int(time.time()-730*86400); shows_now=shows(); old=[x for x in shows_now if not x.get('protected') and x['size_gb']>=20 and (not x.get('tautulli') or not x['tautulli'].get('last_watched') or x['tautulli']['last_watched']<cutoff)]
        if old:
            r=max(old,key=lambda x:x['size_gb'])
            e=_discord_embed(f'Forgotten Show: {r["title"]}','This sizeable show has had no activity in at least two years.',[{'name':'Storage','value':f'{r["size_gb"]:,.1f} GB','inline':True},{'name':'Activity','value':'None in 2+ years','inline':True}],'MyCouch • Library archaeology')
            out.append(('forgotten',str(r['show_id']),e))
    return out

def send_random_discord_stat(force=False):
    days=int(setting('discord_stats_days','30') or 30); cooldown=int(setting('discord_cooldown_days','90') or 90)
    candidates=discord_stat_candidates(days)
    available=[x for x in candidates if force or not _discord_recent(x[0],x[1],cooldown)]
    if not available and candidates: available=candidates if force else []
    if not available: raise RuntimeError('No eligible Discord stat is available with the current categories/cooldown')
    # Rotate deterministically through eligible categories; avoids repeated random picks after restarts.
    c=config(); last=c.execute('select category from discord_posts order by id desc limit 1').fetchone(); c.close()
    pick=available[0]
    if last:
        for x in available:
            if x[0]!=last['category']: pick=x; break
    route_url=None
    if pick[0]=='movie_recommendation': route_url=setting('discord_movie_webhook_url','').strip() or None
    elif pick[0]=='tv_recommendation': route_url=setting('discord_tv_webhook_url','').strip() or None
    discord_webhook_send(embed=pick[2],webhook_url=route_url); _record_discord(pick[0],pick[1],json.dumps(pick[2])); set_setting('discord_last_post',datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
    return pick

def _discord_bot_worker():
    """Run the optional Discord slash-command bot in its own thread/event loop."""
    token=setting('discord_bot_token','').strip()
    if setting('discord_bot_enabled','0')!='1' or not token:
        return
    try:
        import asyncio
        import discord
        from discord import app_commands
        guild_id=setting('discord_bot_guild_id','').strip()
        target_guild=discord.Object(id=int(guild_id)) if guild_id else None
        DISCORD_BOT_STATUS.update(running=True,connected=False,user='',error='',commands_synced=False,sync_count=0,guild_id=guild_id)
        intents=discord.Intents.none()
        client=discord.Client(intents=intents)
        tree=app_commands.CommandTree(client)

        # Register directly as a guild command when a Guild ID is configured.
        # This avoids relying on copying a global command into the guild at startup.
        command_kwargs={'name':'search','description':'Search the MyCouch movie library'}
        if target_guild is not None:
            command_kwargs['guild']=target_guild

        @tree.command(**command_kwargs)
        @app_commands.describe(query='Describe the movie you want to find')
        async def library_search(interaction: discord.Interaction, query: str):
            ephemeral=setting('discord_bot_ephemeral','1')=='1'
            await interaction.response.defer(thinking=True,ephemeral=ephemeral)
            q=' '.join((query or '').split())[:500]
            if not q:
                await interaction.followup.send('Enter something to search for.',ephemeral=ephemeral)
                return
            try:
                results=await asyncio.to_thread(_lexical_smart_search,q,5)
                if not results:
                    await interaction.followup.send(f'No MyCouch matches for **{q}**.',ephemeral=ephemeral)
                    return
                embeds=[]; files=[]
                for i,r in enumerate(results):
                    label=r.get('title') or 'Untitled'
                    if r.get('year'): label+=f' ({r["year"]})'
                    summary=(r.get('summary') or 'No synopsis available.').strip()
                    if len(summary)>700: summary=summary[:697]+'…'
                    e=discord.Embed(title=label,url=r.get('plex_url') or None,description=summary,colour=discord.Colour(0x5865F2))
                    genres=r.get('genres_display') or ''
                    if genres: e.add_field(name='Genres',value=genres[:1024],inline=False)
                    e.add_field(name='Match',value=r.get('match_label') or 'Match',inline=True)
                    if r.get('size_gb') is not None: e.add_field(name='Storage',value=f'{float(r["size_gb"]):,.1f} GB',inline=True)
                    e.set_footer(text=f'MyCouch • Search result {i+1} of {len(results)}')
                    try:
                        poster=await asyncio.to_thread(_plex_poster,int(r['metadata_id']))
                        if poster:
                            fn=f'poster_{i}.jpg'
                            files.append(discord.File(io.BytesIO(poster[0]),filename=fn))
                            e.set_thumbnail(url=f'attachment://{fn}')
                    except Exception as ex:
                        print(f'[discord bot] poster failed for {r.get("metadata_id")}: {ex}',flush=True)
                    embeds.append(e)
                await interaction.followup.send(content=f'**MyCouch search:** {q}',embeds=embeds,files=files,ephemeral=ephemeral)
            except Exception as e:
                print(f'[discord bot] /search failed: {type(e).__name__}: {e}',flush=True)
                await interaction.followup.send('MyCouch could not complete that search.',ephemeral=ephemeral)

        synced_once=False
        @client.event
        async def on_ready():
            nonlocal synced_once
            DISCORD_BOT_STATUS.update(connected=True,user=str(client.user),error='')
            print(f'[discord bot] connected as {client.user} (application id {client.application_id})',flush=True)
            if synced_once:
                return
            synced_once=True
            try:
                if target_guild is not None:
                    print(f'[discord bot] registering commands for guild {guild_id}',flush=True)
                    synced=await tree.sync(guild=target_guild)
                    names=', '.join('/'+cmd.name for cmd in synced) or '(none)'
                    print(f'[discord bot] synced {len(synced)} guild command(s): {names}',flush=True)
                else:
                    print('[discord bot] no Guild ID configured; syncing globally',flush=True)
                    synced=await tree.sync()
                    names=', '.join('/'+cmd.name for cmd in synced) or '(none)'
                    print(f'[discord bot] synced {len(synced)} global command(s): {names}',flush=True)
                DISCORD_BOT_STATUS.update(commands_synced=True,sync_count=len(synced))
                if not any(cmd.name=='search' for cmd in synced):
                    DISCORD_BOT_STATUS['error']='Discord sync completed but /search was not returned by Discord.'
                    print('[discord bot] WARNING: Discord sync returned no /search command',flush=True)
            except Exception as e:
                DISCORD_BOT_STATUS.update(commands_synced=False,sync_count=0,error=f'Command sync failed: {type(e).__name__}: {e}')
                print(f'[discord bot] command sync failed: {type(e).__name__}: {e}',flush=True)

        client.run(token,log_handler=None)
    except Exception as e:
        DISCORD_BOT_STATUS.update(running=False,connected=False,error=str(e))
        print(f'[discord bot] stopped: {type(e).__name__}: {e}',flush=True)

def _discord_scheduler_loop():
    last_minute=''
    while True:
        try:
            if setting('discord_auto_enabled','0')=='1' and setting('discord_webhook_url'):
                now=datetime.now(); hhmm=setting('discord_post_time','19:00'); freq=setting('discord_frequency','weekly'); stamp=now.strftime('%Y-%m-%d %H:%M'); due=False
                if freq=='daily': due=now.strftime('%H:%M')==hhmm
                elif freq=='3xweek': due=now.weekday() in (0,2,4) and now.strftime('%H:%M')==hhmm
                elif freq=='weekly': due=now.weekday()==int(setting('discord_weekday','4') or 4) and now.strftime('%H:%M')==hhmm
                if due and stamp!=last_minute:
                    last_minute=stamp
                    try: send_random_discord_stat()
                    except Exception as e: set_setting('discord_last_error',str(e))
        except Exception: pass
        time.sleep(30)

threading.Thread(target=_discord_scheduler_loop,daemon=True).start()

def _backup_filename(path):
    base=os.path.splitext(os.path.basename(path))[0]
    return f"{base}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.db"

def sqlite_online_backup(src_path,dst_path):
    # SQLite's online backup API creates a consistent snapshot even while the app is running.
    src=sqlite3.connect(src_path,timeout=60)
    try:
        dst=sqlite3.connect(dst_path,timeout=60)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()

def prune_backups(folder,keep):
    keep=max(1,min(int(keep),365))
    for stem in ('auditor-','auditor-cache-'):
        files=sorted((x for x in os.listdir(folder) if x.startswith(stem) and x.endswith('.db')),reverse=True)
        for name in files[keep:]:
            try: os.remove(os.path.join(folder,name))
            except OSError: pass

def run_backup():
    if not BACKUP_LOCK.acquire(blocking=False): return False
    BACKUP_STATUS.update(running=True,error=None)
    try:
        folder=setting('backup_path','').strip()
        if not folder: raise RuntimeError('Backup destination is not configured')
        os.makedirs(folder,exist_ok=True)
        keep=int(setting('backup_keep','14') or 14)
        for src in (CONFIG_DB,CACHE_DB):
            if os.path.exists(src): sqlite_online_backup(src,os.path.join(folder,_backup_filename(src)))
        prune_backups(folder,keep)
        stamp=datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        set_setting('backup_last_success',stamp)
        BACKUP_STATUS.update(running=False,last_backup=stamp,error=None)
        return True
    except Exception as e:
        BACKUP_STATUS.update(running=False,error=str(e))
        return False
    finally:
        BACKUP_LOCK.release()

def backup_worker():
    run_backup()

def _backup_scheduler_loop():
    last_minute=''
    while True:
        try:
            if setting('backup_auto_enabled','0')=='1' and setting('backup_path') and not BACKUP_STATUS.get('running'):
                now=datetime.now(); hhmm=setting('backup_time','02:00'); stamp=now.strftime('%Y-%m-%d %H:%M')
                if now.strftime('%H:%M')==hhmm and stamp!=last_minute:
                    last_minute=stamp
                    threading.Thread(target=backup_worker,daemon=True).start()
        except Exception: pass
        time.sleep(30)

threading.Thread(target=_backup_scheduler_loop,daemon=True).start()

def normpath(p):
    if not p: return ''
    return os.path.normcase(os.path.normpath(p)).rstrip('\\/').lower()

def arr_matches(kind):
    c=config(); rows={r['item_id']:dict(r) for r in c.execute('select * from arr_matches where kind=?',(kind,))}; c.close(); return rows

def set_arr_status(**kw):
    ARR_STATUS.update(kw)
    if ARR_STATUS.get('started_at'):
        ARR_STATUS['elapsed']=round(time.time()-ARR_STATUS['started_at'],1)

def sync_arr_matches():
    """Read-only Arr sync. Matching is exact path based; no title guessing."""
    results={}
    c=config()
    started=time.time()
    set_arr_status(running=True,complete=False,error=None,stage='Loading Radarr',percent=3,current=0,total=0,message='Requesting movie library from Radarr…',started_at=started,radarr={},sonarr={})
    try:
        try:
            rad=arr_request('radarr','movie')
            set_arr_status(stage='Matching Radarr',percent=15,current=0,total=len(rad),message=f'Loaded {len(rad):,} Radarr movies…')
            bypath={normpath(x.get('path')):x for x in rad if x.get('path')}
            c.execute("delete from arr_matches where kind='movie'")
            movie_rows=qcache('select metadata_id,title,path from movies')
            unique={}
            for m in movie_rows: unique.setdefault(m['metadata_id'],m)
            total=len(unique); matched=0
            for i,m in enumerate(unique.values(),1):
                parent=normpath(os.path.dirname(m['path'] or '')); a=bypath.get(parent)
                if a:
                    c.execute('insert or replace into arr_matches(kind,item_id,arr_id,title_slug,arr_title,arr_path,matched_by) values(?,?,?,?,?,?,?)',('movie',m['metadata_id'],a.get('id'),a.get('titleSlug',''),a.get('title',''),a.get('path',''),'exact path')); matched+=1
                if i==1 or i%100==0 or i==total:
                    set_arr_status(stage='Matching Radarr',percent=15+int(20*i/max(total,1)),current=i,total=total,message=f'{matched:,} matched · {i:,} / {total:,} Plex movies checked')
            c.commit()
            results['radarr']={'ok':True,'items':len(rad),'plex_items':total,'matched':matched}
            ARR_STATUS['radarr']=results['radarr']
        except Exception as e:
            results['radarr']={'ok':False,'error':str(e)}; ARR_STATUS['radarr']=results['radarr']

        set_arr_status(stage='Loading Sonarr',percent=38,current=0,total=0,message='Requesting series library from Sonarr — your library may take ~20–30 seconds to respond…')
        try:
            son=arr_request('sonarr','series')
            # Exact normalized series path lookup. For each episode, walk its parent directories
            # rather than comparing it with every Sonarr series path.
            bypath={normpath(x.get('path')):x for x in son if x.get('path')}
            c.execute("delete from arr_matches where kind='tv'")
            show_rows=qcache('select show_id,title from shows'); total=len(show_rows); matched=0
            set_arr_status(stage='Matching Sonarr',percent=58,current=0,total=total,message=f'Loaded {len(son):,} Sonarr series · matching exact paths…')
            for i,sh in enumerate(show_rows,1):
                eps=qcache('select path from episodes where show_id=? and path is not null limit 5',(sh['show_id'],))
                a=None
                for e in eps:
                    cur=normpath(os.path.dirname(e['path'] or ''))
                    # Walk from episode folder toward the drive root looking for an exact Sonarr series path.
                    for _ in range(8):
                        if cur in bypath:
                            a=bypath[cur]; break
                        parent=normpath(os.path.dirname(cur))
                        if not parent or parent==cur: break
                        cur=parent
                    if a: break
                if a:
                    c.execute('insert or replace into arr_matches(kind,item_id,arr_id,title_slug,arr_title,arr_path,matched_by) values(?,?,?,?,?,?,?)',('tv',sh['show_id'],a.get('id'),a.get('titleSlug',''),a.get('title',''),a.get('path',''),'exact path')); matched+=1
                if i==1 or i%25==0 or i==total:
                    set_arr_status(stage='Matching Sonarr',percent=58+int(35*i/max(total,1)),current=i,total=total,message=f'{matched:,} matched · {i:,} / {total:,} Plex shows checked')
            c.commit()
            results['sonarr']={'ok':True,'items':len(son),'plex_items':total,'matched':matched}
            ARR_STATUS['sonarr']=results['sonarr']
        except Exception as e:
            results['sonarr']={'ok':False,'error':str(e)}; ARR_STATUS['sonarr']=results['sonarr']

        ok=all(results.get(k,{}).get('ok') for k in ('radarr','sonarr'))
        summary=[]
        for k in ('radarr','sonarr'):
            x=results.get(k,{})
            summary.append(f"{k.title()} {x.get('matched',0):,}/{x.get('plex_items',x.get('items',0)):,} Plex items matched" if x.get('ok') else f"{k.title()} failed: {x.get('error','unknown error')}")
        set_arr_status(running=False,complete=True,stage='Complete' if ok else 'Completed with warnings',percent=100,current=0,total=0,message=' · '.join(summary),elapsed=round(time.time()-started,1))
        return results
    except Exception as e:
        set_arr_status(running=False,complete=False,stage='Failed',error=str(e),message=str(e),elapsed=round(time.time()-started,1))
        raise
    finally:
        c.close()

def arr_sync_worker():
    if not ARR_LOCK.acquire(blocking=False): return
    try:
        sync_arr_matches()
    except Exception:
        pass
    finally:
        ARR_LOCK.release()

def _natural_key(value):
    # Use ASCII digits only. str.isdigit() is True for Unicode characters such
    # as superscript ², but int('²') is invalid and breaks SQLite collation.
    value = '' if value is None else str(value)
    return [int(x) if x and all('0' <= ch <= '9' for ch in x) else x.casefold()
            for x in re.split(r'([0-9]+)', value)]

def _natural_cmp(a,b):
    ka,kb=_natural_key(a),_natural_key(b)
    return (ka>kb)-(ka<kb)

def cache_conn():
    c=sqlite3.connect(CACHE_DB); c.row_factory=sqlite3.Row; c.create_collation('NATURAL',_natural_cmp); return c

def cache_ready():
    if not os.path.exists(CACHE_DB): return False
    try:
        c=cache_conn(); row=c.execute("select value from cache_meta where key='refreshed_at'").fetchone(); c.close(); return bool(row)
    except Exception: return False

def cache_meta():
    if not cache_ready(): return {}
    c=cache_conn(); d={r['key']:r['value'] for r in c.execute('select key,value from cache_meta')}; c.close(); return d

def age_years(ts): return round((datetime.now(timezone.utc).timestamp()-ts)/(365.25*86400),1) if ts else 0

def protected_set(kind):
    c=config(); s={r['title'] for r in c.execute('select title from protected where kind=?',(kind,))}; c.close(); return s

def review_ids(kind):
    c=config(); s={r['item_id'] for r in c.execute('select item_id from review where kind=?',(kind,))}; c.close(); return s

def resolution(h):
    h=int(h or 0); return '4K' if h>=2000 else '1080p' if h>=1000 else '720p' if h>=700 else 'SD'

MOVIE_SQL="""select ls.name library,mi.id metadata_id,mi.title,mi.year,mi.added_at,med.id media_id,med.width,med.height,med.video_codec codec,med.audio_codec,med.bitrate,med.duration,mp.size size_bytes,mp.file path,case when exists(select 1 from metadata_item_settings s where s.guid=mi.guid and coalesce(s.view_count,0)>0) then 1 else 0 end watched from metadata_items mi join library_sections ls on ls.id=mi.library_section_id join media_items med on med.metadata_item_id=mi.id and med.deleted_at is null join media_parts mp on mp.media_item_id=med.id and mp.deleted_at is null where mi.metadata_type=1 and mi.deleted_at is null"""
TV_SQL="""select ls.name library,sh.id show_id,sh.title,sh.year,sh.added_at,count(*) episodes,sum(case when med.height<700 then 1 else 0 end) sd,sum(case when med.height>=700 and med.height<1000 then 1 else 0 end) p720,sum(case when med.height>=1000 and med.height<2000 then 1 else 0 end) p1080,sum(case when med.video_codec='h264' then 1 else 0 end) h264,sum(case when med.video_codec='hevc' then 1 else 0 end) hevc,sum(case when med.video_codec='av1' then 1 else 0 end) av1,sum(mp.size) size_bytes,sum(med.duration) duration_ms,sum(case when exists(select 1 from metadata_item_settings s where s.guid=ep.guid and coalesce(s.view_count,0)>0) then 1 else 0 end) watched_episodes from metadata_items ep join metadata_items se on ep.parent_id=se.id join metadata_items sh on se.parent_id=sh.id join library_sections ls on ls.id=ep.library_section_id join media_items med on med.metadata_item_id=ep.id and med.deleted_at is null join media_parts mp on mp.media_item_id=med.id and mp.deleted_at is null where ep.metadata_type=4 and ep.deleted_at is null and med.height<2000 and ls.name<>'Sports' group by sh.id"""

def set_build_status(**kw):
    BUILD_STATUS.update(kw)
    if BUILD_STATUS.get('started_at'):
        BUILD_STATUS['elapsed']=round(time.time()-BUILD_STATUS['started_at'],1)

def cleanup_plex_snapshots(max_age_seconds=21600):
    """Remove Auditor-owned Plex snapshot files left behind by completed/crashed refreshes.

    Startup cleanup only removes files older than six hours so a snapshot that may still
    belong to another running Auditor process is left alone.
    """
    workdir=DATA_DIR
    now=time.time(); removed=0
    try:
        for name in os.listdir(workdir):
            if not name.startswith('plex-snapshot-'):
                continue
            if not (name.endswith('.db') or name.endswith('.db-wal') or name.endswith('.db-shm')):
                continue
            path=os.path.join(workdir,name)
            try:
                if now-os.path.getmtime(path) < max_age_seconds:
                    continue
                os.remove(path); removed+=1
            except OSError:
                pass
    except OSError:
        pass
    if removed:
        print(f'[snapshot] cleaned up {removed} stale Plex snapshot file(s)')
    return removed

def _remove_snapshot_family(snapshot):
    """Remove one temporary snapshot and its SQLite WAL/SHM sidecars."""
    for path in (snapshot, snapshot+'-wal', snapshot+'-shm'):
        try:
            if os.path.exists(path): os.remove(path)
        except OSError:
            pass

def refresh_cache():
    workdir = DATA_DIR
    build = CACHE_DB + '.building'
    snapshot = None
    started = time.time()

    set_build_status(
        running=True,
        complete=False,
        error=None,
        stage='Finding Plex backup',
        percent=2,
        current=0,
        total=0,
        message='Locating the newest valid Plex database...',
        started_at=started
    )

    try:
        # Select a validated backup, or use the manually configured DB.
        if os.environ.get('PLEX_BACKUP_DIR', '').strip():
            source = discover_plex_backup()
        else:
            source = get_db_path()

        fd, snapshot = tempfile.mkstemp(
            prefix='plex-snapshot-',
            suffix='.db',
            dir=workdir
        )
        os.close(fd)

        set_build_status(
            stage='Copying Plex database',
            percent=5,
            message='Creating a snapshot of the selected Plex database...'
        )

        # Create a consistent snapshot from a completed Plex backup.
        src_live = None
        snap = None
        try:
            src_live = sqlite3.connect(
                'file:' + source.replace('\\', '/') + '?mode=ro&immutable=1',
                uri=True,
                timeout=60
            )
            snap = sqlite3.connect(snapshot)
            src_live.backup(snap)
        finally:
            if snap is not None:
                snap.close()
            if src_live is not None:
                src_live.close()
        set_build_status(stage='Opening database',percent=8,message='Opening safe local Plex snapshot read-only…')
        src=sqlite3.connect('file:'+snapshot.replace('\\','/')+'?mode=ro',uri=True); src.row_factory=sqlite3.Row
        if os.path.exists(build): os.remove(build)
        dst=sqlite3.connect(build)
        dst.executescript("""
          create table cache_meta(key text primary key,value text);
          create table movies(library text,metadata_id integer,title text,year integer,added_at integer,media_id integer,width integer,height integer,codec text,audio_codec text,bitrate integer,duration integer,size_bytes integer,path text,watched integer,size_gb real,resolution text,age real,summary text,genres text,actors text,directors text,content_rating text,rating real);
          create table shows(library text,show_id integer primary key,title text,year integer,added_at integer,episodes integer,sd integer,p720 integer,p1080 integer,h264 integer,hevc integer,av1 integer,size_bytes integer,duration_ms integer,watched_episodes integer,size_gb real,hours real,gbph real,pct real,age real,summary text,genres text,actors text,directors text,content_rating text,rating real);
          create table episodes(show_id integer,season integer,episode integer,title text,height integer,codec text,audio_codec text,duration integer,size_bytes integer,path text,watched integer,size_gb real,resolution text);
        """)
        set_build_status(stage='Reading movies',percent=10,message='Reading movie metadata…')
        mrows=src.execute(MOVIE_SQL).fetchall(); total=len(mrows)
        for i,r in enumerate(mrows,1):
            d=dict(r); size=round((d['size_bytes'] or 0)/1073741824,2)
            summary=''; genres=''; actors=''; directors=''; content_rating=''; rating=None
            try:
                mr=src.execute('select summary,content_rating,rating from metadata_items where id=?',(d['metadata_id'],)).fetchone()
                if mr:
                    summary=mr['summary'] or ''; content_rating=mr['content_rating'] or ''; rating=mr['rating']
                # Plex tag types: 1 genre, 4 director, 6 actor. Keep these in the local
                # cache so Smart Search never needs a live Plex API request per result.
                tag_rows=src.execute("select t.tag_type,group_concat(distinct t.tag) g from taggings tg join tags t on t.id=tg.tag_id where tg.metadata_item_id=? and t.tag_type in (1,4,6) and trim(coalesce(t.tag,''))<>'' group by t.tag_type",(d['metadata_id'],)).fetchall()
                tags={int(x['tag_type']):x['g'] or '' for x in tag_rows}
                genres=tags.get(1,''); directors=tags.get(4,''); actors=tags.get(6,'')
            except Exception: pass
            dst.execute('insert into movies values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',(d['library'],d['metadata_id'],d['title'],d['year'],d['added_at'],d['media_id'],d['width'],d['height'],d['codec'],d['audio_codec'],d['bitrate'],d['duration'],d['size_bytes'],d['path'],d['watched'],size,resolution(d['height']),age_years(d['added_at']),summary,genres,actors,directors,content_rating,rating))
            if i==1 or i%100==0 or i==total: set_build_status(stage='Processing movies',percent=10+int(20*i/max(total,1)),current=i,total=total,message=f'{i:,} / {total:,} movie files')
        set_build_status(stage='Reading TV shows',percent=31,current=0,total=0,message='Calculating TV show statistics…')
        trows=src.execute(TV_SQL).fetchall(); total=len(trows)
        for i,r in enumerate(trows,1):
            d=dict(r); size=round((d['size_bytes'] or 0)/1073741824,2); hours=round((d['duration_ms'] or 0)/3600000,1); gbph=round(size/hours,2) if hours else 0; pct=round((d['watched_episodes'] or 0)*100/(d['episodes'] or 1),1)
            summary=''; genres=''; actors=''; directors=''; content_rating=''; rating=None
            try:
                mr=src.execute('select summary,content_rating,rating from metadata_items where id=?',(d['show_id'],)).fetchone()
                if mr:
                    summary=mr['summary'] or ''; content_rating=mr['content_rating'] or ''; rating=mr['rating']
                tag_rows=src.execute("select t.tag_type,group_concat(distinct t.tag) g from taggings tg join tags t on t.id=tg.tag_id where tg.metadata_item_id=? and t.tag_type in (1,4,6) and trim(coalesce(t.tag,''))<>'' group by t.tag_type",(d['show_id'],)).fetchall()
                tags={int(x['tag_type']):x['g'] or '' for x in tag_rows}
                genres=tags.get(1,''); directors=tags.get(4,''); actors=tags.get(6,'')
            except Exception: pass
            dst.execute('insert into shows values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',(d['library'],d['show_id'],d['title'],d['year'],d['added_at'],d['episodes'],d['sd'],d['p720'],d['p1080'],d['h264'],d['hevc'],d['av1'],d['size_bytes'],d['duration_ms'],d['watched_episodes'],size,hours,gbph,pct,age_years(d['added_at']),summary,genres,actors,directors,content_rating,rating))
            if i==1 or i%50==0 or i==total: set_build_status(stage='Processing TV shows',percent=31+int(14*i/max(total,1)),current=i,total=total,message=f'{i:,} / {total:,} TV shows')
        set_build_status(stage='Reading episodes',percent=46,current=0,total=0,message='Reading TV episode metadata…')
        eps=src.execute("""select sh.id show_id,se.[index] season,ep.[index] episode,ep.title,med.height,med.video_codec codec,med.audio_codec,med.duration,mp.size size_bytes,mp.file path,case when exists(select 1 from metadata_item_settings x where x.guid=ep.guid and coalesce(x.view_count,0)>0) then 1 else 0 end watched from metadata_items ep join metadata_items se on ep.parent_id=se.id join metadata_items sh on se.parent_id=sh.id join library_sections ls on ls.id=ep.library_section_id join media_items med on med.metadata_item_id=ep.id and med.deleted_at is null join media_parts mp on mp.media_item_id=med.id and mp.deleted_at is null where ep.metadata_type=4 and ep.deleted_at is null and ls.name<>'Sports'""").fetchall(); total=len(eps)
        for i,r in enumerate(eps,1):
            d=dict(r); size=round((d['size_bytes'] or 0)/1073741824,3)
            dst.execute('insert into episodes values(?,?,?,?,?,?,?,?,?,?,?,?,?)',(d['show_id'],d['season'],d['episode'],d['title'],d['height'],d['codec'],d['audio_codec'],d['duration'],d['size_bytes'],d['path'],d['watched'],size,resolution(d['height'])))
            if i==1 or i%500==0 or i==total: set_build_status(stage='Processing TV episodes',percent=46+int(43*i/max(total,1)),current=i,total=total,message=f'{i:,} / {total:,} TV episodes')
        set_build_status(stage='Building indexes',percent=91,current=0,total=0,message='Optimising the local cache…')
        dst.executescript("""create index ix_movies_title on movies(title); create index ix_movies_meta on movies(metadata_id); create index ix_movies_flags on movies(watched,age,resolution,codec,size_gb); create index ix_shows_title on shows(title); create index ix_shows_flags on shows(watched_episodes,age,gbph,size_gb); create index ix_episodes_show on episodes(show_id,season,episode);""")
        set_build_status(stage='Finalising cache',percent=97,message='Saving cache metadata and swapping databases…')
        meta={'refreshed_at':datetime.now().astimezone().isoformat(timespec='seconds'),'source_db':source,'movie_files':str(len(mrows)),'tv_shows':str(len(trows)),'episodes':str(len(eps))}
        dst.executemany('insert into cache_meta(key,value) values(?,?)',meta.items()); dst.commit(); dst.close(); src.close(); os.replace(build,CACHE_DB)
        set_build_status(running=False,complete=True,stage='Complete',percent=100,current=0,total=0,message=f"{len(mrows):,} movie files · {len(trows):,} shows · {len(eps):,} episodes",elapsed=round(time.time()-started,1))
        return meta
    except Exception as e:
        set_build_status(running=False,complete=False,stage='Failed',error=str(e),message=str(e),elapsed=round(time.time()-started,1))
        raise
    finally:
        if snapshot is not None:
            _remove_snapshot_family(snapshot)
        for f in (build, build+'-wal', build+'-shm'):
            try:
                if os.path.exists(f): os.remove(f)
            except OSError: pass

def plex_backup_update_needed():
    """Check whether a newer Plex backup needs caching."""
    if not os.environ.get('PLEX_BACKUP_DIR', '').strip():
        return True

    latest = discover_plex_backup()

    if not os.path.exists(CACHE_DB):
        return True

    conn = sqlite3.connect(
        'file:' + CACHE_DB + '?mode=ro',
        uri=True
    )
    try:
        row = conn.execute(
            "SELECT value FROM cache_meta WHERE key='source_db'"
        ).fetchone()
        previous = row[0] if row else None
    finally:
        conn.close()

    return latest != previous

def scheduled_plex_refresh_worker():
    """Refresh only when the NAS has a newer Plex backup."""
    if not BUILD_LOCK.acquire(blocking=False):
        return

    try:
        if not plex_backup_update_needed():
            print('Scheduled Plex refresh skipped: backup unchanged.', flush=True)
            return

        refresh_cache()

        try:
            _sync_all_smart_playlists()
        except Exception as e:
            print('Smart playlist sync after cache refresh failed:', e, flush=True)

    except Exception as e:
        print('Scheduled Plex refresh failed:', e, flush=True)
        set_build_status(
            running=False,
            complete=False,
            stage='Failed',
            error=str(e),
            message=str(e)
        )
    finally:
        BUILD_LOCK.release()

def refresh_worker():
    if not BUILD_LOCK.acquire(blocking=False): return
    try:
        refresh_cache()
        try: _sync_all_smart_playlists()
        except Exception as e: print('Smart playlist sync after cache refresh failed:',e)
    finally: BUILD_LOCK.release()

def qcache(sql,args=()):
    if not cache_ready(): return []
    c=cache_conn(); rows=c.execute(sql,args).fetchall(); c.close(); return [dict(r) for r in rows]

def movies():
    out=qcache('select * from movies'); prot=protected_set('movie'); rev=review_ids('movie'); matches=arr_matches('movie'); activity=tautulli_activity('movie'); base=setting('radarr_url','http://localhost:7878').rstrip('/')
    for r in out:
        r['protected']=r['title'] in prot; r['review']=r['metadata_id'] in rev; r['tautulli']=activity.get(r['metadata_id']); r['arr']=matches.get(r['metadata_id']); r['arr_url']=(base+'/movie/'+r['arr']['title_slug']) if r['arr'] and r['arr'].get('title_slug') else None
    return out

def shows():
    out=qcache('select * from shows'); prot=protected_set('tv')|{'Star Trek: The Next Generation'}; rev=review_ids('tv'); matches=arr_matches('tv'); activity=tautulli_activity('tv'); base=setting('sonarr_url','http://localhost:7879').rstrip('/')
    for r in out:
        r['protected']=r['title'] in prot; r['review']=r['show_id'] in rev; r['tautulli']=activity.get(r['show_id']); r['arr']=matches.get(r['show_id']); r['arr_url']=(base+'/series/'+r['arr']['title_slug']) if r['arr'] and r['arr'].get('title_slug') else None
    return out

def sort_rows(data,allowed,default):
    key=request.args.get('sort',default); direction=request.args.get('dir','desc'); key=key if key in allowed else default
    return sorted(data,key=lambda x:(x.get(key) is not None,x.get(key) or 0),reverse=direction!='asc'),key,direction

def tautulli_now_playing():
    """Privacy-filtered current sessions for the public dashboard."""
    try:
        data=tautulli_request('get_activity') or {}
        sessions=[]
        for s in data.get('sessions') or []:
            mt=(s.get('media_type') or '').lower()
            title=s.get('full_title') or s.get('title') or 'Unknown title'
            if mt=='episode': title=s.get('grandparent_title') or title
            item_id=s.get('rating_key') or s.get('ratingKey')
            poster_id=(s.get('grandparent_rating_key') or s.get('grandparentRatingKey')) if mt=='episode' else item_id
            try: item_id=int(item_id) if item_id else None
            except (TypeError,ValueError): item_id=None
            try: poster_id=int(poster_id) if poster_id else item_id
            except (TypeError,ValueError): poster_id=item_id
            season=s.get('parent_media_index') or s.get('parentMediaIndex')
            episode_no=s.get('media_index') or s.get('mediaIndex')
            episode_title=s.get('title') or ''
            episode_label=''
            if mt=='episode':
                if season is not None and episode_no is not None:
                    try: episode_label=f'S{int(season):02d}E{int(episode_no):02d}'
                    except (TypeError,ValueError): pass
                if episode_title:
                    episode_label=(episode_label+' · ' if episode_label else '')+episode_title
            sessions.append({'title':title,'episode':episode_label or (s.get('full_title') if mt=='episode' else ''), 'progress':round(float(s.get('progress_percent') or 0)), 'player':s.get('product') or s.get('platform') or 'Plex player', 'quality':s.get('quality_profile') or s.get('video_resolution') or '', 'decision':s.get('transcode_decision') or s.get('video_decision') or '', 'media_type':mt, 'item_id':item_id, 'poster_id':poster_id, 'plex_url':_plex_web_link(item_id) if item_id else None})
        return sessions
    except Exception:
        return []

@app.get('/api/now-playing')
def now_playing_api():
    return {'sessions':tautulli_now_playing(),'updated':datetime.now().strftime('%H:%M:%S')}

_SMART_SYNONYMS={
 'wilderness':['survival','stranded','lost','forest','mountain','desert','remote','alone'],
 'stuck':['stranded','trapped','lost','survival'], 'home':['return','journey','escape','rescue'],
 'funny':['comedy','comic','humor','hilarious'], 'scary':['horror','terror','frightening'],
 'space':['sci-fi','science fiction','alien','spaceship','planet'], 'romantic':['romance','love'],
 'war':['military','soldier','battle'], 'crime':['criminal','detective','murder','police']}

def _smart_terms(q):
    terms=re.findall(r"[a-z0-9']+",q.lower()); out=list(terms)
    for t in terms: out.extend(_SMART_SYNONYMS.get(t,[]))
    return list(dict.fromkeys(x for x in out if len(x)>2))

_KNOWN_GENRES={x.lower():x for x in [
    'Action','Adventure','Animation','Anime','Biography','Comedy','Crime','Documentary','Drama','Family','Fantasy',
    'Film-Noir','History','Horror','Music','Musical','Mystery','Romance','Sci-Fi','Science Fiction','Sport','Thriller',
    'War','Western','Kids','Reality','Short'
]}

def _clean_genres(value):
    """Keep only recognisable genre tags. Older v2.9.4 caches may contain every Plex tag."""
    found=[]
    for raw in (value or '').split(','):
        key=raw.strip().lower()
        if key in _KNOWN_GENRES and _KNOWN_GENRES[key] not in found:
            found.append(_KNOWN_GENRES[key])
    return found

def _split_people(value):
    return [x.strip() for x in (value or '').split(',') if x.strip()]

def _runtime_display(minutes):
    try: minutes=int(round(float(minutes or 0)))
    except (TypeError,ValueError): return ''
    if minutes<=0: return ''
    hours,mins=divmod(minutes,60)
    if hours and mins: return f'{hours}h {mins}m'
    if hours: return f'{hours}h'
    return f'{mins}m'

def _cache_has_people():
    if not cache_ready(): return False
    c=cache_conn()
    try: cols={r['name'] for r in c.execute('pragma table_info(movies)').fetchall()}
    finally: c.close()
    return {'actors','directors'} <= cols

def _smart_constraints(q):
    """Extract constraints that should not be treated as ordinary fuzzy keywords."""
    text=(q or '').lower()
    out={'year_min':None,'year_max':None,'watched':None,'genres':[],'runtime_min':None,'runtime_max':None}
    # Decades: "90s", "1990s", "from/in the 90s".
    m=re.search(r'(?<!\d)(?:(19|20)?(\d0))s\b',text)
    if m:
        prefix=m.group(1); decade=int(m.group(2))
        if prefix: year=int(prefix)*100+decade
        else: year=(1900+decade) if decade>=30 else (2000+decade)
        out['year_min'],out['year_max']=year,year+9
    else:
        m=re.search(r'\b(19\d{2}|20\d{2})\b',text)
        if m: out['year_min']=out['year_max']=int(m.group(1))
    if re.search(r'\b(unwatched|not watched|haven[\'’]?t watched|never watched)\b',text): out['watched']=False
    elif re.search(r'\b(watched|seen)\b',text): out['watched']=True
    genre_patterns={
        'Comedy':r'\b(comedy|comedies|funny|hilarious|comic)\b',
        'Sci-Fi':r'\b(sci[ -]?fi|science fiction)\b',
        'Horror':r'\b(horror|scary|frightening)\b',
        'Romance':r'\b(romance|romantic)\b',
        'Action':r'\baction\b', 'Adventure':r'\badventure\b', 'Crime':r'\bcrime\b',
        'Documentary':r'\bdocumentar(?:y|ies)\b', 'Drama':r'\bdrama\b', 'Fantasy':r'\bfantasy\b',
        'Mystery':r'\bmystery\b', 'Thriller':r'\bthriller\b', 'War':r'\bwar\b', 'Western':r'\bwestern\b'
    }
    for genre,pat in genre_patterns.items():
        if re.search(pat,text): out['genres'].append(genre)

    # Runtime constraints. Plex stores movie duration in milliseconds.
    # Examples: "under 90 minutes", "less than 2 hours", "over 2 hours",
    # "at least 100 minutes", "around 90 minutes", "about 2 hours".
    runtime_patterns=[
        (r'\b(?:under|less than|shorter than|no more than|up to)\s+(\d+(?:\.\d+)?)\s*(hours?|hrs?|hr|h|minutes?|mins?|min|m)\b','max'),
        (r'\b(?:over|more than|longer than|at least)\s+(\d+(?:\.\d+)?)\s*(hours?|hrs?|hr|h|minutes?|mins?|min|m)\b','min'),
        (r'\b(?:around|about|roughly|approximately)\s+(\d+(?:\.\d+)?)\s*(hours?|hrs?|hr|h|minutes?|mins?|min|m)\b','around'),
    ]
    for pat,mode in runtime_patterns:
        m=re.search(pat,text)
        if not m: continue
        value=float(m.group(1)); unit=m.group(2)
        mins=round(value*60) if unit.startswith(('h','hr','hour')) else round(value)
        if mode=='max': out['runtime_max']=mins
        elif mode=='min': out['runtime_min']=mins
        else:
            out['runtime_min']=max(1,mins-15); out['runtime_max']=mins+15
        break
    if re.search(r'\bshort\s+(?:movie|film)\b',text) and out['runtime_max'] is None:
        out['runtime_max']=100
    return out

def _smart_search_interpretation(q):
    c=_smart_constraints(q); parts=[]
    if re.search(r'\b(movie|movies|film|films)\b',(q or '').lower()): parts.append('Movie')
    if c['watched'] is False: parts.append('Unwatched')
    elif c['watched'] is True: parts.append('Watched')
    if c['year_min'] is not None:
        parts.append(str(c['year_min']) if c['year_min']==c['year_max'] else f"{c['year_min']}–{c['year_max']}")
    parts.extend('Science Fiction' if g=='Sci-Fi' else g for g in c['genres'])
    if c['runtime_max'] is not None and c['runtime_min'] is None: parts.append(f"Under {c['runtime_max']} minutes")
    elif c['runtime_min'] is not None and c['runtime_max'] is None: parts.append(f"Over {c['runtime_min']} minutes")
    elif c['runtime_min'] is not None and c['runtime_max'] is not None:
        midpoint=round((c['runtime_min']+c['runtime_max'])/2)
        parts.append(f"Around {midpoint} minutes")
    return parts

def _smart_people_queries(q):
    """Return explicit people constraints and an optional role/tone intent."""
    raw=re.sub(r'\s+',' ',(q or '').strip())

    # "Robin Williams in a serious role" -> person Robin Williams + serious tone.
    role=re.fullmatch(r"\s*([A-Za-z][A-Za-z'’-]*(?:\s+[A-Za-z][A-Za-z'’-]*){1,3})\s+in\s+(?:a\s+)?(serious|dramatic|funny|comedic)\s+role\s*",raw,re.I)
    if role:
        tone=role.group(2).lower()
        if tone=='dramatic': tone='serious'
        if tone=='comedic': tone='funny'
        return [role.group(1).lower()],tone

    # "Ben Affleck and Matt Damon together" / "Brad Pitt with George Clooney".
    cleaned=re.sub(r'\b(?:movie|movies|film|films|something|watch|please|show me)\b',' ',raw,flags=re.I)
    cleaned=re.sub(r'\btogether\b',' ',cleaned,flags=re.I)
    cleaned=re.sub(r'\s+',' ',cleaned).strip(' ,')
    m=re.fullmatch(r'(.+?)\s+(?:and|with)\s+(.+?)',cleaned,flags=re.I)
    if m:
        names=[]
        for part in m.groups():
            words=re.findall(r"[A-Za-z][A-Za-z'’-]*",part)
            if not (2 <= len(words) <= 4): return [],None
            names.append(' '.join(words).lower())
        return names,None
    return [],None

def _lexical_smart_search(q,limit=20,strict=True):
    terms=_smart_terms(q); constraints=_smart_constraints(q); explicit_people,role_tone=_smart_people_queries(q); c=cache_conn()
    try:
        cols={r['name'] for r in c.execute('pragma table_info(movies)').fetchall()}
        people_cols=',actors,directors' if {'actors','directors'} <= cols else ",' ' actors,'' directors"
        rows=[dict(r) for r in c.execute('select metadata_id,title,year,summary,genres,duration,watched,size_gb'+people_cols+' from movies group by metadata_id order by size_gb desc')]
    except sqlite3.OperationalError:
        rows=[dict(r,summary='',genres='',actors='',directors='') for r in c.execute('select metadata_id,title,year,duration,watched,size_gb from movies group by metadata_id order by size_gb desc')]
    c.close(); scored=[]
    structural={'movie','movies','film','films','from','the','with','about','that','this','want','something','watch','please',
                'under','over','less','more','than','shorter','longer','least','most','up','to','around','roughly','approximately',
                'hour','hours','hr','hrs','minute','minutes','min','mins','and','together','role','serious','dramatic','comedic'}
    constraint_words={'funny','comedy','comedies','hilarious','comic','sci','sci-fi','science','fiction','horror','scary','romance','romantic','action','adventure','crime','documentary','drama','fantasy','mystery','thriller','war','western','watched','unwatched','seen','short'}
    lexical_terms=[t for t in terms if t not in structural and t not in constraint_words and not re.fullmatch(r'(?:19|20)?\d0s?',t) and not t.isdigit()]
    # Treat the remaining words as a possible person name. This prevents a query such
    # as "tom hanks movie" from awarding People match merely because one token appears
    # somewhere in cast/director metadata.
    people_phrase='' if explicit_people else ' '.join(lexical_terms).strip()
    for r in rows:
        year=int(r.get('year') or 0)
        duration_min=round((r.get('duration') or 0)/60000) if r.get('duration') else 0
        clean_genres=_clean_genres(r.get('genres')); genres_lower={g.lower() for g in clean_genres}
        summary=(r.get('summary') or '').strip(); title=(r.get('title') or '').lower()
        actors=(r.get('actors') or '').lower(); directors=(r.get('directors') or '').lower()
        people_names=[p.lower() for p in (_split_people(r.get('actors'))+_split_people(r.get('directors')))]
        exact_people_match=bool(people_phrase and any(people_phrase==p or people_phrase in p for p in people_names))
        matched_explicit_people=[wanted for wanted in explicit_people if any(wanted==p or wanted in p for p in people_names)]
        multi_people_match=bool(explicit_people) and len(matched_explicit_people)==len(explicit_people)

        misses=[]; score=0.0; lexical_hits=set(); genre_hits=0; people_hits=set()
        if explicit_people and not multi_people_match:
            continue
        if multi_people_match:
            score+=30.0+5.0*len(explicit_people)
            people_hits.update(matched_explicit_people)
        if role_tone=='serious':
            # Prefer genuinely dramatic Robin-Williams-style roles over titles that
            # merely contain the person's name. Genre is the reliable cached signal.
            serious_genres={'drama','thriller','crime','mystery','war','history','biography'}
            if genres_lower & serious_genres:
                score+=12.0
            else:
                continue
        elif role_tone=='funny':
            if 'comedy' in genres_lower:
                score+=12.0
            else:
                continue
        if exact_people_match:
            # A full cast/director name is much stronger than title/synopsis token hits.
            score+=18.0
            lexical_hits.update(lexical_terms)
            people_hits.add(people_phrase)
        if constraints['year_min'] is not None and not (constraints['year_min'] <= year <= constraints['year_max']): misses.append('year')
        if constraints['watched'] is not None and bool(r.get('watched')) != constraints['watched']: misses.append('watched')
        if constraints['runtime_min'] is not None and (not duration_min or duration_min < constraints['runtime_min']): misses.append('runtime')
        if constraints['runtime_max'] is not None and (not duration_min or duration_min > constraints['runtime_max']): misses.append('runtime')

        for wanted in constraints['genres']:
            aliases={wanted.lower()}
            if wanted=='Sci-Fi': aliases|={'science fiction'}
            if genres_lower & aliases:
                score+=5.0; genre_hits+=1
            elif wanted.lower() in summary.lower():
                score+=1.5
            else:
                misses.append('genre')

        # Exact results obey every structured constraint.
        if strict and misses: continue
        if not strict:
            # Closest-match candidates must still honour the core genre intent.
            # We collect candidates here and choose the least-important relaxed
            # constraint after scoring: runtime -> watched -> year.
            unique_misses=set(misses)
            if 'genre' in unique_misses or len(unique_misses)>1: continue
            score-=3.0*len(unique_misses)

        score_terms=[] if explicit_people else lexical_terms
        for t in score_terms:
            if t in title: score+=4; lexical_hits.add(t)
            elif t in actors or t in directors:
                # Individual name tokens still contribute to relevance, but only a
                # full person-name phrase earns the People match badge/large boost.
                score+=2.0; lexical_hits.add(t)
            elif t in ' '.join(clean_genres).lower(): score+=2.5; lexical_hits.add(t)
            elif t in summary.lower(): score+=1; lexical_hits.add(t)

        if score or constraints['year_min'] is not None or constraints['watched'] is not None or constraints['runtime_min'] is not None or constraints['runtime_max'] is not None:
            score += len(lexical_hits)*.25
            r['genre_list']=clean_genres; r['genres_display']=' · '.join(clean_genres); r['plex_url']=_plex_web_link(r['metadata_id'])
            r['runtime_minutes']=duration_min; r['runtime_display']=_runtime_display(duration_min)
            r['actor_list']=_split_people(r.get('actors'))[:8]; r['director_list']=_split_people(r.get('directors'))[:4]
            r['people_match']=bool(people_hits)
            requested_genres=len(constraints['genres'])
            if requested_genres and genre_hits==requested_genres: score+=2.0
            r['constraint_misses']=sorted(set(misses))
            scored.append((score,r,genre_hits,requested_genres))

    scored.sort(key=lambda x:x[0],reverse=True)
    if not strict:
        # Do not mix different kinds of compromise on the same results page.
        # Prefer relaxing runtime, then watched status, then year/decade.
        relaxation_order=('runtime','watched','year')
        chosen=None
        for relax in relaxation_order:
            if any(set(item[1].get('constraint_misses') or [])=={relax} for item in scored):
                chosen=relax
                break
        if chosen:
            scored=[item for item in scored if set(item[1].get('constraint_misses') or [])=={chosen}]
        else:
            scored=[]
    results=[]
    for s,r,genre_hits,requested_genres in scored[:limit]:
        if not r.get('constraint_misses') and requested_genres and genre_hits==requested_genres and s>=8: label='Strong match'
        elif not r.get('constraint_misses') and ((requested_genres and genre_hits) or s>=4): label='Good match'
        elif r.get('constraint_misses'): label='Closest match'
        else: label='Possible match'
        r['match_score']=round(s,2); r['match_label']=label; results.append(r)
    return results

def _closest_relaxation(results):
    if not results: return None
    misses=results[0].get('constraint_misses') or []
    if not misses: return None
    labels={'runtime':'runtime requirement','watched':'watched/unwatched requirement','year':'year requirement'}
    return labels.get(misses[0],misses[0]+' requirement')

def _smart_search_owner_key():
    profile=plex_user()
    if not profile: return 'shared'
    # Prefer Plex's stable identifiers; never key personal history by display name alone.
    for key in ('uuid','id'):
        value=str(profile.get(key) or '').strip()
        if value: return 'plex:'+value
    return 'shared'

def _smart_search_history(limit=10,owner_key=None):
    owner_key=owner_key or _smart_search_owner_key(); c=config()
    rows=c.execute('select query,searched_at from smart_search_history where owner_key=? order by searched_at desc limit ?',(owner_key,int(limit))).fetchall(); c.close()
    return [dict(r) for r in rows]

def _remember_smart_search(q,owner_key=None):
    q=' '.join((q or '').split())[:500]
    if not q: return
    owner_key=owner_key or _smart_search_owner_key(); now=int(time.time()); c=config()
    c.execute('insert into smart_search_history(query,owner_key,searched_at) values(?,?,?) on conflict(owner_key,query) do update set searched_at=excluded.searched_at',(q,owner_key,now))
    # Keep up to 100 searches per Plex user (or 100 shared searches when signed out).
    c.execute('delete from smart_search_history where owner_key=? and id not in (select id from smart_search_history where owner_key=? order by searched_at desc limit 100)',(owner_key,owner_key))
    c.commit(); c.close()



TONIGHT_MODES={
    'quick':('Quick Watch','Shorter movies that get you into the story without taking over the night.'),
    'movie-night':('Movie Night','A highly rated pick for when you want to settle in for a proper movie.'),
    'different':('Something Different','A good title from genres you watch less often.'),
    'comfort':('Comfort Watch','Something familiar and well rated that you have already enjoyed.'),
    'surprise':('Surprise Me','No rules. Give MyCouch permission to pick something worth watching.'),
}

def _tonight_candidates(mode, limit=3):
    """Return fast local movie picks for Tonight on MyCouch.

    This path deliberately reads only MyCouch's local cache/config databases. It
    does not reopen the live Plex database or build the full Movies page model,
    keeping mode changes and reshuffles responsive even while Plex is busy.
    """
    if mode not in TONIGHT_MODES or not cache_ready(): return []

    # The cache already contains rating, genres, watched state and runtime. Read
    # it directly instead of movies(), which also assembles Arr/review metadata,
    # and avoid _plex_ratings(), which reopens the live Plex SQLite database.
    rows=qcache('select metadata_id,title,year,duration,size_gb,watched,genres,rating from movies')
    protected=protected_set('movie')
    activity=tautulli_activity('movie')

    # Collapse duplicate movie versions while keeping the largest copy.
    unique={}
    for r in rows:
        key=(r.get('title'),r.get('year'))
        if key not in unique or (r.get('size_gb') or 0)>(unique[key].get('size_gb') or 0):
            unique[key]=r
    rows=list(unique.values())

    watched_genres={}
    for r in rows:
        if not r.get('watched'): continue
        for g in _clean_genres(r.get('genres')):
            watched_genres[g]=watched_genres.get(g,0)+1

    seen=[int(x) for x in session.get('tonight_seen',[]) if str(x).isdigit()]
    seen_set=set(seen)
    scored=[]
    for r in rows:
        if r.get('title') in protected or r.get('metadata_id') is None: continue
        item_id=int(r['metadata_id'])
        mins=round((r.get('duration') or 0)/60000) if r.get('duration') else 0
        try: rating=float(r.get('rating')) if r.get('rating') is not None else None
        except (TypeError,ValueError): rating=None
        genres=_clean_genres(r.get('genres'))
        watched=bool(r.get('watched'))
        a=activity.get(item_id) or {}
        plays=int(a.get('plays') or 0)
        last=int(a.get('last_watched') or 0)
        score=(rating or 0)*8.0

        if mode=='quick':
            if not mins or mins>100: continue
            if watched: score-=8
            score+=max(0,100-mins)*0.22
        elif mode=='movie-night':
            if rating is None or rating<6.5: continue
            if mins and mins<85: score-=5
            if watched: score-=5
        elif mode=='different':
            if watched: score-=12
            rarity=sum(1/(1+watched_genres.get(g,0)) for g in genres) if genres else 0
            score+=rarity*35
        elif mode=='comfort':
            if not watched and plays<=0: continue
            # Comfort should mean familiar, not merely watched once. Repeat plays
            # and frequently watched genres matter much more than raw rating.
            familiar=sum(watched_genres.get(g,0) for g in genres)
            score+=(12 if watched else 0)+min(plays,10)*6.0+min(familiar,30)*0.7
            if plays<=1: score-=10
            if last: score+=3
        elif mode=='surprise':
            if watched: score-=4
            score+=((item_id*2654435761) % 97)/10

        if item_id in seen_set: score-=1000
        scored.append((score,r,rating,genres,mins))

    scored.sort(key=lambda x:(x[0],x[2] or 0),reverse=True)
    chosen=scored[:limit]
    if len(chosen)<limit:
        chosen=sorted([(x[0]+(1000 if int(x[1]['metadata_id']) in seen_set else 0),*x[1:]) for x in scored],key=lambda x:x[0],reverse=True)[:limit]

    out=[]
    for score,r,rating,genres,mins in chosen:
        item_id=int(r['metadata_id'])
        if mode=='quick': reason=f'Runs {_runtime_display(mins)}, so it fits a quicker watch without taking over the night.'
        elif mode=='movie-night': reason=(f'Rated {rating:.1f}/10 in Plex and has the profile of a proper sit-down movie.' if rating is not None else 'A strong library pick for a proper sit-down movie.')
        elif mode=='different':
            rare=sorted(genres,key=lambda g:watched_genres.get(g,0))[:2]
            reason='A chance to step outside your usual viewing habits'+(f" with {' / '.join(rare)}." if rare else '.')
        elif mode=='comfort': reason=('You have come back to this before, and it fits genres that are familiar in your viewing history.' if int((activity.get(item_id) or {}).get('plays') or 0)>1 else 'A familiar title from genres that show up often in your viewing history.')
        else: reason='A wildcard from your own library, chosen from the stronger available candidates.'
        x=dict(r)
        x.update({'rating':rating,'genre_list':genres,'genres_display':' · '.join(genres[:3]),'runtime_minutes':mins,
                  'runtime_display':_runtime_display(mins),'plex_url':_plex_web_link(item_id),'why':reason})
        out.append(x)
    session['tonight_seen']=(seen+[int(x['metadata_id']) for x in out])[-30:]
    session.modified=True
    return out

def _plex_playlist_container(data):
    if not isinstance(data,dict): return []
    return ((data.get('MediaContainer') or {}).get('Metadata') or [])

def _plex_user_playlists():
    token=_plex_user_token()
    if not token: raise RuntimeError('Sign out of Plex and sign back in once to use your personal playlists.')
    base=setting('plex_url','http://localhost:32400').rstrip('/')
    headers={'X-Plex-Token':token,'Accept':'application/json'}
    r=requests.get(base+'/playlists',headers=headers,params={'playlistType':'video'},timeout=12); r.raise_for_status()
    out=[]
    for row in _plex_playlist_container(r.json()):
        pid=row.get('ratingKey') or row.get('key','').strip('/').split('/')[-1]
        if pid: out.append({'id':str(pid),'title':row.get('title') or 'Untitled Playlist','leaf_count':row.get('leafCount') or 0,'smart':bool(row.get('smart'))})
    return out

def _playlist_data(playlist_id):
    playlists=_plex_user_playlists(); playlist=next((x for x in playlists if str(x['id'])==str(playlist_id)),None)
    if not playlist: raise RuntimeError('That Plex playlist is not available to this user.')
    token=_plex_user_token(); base=setting('plex_url','http://localhost:32400').rstrip('/'); headers={'X-Plex-Token':token,'Accept':'application/json'}
    detail=requests.get(f'{base}/playlists/{playlist_id}/items',headers=headers,timeout=12); detail.raise_for_status()
    return playlist,_plex_playlist_container(detail.json())

def _playlist_items_for_ui(plex_items):
    items=[]
    for row in plex_items:
        item_id=int(row.get('ratingKey') or 0); rtype=(row.get('type') or '').lower(); kind='show' if rtype=='show' else 'movie'
        cached=qcache('select * from shows where show_id=? limit 1',(item_id,)) if kind=='show' else qcache('select * from movies where metadata_id=? limit 1',(item_id,))
        c=cached[0] if cached else {}; duration=c.get('duration') if kind=='movie' else None
        mins=(round(duration/60000) if duration and duration>10000 else round(duration/60)) if duration else None
        items.append({'item_id':item_id,'kind':kind,'title':c.get('title') or row.get('title') or 'Unknown title','year':c.get('year') or row.get('year'),'rating':c.get('rating') if c else row.get('rating'),'genres':_clean_genres(c.get('genres','')) if c else [],'runtime_display':_runtime_display(mins) if mins else '','playlist_item_id':row.get('playlistItemID') or row.get('playlistItemId'),'plex_url':_plex_web_link(item_id) if item_id else None})
    return items

def _smart_playlist_rows(media_type,rule,query=None):
    if query:
        return [{'item_id':r['metadata_id'],'kind':'movie','title':r['title'],'year':r.get('year'),'rating':r.get('rating'),'runtime_display':r.get('runtime_display') or '','plex_url':r.get('plex_url')} for r in _lexical_smart_search(query,limit=250,strict=True)]
    if not cache_ready(): return []
    media_type='show' if media_type=='show' else 'movie'
    if media_type=='movie':
        sql='select * from movies'; where=[]; args=[]
        if rule=='unwatched': where.append('coalesce(watched,0)=0')
        elif rule=='new30': where.append('added_at>=?'); args.append(int(time.time())-30*86400)
        elif rule=='rated-unwatched': where.extend(['coalesce(watched,0)=0','coalesce(rating,0)>=7.5'])
        elif rule=='recent': where.append('added_at>=?'); args.append(int(time.time())-90*86400)
        if where: sql+=' where '+' and '.join(where)
        sql+=' order by added_at desc limit 250'
        rows=qcache(sql,tuple(args)); out=[]
        for c in rows:
            dur=c.get('duration'); mins=(round(dur/60000) if dur and dur>10000 else round(dur/60)) if dur else None
            out.append({'item_id':c['metadata_id'],'kind':'movie','title':c['title'],'year':c.get('year'),'rating':c.get('rating'),'runtime_display':_runtime_display(mins) if mins else '','plex_url':_plex_web_link(c['metadata_id'])})
        return out
    sql='select * from shows'; where=[]; args=[]
    if rule=='unwatched': where.append('coalesce(watched_episodes,0)=0')
    elif rule=='new30': where.append('added_at>=?'); args.append(int(time.time())-30*86400)
    elif rule=='rated-unwatched': where.extend(['coalesce(watched_episodes,0)=0','coalesce(rating,0)>=7.5'])
    elif rule=='recent': where.append('added_at>=?'); args.append(int(time.time())-90*86400)
    if where: sql+=' where '+' and '.join(where)
    sql+=' order by added_at desc limit 250'
    return [{'item_id':c['show_id'],'kind':'show','title':c['title'],'year':c.get('year'),'rating':c.get('rating'),'runtime_display':'','plex_url':_plex_web_link(c['show_id'])} for c in qcache(sql,tuple(args))]

def _user_smart_playlists():
    owner=_smart_search_owner_key(); c=config(); rows=c.execute('select id,name,media_type,rule,query,plex_playlist_id,sync_enabled,last_synced,last_sync_error from smart_playlists where owner_key=? order by name collate nocase',(owner,)).fetchall(); c.close()
    return [dict(x) for x in rows]

def _plex_playlists_with_token(token):
    base=setting('plex_url','http://localhost:32400').rstrip('/'); headers={'X-Plex-Token':token,'Accept':'application/json'}
    r=requests.get(base+'/playlists',headers=headers,params={'playlistType':'video'},timeout=12); r.raise_for_status()
    out=[]
    for row in _plex_playlist_container(r.json()):
        pid=row.get('ratingKey') or row.get('key','').strip('/').split('/')[-1]
        if pid: out.append({'id':str(pid),'title':row.get('title') or 'Untitled Playlist'})
    return out

def _sync_smart_playlist_row(row,token=None):
    row=dict(row); token=token or _plex_user_token()
    if not token: raise RuntimeError('Plex sign-in token is not available. Sign out of Plex and sign back in once.')
    desired=_smart_playlist_rows(row['media_type'],row['rule'],row.get('query'))
    desired_ids=[int(x['item_id']) for x in desired if x.get('item_id')]
    if not desired_ids and not row.get('plex_playlist_id'):
        raise RuntimeError('This Smart List has no matching titles yet, so Plex cannot create its playlist.')
    base=setting('plex_url','http://localhost:32400').rstrip('/'); machine=setting('plex_machine_id','').strip()
    if not machine: raise RuntimeError('Plex server identity is not configured.')
    headers={'X-Plex-Token':token,'Accept':'application/json'}; pid=str(row.get('plex_playlist_id') or '')
    playlists=_plex_playlists_with_token(token)
    existing=next((p for p in playlists if str(p['id'])==pid),None) if pid else None
    if not existing:
        existing=next((p for p in playlists if p['title'].strip().lower()==row['name'].strip().lower()),None)
    if existing: pid=str(existing['id'])
    else:
        first=desired_ids[0]; uri=f'server://{machine}/com.plexapp.plugins.library/library/metadata/{first}'
        r=requests.post(base+'/playlists',headers=headers,params={'type':'video','title':row['name'][:120],'smart':'0','uri':uri},timeout=12); r.raise_for_status()
        playlists=_plex_playlists_with_token(token); made=next((p for p in playlists if p['title'].strip().lower()==row['name'].strip().lower()),None)
        if not made: raise RuntimeError('Plex created the playlist but MyCouch could not find it afterwards.')
        pid=str(made['id'])
    detail=requests.get(f'{base}/playlists/{pid}/items',headers=headers,timeout=12); detail.raise_for_status(); current=_plex_playlist_container(detail.json())
    current_ids={int(x.get('ratingKey') or 0) for x in current if x.get('ratingKey')}
    desired_set=set(desired_ids)
    for item_id in desired_ids:
        if item_id in current_ids: continue
        uri=f'server://{machine}/com.plexapp.plugins.library/library/metadata/{item_id}'
        r=requests.put(f'{base}/playlists/{pid}/items',headers=headers,params={'uri':uri},timeout=12); r.raise_for_status()
    for item in current:
        iid=int(item.get('ratingKey') or 0)
        if iid and iid not in desired_set:
            pli=item.get('playlistItemID') or item.get('playlistItemId')
            if pli:
                r=requests.delete(f'{base}/playlists/{pid}/items/{pli}',headers=headers,timeout=12); r.raise_for_status()
    now=int(time.time()); c=config(); c.execute('update smart_playlists set plex_playlist_id=?,sync_enabled=1,last_synced=?,last_sync_error=null where id=?',(pid,now,row['id'])); c.commit(); c.close()
    return pid,len(desired_ids)

def _sync_all_smart_playlists():
    c=config(); rows=c.execute("select sp.*,put.token from smart_playlists sp left join plex_user_tokens put on put.owner_key=sp.owner_key where coalesce(sp.sync_enabled,0)=1").fetchall(); c.close()
    for row in rows:
        try: _sync_smart_playlist_row(row,row['token'])
        except Exception as e:
            c=config(); c.execute('update smart_playlists set last_sync_error=? where id=?',(str(e)[:500],row['id'])); c.commit(); c.close()

@app.get('/my-playlist')
def my_playlist():
    try:
        playlists=_plex_user_playlists(); smart_lists=_user_smart_playlists(); selected=None; items=[]; is_smart=False
        smart_id=request.args.get('smart',type=int); playlist_id=(request.args.get('playlist') or '').strip()
        if smart_id:
            selected=next((x for x in smart_lists if int(x['id'])==smart_id),None)
            if selected: items=_smart_playlist_rows(selected['media_type'],selected['rule'],selected.get('query')); is_smart=True
        elif playlist_id:
            selected,raw=_playlist_data(playlist_id); items=_playlist_items_for_ui(raw)
        elif playlists:
            selected,raw=_playlist_data(playlists[0]['id']); items=_playlist_items_for_ui(raw)
        return render_template('my_playlist.html',playlists=playlists,smart_lists=smart_lists,playlist=selected,items=items,is_smart=is_smart,error=None)
    except Exception as e:
        return render_template('my_playlist.html',playlists=[],smart_lists=_user_smart_playlists(),playlist=None,items=[],is_smart=False,error=str(e))

@app.get('/playlist/mycouch-picks')
def mycouch_playlist_open():
    try:
        p=next((x for x in _plex_user_playlists() if x['title'].strip().lower()=='mycouch picks'),None)
        return redirect(url_for('my_playlist',playlist=p['id']) if p else url_for('my_playlist'))
    except Exception: return redirect(url_for('my_playlist'))

@app.get('/api/playlists')
def playlist_list_api():
    try: return jsonify({'ok':True,'playlists':_plex_user_playlists()})
    except Exception as e: return jsonify({'ok':False,'message':str(e),'playlists':[]}),400

def _add_to_playlist(item_id,playlist_id=None,new_title=None):
    token=_plex_user_token()
    if not token: raise RuntimeError('Sign out of Plex and sign back in once to enable personal Plex playlists.')
    base=setting('plex_url','http://localhost:32400').rstrip('/'); machine=setting('plex_machine_id','').strip()
    if not machine: raise RuntimeError('Plex server identity is not configured.')
    headers={'X-Plex-Token':token,'Accept':'application/json'}
    check=requests.get(f'{base}/library/metadata/{int(item_id)}',headers=headers,timeout=12)
    if not check.ok: raise RuntimeError('Plex could not open this title for the signed-in user.')
    uri=f'server://{machine}/com.plexapp.plugins.library/library/metadata/{int(item_id)}'
    playlists=_plex_user_playlists(); existing=None
    if playlist_id: existing=next((x for x in playlists if str(x['id'])==str(playlist_id)),None)
    elif new_title:
        existing=next((x for x in playlists if x['title'].strip().lower()==new_title.strip().lower()),None)
    else:
        existing=next((x for x in playlists if x['title'].strip().lower()=='mycouch picks'),None); new_title='MyCouch Picks'
    if existing:
        pid=existing['id']; detail=requests.get(f'{base}/playlists/{pid}/items',headers=headers,timeout=12)
        if detail.ok and any(str(r.get('ratingKey') or '')==str(item_id) for r in _plex_playlist_container(detail.json())):
            return f"Already in {existing['title']}",pid,existing['title']
        added=requests.put(f'{base}/playlists/{pid}/items',headers=headers,params={'uri':uri},timeout=12)
        if not added.ok:
            verify=requests.get(f'{base}/playlists/{pid}/items',headers=headers,timeout=12)
            if not (verify.ok and any(str(r.get('ratingKey') or '')==str(item_id) for r in _plex_playlist_container(verify.json()))): added.raise_for_status()
        return f"Added to {existing['title']}",pid,existing['title']
    title=(new_title or 'MyCouch Picks').strip()[:120]
    if not title: raise RuntimeError('Enter a playlist name.')
    created=requests.post(base+'/playlists',headers=headers,params={'type':'video','title':title,'smart':'0','uri':uri},timeout=12)
    if not created.ok: created.raise_for_status()
    refreshed=_plex_user_playlists(); made=next((x for x in refreshed if x['title'].strip().lower()==title.lower()),None)
    return f'Added to new {title} playlist',(made or {}).get('id'),title

@app.post('/api/playlist/add')
def playlist_add_api():
    try:
        data=request.get_json(silent=True) or {}; item_id=int(data.get('item_id') or request.form.get('item_id') or 0)
        if item_id<=0: raise RuntimeError('Invalid Plex item.')
        message,pid,title=_add_to_playlist(item_id,data.get('playlist_id'),(data.get('new_title') or '').strip() or None)
        return jsonify({'ok':True,'message':message,'playlist_id':pid,'playlist_title':title,'playlist_url':url_for('my_playlist',playlist=pid) if pid else url_for('my_playlist')})
    except Exception as e: return jsonify({'ok':False,'message':'Could not add to Plex playlist: '+str(e)}),400

@app.post('/api/playlist/remove')
def playlist_remove_api():
    try:
        data=request.get_json(silent=True) or {}; item_id=int(data.get('item_id') or 0); playlist_id=str(data.get('playlist_id') or '')
        if item_id<=0 or not playlist_id: raise RuntimeError('Invalid playlist item.')
        playlist,items=_playlist_data(playlist_id); match=next((r for r in items if str(r.get('ratingKey') or '')==str(item_id)),None)
        if not match: return jsonify({'ok':True,'message':f"Already removed from {playlist['title']}."})
        playlist_item_id=match.get('playlistItemID') or match.get('playlistItemId')
        if not playlist_item_id: raise RuntimeError('Plex did not return a playlist item identifier.')
        token=_plex_user_token(); base=setting('plex_url','http://localhost:32400').rstrip('/'); headers={'X-Plex-Token':token,'Accept':'application/json'}
        removed=requests.delete(f'{base}/playlists/{playlist_id}/items/{playlist_item_id}',headers=headers,timeout=12)
        if not removed.ok:
            _p,verify=_playlist_data(playlist_id)
            if any(str(r.get('ratingKey') or '')==str(item_id) for r in verify): removed.raise_for_status()
        return jsonify({'ok':True,'message':f"Removed from {playlist['title']}."})
    except Exception as e: return jsonify({'ok':False,'message':'Could not remove from Plex playlist: '+str(e)}),400

@app.post('/api/smart-playlists')
def smart_playlist_create_api():
    try:
        data=request.get_json(silent=True) or {}; name=(data.get('name') or '').strip()[:120]; query=(data.get('query') or '').strip()[:500] or None
        media_type=data.get('media_type') or 'movie'; rule=data.get('rule') or ('search' if query else 'unwatched'); sync=bool(data.get('sync'))
        if not name: raise RuntimeError('Enter a smart list name.')
        if query: media_type='movie'; rule='search'
        elif media_type not in ('movie','show') or rule not in ('unwatched','new30','rated-unwatched','recent'): raise RuntimeError('Invalid smart list rule.')
        c=config(); c.execute('insert into smart_playlists(owner_key,name,media_type,rule,query,created_at) values(?,?,?,?,?,?)',(_smart_search_owner_key(),name,media_type,rule,query,int(time.time()))); sid=c.execute('select last_insert_rowid()').fetchone()[0]; c.commit(); row=c.execute('select * from smart_playlists where id=?',(sid,)).fetchone(); c.close()
        message='Smart List created.'
        if sync:
            pid,count=_sync_smart_playlist_row(row); message=f'Smart List created and synced {count} titles to Plex.'
        return jsonify({'ok':True,'id':sid,'message':message,'url':url_for('my_playlist',smart=sid)})
    except Exception as e: return jsonify({'ok':False,'message':str(e)}),400

@app.post('/api/smart-playlists/<int:smart_id>/sync')
def smart_playlist_sync_api(smart_id):
    try:
        owner=_smart_search_owner_key(); c=config(); row=c.execute('select * from smart_playlists where id=? and owner_key=?',(smart_id,owner)).fetchone(); c.close()
        if not row: raise RuntimeError('Smart List not found.')
        pid,count=_sync_smart_playlist_row(row)
        return jsonify({'ok':True,'message':f'Synced {count} titles to Plex.','playlist_id':pid})
    except Exception as e: return jsonify({'ok':False,'message':str(e)}),400

@app.post('/api/smart-playlists/<int:smart_id>/stop-sync')
def smart_playlist_stop_sync_api(smart_id):
    try:
        owner=_smart_search_owner_key(); c=config(); c.execute('update smart_playlists set sync_enabled=0 where id=? and owner_key=?',(smart_id,owner)); c.commit(); c.close()
        return jsonify({'ok':True,'message':'Automatic Plex sync stopped. The Plex playlist has been left in place.'})
    except Exception as e: return jsonify({'ok':False,'message':str(e)}),400

@app.post('/tonight/playlist/add')
def tonight_playlist_add():
    try:
        item_id=int(request.form.get('item_id') or 0)
        if item_id<=0: raise RuntimeError('Invalid movie.')
        _add_to_playlist(item_id,new_title='MyCouch Picks'); flash('Added to MyCouch Picks','success')
    except Exception as e: flash('Could not add to Plex playlist: '+str(e),'danger')
    mode=(request.form.get('mode') or '').strip().lower()
    return redirect(url_for('tonight_on_mycouch',mode=mode if mode in TONIGHT_MODES else 'surprise'))

@app.get('/tonight')
def tonight_on_mycouch():
    mode=(request.args.get('mode') or '').strip().lower()
    if request.args.get('reset')=='1': session.pop('tonight_seen',None)
    picks=_tonight_candidates(mode,3) if mode in TONIGHT_MODES else []
    return render_template('tonight.html',modes=TONIGHT_MODES,mode=mode,picks=picks,cache_ready=cache_ready())

@app.get('/smart-search')
def smart_search():
    q=(request.args.get('q') or '').strip()[:500]; owner_key=_smart_search_owner_key()
    show_closest=(request.args.get('closest') or '')=='1'
    if q: _remember_smart_search(q,owner_key)
    results=_lexical_smart_search(q,strict=not show_closest) if q and cache_ready() else []
    interpretation=_smart_search_interpretation(q) if q else []
    closest_relaxation=_closest_relaxation(results) if show_closest else None
    return render_template('smart_search.html',q=q,results=results,search_history=_smart_search_history(owner_key=owner_key),
                           interpretation=interpretation,show_closest=show_closest,closest_relaxation=closest_relaxation,people_ready=_cache_has_people())

@app.post('/smart-search/history/clear')
def smart_search_history_clear():
    owner_key=_smart_search_owner_key(); c=config(); c.execute('delete from smart_search_history where owner_key=?',(owner_key,)); c.commit(); c.close()
    flash('Smart Search history cleared.','success')
    return redirect(url_for('smart_search'))

@app.get('/smart-search/poster/<int:item_id>')
def smart_search_poster(item_id):
    # Only fixed sizes are accepted; never proxy a browser-supplied URL.
    width=684 if request.args.get('size')=='detail' else 342
    base=setting('plex_url','http://localhost:32400').rstrip('/')
    token=_plex_token()
    if not token: abort(404)
    def resized(current_id):
        art=requests.get(base+'/photo/:/transcode',params={
            'url':f'/library/metadata/{current_id}/thumb',
            'width':width,'height':width*3//2,'minSize':1,'upscale':0
        },headers={'X-Plex-Token':token,'Accept':'image/*'},timeout=10,allow_redirects=False)
        ctype=(art.headers.get('Content-Type') or '').split(';',1)[0].lower()
        if not art.ok or not art.content or ctype not in ('image/jpeg','image/png','image/webp','image/gif'):
            return None
        return art.content,ctype
    try:
        poster=resized(item_id)
        if not poster and cache_ready():
            c=config()
            try:
                identities=[dict(row) for row in c.execute('select kind,item_id,title,year,current_item_id from tautulli_media_identity where item_id=?',(item_id,))]
            finally: c.close()
            for ident in identities:
                resolved=_resolve_tautulli_item(ident['kind'],item_id,identities={(ident['kind'],item_id):ident},local_only=True)
                if resolved and int(resolved['current_id'])!=item_id:
                    poster=resized(int(resolved['current_id']))
                    if poster: break
    except requests.RequestException:
        abort(404)
    if not poster: abort(404)
    resp=Response(poster[0],mimetype=poster[1])
    resp.headers['Cache-Control']='private, max-age=86400'
    resp.headers['Vary']='Cookie'
    return resp


def _dashboard_library_summary():
    """Cheap aggregate queries for the dashboard; avoid hydrating every movie/show."""
    c=cache_conn()
    try:
        m=c.execute('select count(*) n,coalesce(sum(size_gb),0) gb from movies').fetchone()
        t=c.execute('select count(*) n,coalesce(sum(size_gb),0) gb from shows').fetchone()
        old=c.execute('select count(*) n,coalesce(sum(size_gb),0) gb from shows where watched_episodes=0 and age>=3 and title<>?',('Star Trek: The Next Generation',)).fetchone()
        large=c.execute("select count(*) n,coalesce(sum(size_gb),0) gb from movies where resolution='720p' and codec='h264' and size_gb>=4").fetchone()
        ineff=c.execute('select count(*) n,coalesce(sum(size_gb),0) gb from shows where gbph>=1.5 and title<>?',('Star Trek: The Next Generation',)).fetchone()
        total_gb=float(m['gb'] or 0)+float(t['gb'] or 0)
        return {'movie_count':m['n'],'movie_tb':round(m['gb']/1024,2),'tv_count':t['n'],'tv_tb':round(t['gb']/1024,2),
                'library_tb':round(total_gb/1024,2),'old_count':old['n'],'old_tb':round(old['gb']/1024,2),'large_count':large['n'],'large_tb':round(large['gb']/1024,2),
                'ineff_count':ineff['n'],'ineff_tb':round(ineff['gb']/1024,2)}
    finally: c.close()

def _dashboard_recently_added(limit=6):
    """Newest cached Plex movies/shows, using the same cache that powers Movies and TV."""
    c=cache_conn()
    try:
        rows=c.execute("""
            select 'movie' kind,metadata_id item_id,title,year,added_at from movies
            union all
            select 'tv' kind,show_id item_id,title,year,added_at from shows
            order by added_at desc limit ?
        """,(limit,)).fetchall()
        return [dict(r) for r in rows]
    finally: c.close()

def _normalise_media_title(value):
    """Normalise punctuation/spacing differences between Tautulli and the Plex cache."""
    value=(value or '').casefold().replace('&',' and ')
    return ''.join(ch for ch in value if ch.isalnum())

def _plex_item_exists(item_id, max_age=300):
    """Check whether a ratingKey still exists on the live Plex server.

    The local MyCouch cache can outlive a Plex ratingKey. Cache the answer briefly so
    historical dashboard rows do not add repeated Plex requests on every render.
    Returns True/False when Plex answers, or None when Plex cannot be reached.
    """
    try: item_id=int(item_id)
    except (TypeError,ValueError): return False
    now=time.time(); cached=PLEX_ITEM_VALIDITY.get(item_id)
    if cached and now-cached[0] < max_age: return cached[1]
    base=setting('plex_url','http://localhost:32400').rstrip('/'); token=_plex_token()
    if not token: return None
    try:
        r=requests.get(f'{base}/library/metadata/{item_id}',headers={'X-Plex-Token':token,'Accept':'application/json'},timeout=10)
        if r.status_code==404:
            PLEX_ITEM_VALIDITY[item_id]=(now,False); return False
        if r.ok:
            PLEX_ITEM_VALIDITY[item_id]=(now,True); return True
        return None
    except requests.RequestException:
        return None

def _save_tautulli_current_id(kind,item_id,current_id):
    """Remember a successful relink so future dashboard loads do not need to rematch it."""
    c=config()
    try:
        c.execute('update tautulli_media_identity set current_item_id=?,updated_at=current_timestamp where kind=? and item_id=?',(current_id,kind,item_id))
        c.commit()
    finally: c.close()

def _resolve_tautulli_item(kind,item_id,cc=None,identities=None,local_only=False):
    """Resolve a historical Tautulli ratingKey to the current local Plex cache item.

    Exact IDs are preferred. Historical IDs are then resolved from the saved identity.
    Matching tolerates punctuation/spacing differences (for example apostrophes, colons,
    ampersands) but only accepts one unique current Plex item, with year preferred.
    """
    own_cc=cc is None
    if own_cc: cc=cache_conn()
    try:
        table,idcol=('movies','metadata_id') if kind=='movie' else ('shows','show_id')
        item=cc.execute(f'select title,year,{idcol} current_id from {table} where {idcol}=? limit 1',(item_id,)).fetchone()
        # A row in auditor-cache.db is not proof that the ratingKey still exists in Plex.
        # This is the key v2.9.14.3 fix: stale cache rows must flow through historical
        # title/year relinking instead of being accepted as current IDs.
        if item:
            live=None if local_only else _plex_item_exists(item_id)
            if live is True or live is None:
                return dict(item)
            print(f'[relink] {kind} cached item {item_id} is stale in Plex; attempting historical relink',flush=True)
        if identities is None:
            c=config()
            try:
                ident=c.execute('select title,year,current_item_id from tautulli_media_identity where kind=? and item_id=?',(kind,item_id)).fetchone()
            finally: c.close()
            ident=dict(ident) if ident else None
        else:
            ident=identities.get((kind,item_id))
        if not ident: return None
        current_id=ident.get('current_item_id')
        if current_id:
            item=cc.execute(f'select title,year,{idcol} current_id from {table} where {idcol}=? limit 1',(current_id,)).fetchone()
            if item: return dict(item)
        title=(ident.get('title') or '').strip(); year=ident.get('year')
        if not title: return None
        wanted=_normalise_media_title(title)
        # Pull a small candidate set by year first. Python normalization is intentionally
        # used here because SQLite lower/trim does not remove punctuation differences.
        if year:
            candidates=cc.execute(f'select title,year,{idcol} current_id from {table} where year=?',(year,)).fetchall()
        else:
            candidates=cc.execute(f'select title,year,{idcol} current_id from {table}').fetchall()
        matches=[dict(x) for x in candidates if _normalise_media_title(x['title'])==wanted]
        # If Tautulli's year is absent/wrong, allow a unique title-only match as a safe fallback.
        if not matches and year:
            candidates=cc.execute(f'select title,year,{idcol} current_id from {table}').fetchall()
            matches=[dict(x) for x in candidates if _normalise_media_title(x['title'])==wanted]
        # Deduplicate cache rows, then discard candidates Plex confirms are stale.
        # If Plex is temporarily unreachable, keep unknown candidates rather than breaking
        # an otherwise usable local dashboard.
        unique={int(x['current_id']):x for x in matches if x.get('current_id') is not None}
        live_unique={}
        for cid,x in unique.items():
            live=None if local_only else _plex_item_exists(cid)
            if live is not False: live_unique[cid]=x
        if live_unique: unique=live_unique
        if len(unique)==1:
            found=next(iter(unique.values()))
            if found['current_id'] != item_id and not local_only:
                _save_tautulli_current_id(kind,item_id,found['current_id'])
                if identities is not None and (kind,item_id) in identities:
                    identities[(kind,item_id)]['current_item_id']=found['current_id']
                print(f'[relink] {kind} historical item {item_id} -> current Plex item {found["current_id"]}: {found["title"]} ({found["year"] or "unknown year"})',flush=True)
            return found
        if len(unique)>1:
            print(f'[relink] {kind} historical item {item_id}: ambiguous current match for {title!r} ({year or "unknown year"})',flush=True)
        else:
            print(f'[relink] {kind} historical item {item_id}: no current match for {title!r} ({year or "unknown year"})',flush=True)
        return None
    finally:
        if own_cc: cc.close()

def _dashboard_recently_watched(limit=6):
    """Latest unique Tautulli titles, relinked to current Plex IDs for details/artwork."""
    c=config()
    try:
        # Fetch extra rows because removed historical titles may be skipped.
        rows=c.execute("""
            select kind,item_id,max(watched_at) watched_at,count(*) plays
            from tautulli_history where item_id is not null
            group by kind,item_id order by watched_at desc limit ?
        """,(max(limit*4,24),)).fetchall()
        identities={(r['kind'],r['item_id']):dict(r) for r in c.execute('select kind,item_id,title,year,current_item_id from tautulli_media_identity')}
    finally: c.close()
    if not rows: return []
    cc=cache_conn(); out=[]; seen=set()
    try:
        for r in rows:
            item=_resolve_tautulli_item(r['kind'],r['item_id'],cc=cc,identities=identities,local_only=True)
            if not item: continue
            current_id=item['current_id']; key=(r['kind'],current_id)
            if key in seen: continue
            seen.add(key)
            out.append({'kind':r['kind'],'item_id':current_id,'historical_item_id':r['item_id'],'title':item['title'],'year':item['year'],'watched_at':r['watched_at'],'plays':r['plays']})
            if len(out)>=limit: break
        return out
    finally: cc.close()

def _dashboard_user_count():
    c=config()
    try:
        return c.execute("select count(distinct user) n from tautulli_history where trim(coalesce(user,''))<>''").fetchone()['n']
    finally: c.close()

# Uptime Kuma service-status integration (v2.9.19.2)
KUMA_STATUS_CACHE={'at':0,'data':None}

def _prometheus_labels(text):
    out={}
    for m in re.finditer(r'(\w+)=\"((?:\\.|[^\"\\])*)\"',text or ''):
        value=m.group(2).replace('\\\\\"','\"').replace('\\\\\\\\','\\\\')
        out[m.group(1)]=value
    return out

def _service_group(name, monitor_type=''):
    n=(name or '').lower()
    if n.endswith(' - external') or 'external' in n: return 'External Services'
    if any(x in n for x in ('sonarr','radarr','prowlarr','bazarr')): return 'Media Automation'
    if any(x in n for x in ('docker laptop','server host','host')) or monitor_type=='ping': return 'Infrastructure'
    if any(x in n for x in ('plex','mycouch')): return 'Media Services'
    if any(x in n for x in ('jellyfin','tautulli','portainer','seerr','kavita','tunarr','uptime kuma')): return 'Docker Services'
    return 'Other Services'

def _kuma_metrics(force=False):
    now=time.time()
    if not force and KUMA_STATUS_CACHE.get('data') is not None and now-KUMA_STATUS_CACHE.get('at',0)<15:
        return KUMA_STATUS_CACHE['data']
    base=setting('uptime_kuma_url','http://192.168.1.200:3001').strip().rstrip('/')
    key=setting('uptime_kuma_api_key','').strip()
    if not base or not key:
        raise RuntimeError('Uptime Kuma is not configured yet.')
    token=base64.b64encode(('mycouch:'+key).encode('utf-8')).decode('ascii')
    req=urllib.request.Request(base+'/metrics',headers={'Authorization':'Basic '+token,'Accept':'text/plain','User-Agent':'MyCouch/'+APP_VERSION})
    with urllib.request.urlopen(req,timeout=8) as r:
        text=r.read().decode('utf-8','replace')
    statuses={}; response_times={}
    for line in text.splitlines():
        if not line or line.startswith('#'): continue
        m=re.match(r'^(monitor_status|monitor_response_time)\{(.*)\}\s+(-?[0-9.]+)',line)
        if not m: continue
        metric,label_text,value=m.groups(); labels=_prometheus_labels(label_text)
        name=labels.get('monitor_name') or labels.get('name')
        if not name: continue
        if (labels.get('monitor_type') or '').lower()=='group': continue
        monitor_id=str(labels.get('monitor_id') or '')
        metric_key=monitor_id or name
        if metric=='monitor_status': statuses[metric_key]={'id':monitor_id,'name':name,'type':labels.get('monitor_type',''),'value':int(float(value))}
        else: response_times[metric_key]=float(value)
    hidden_ids={x.strip() for x in setting('uptime_kuma_hidden_monitor_ids','').split(',') if x.strip()}
    services=[]
    state_names={0:'Down',1:'Up',2:'Pending',3:'Maintenance'}
    for metric_key,item in statuses.items():
        if item.get('id') and item['id'] in hidden_ids: continue
        name=item['name']; value=item['value']; state=state_names.get(value,'Unknown')
        services.append({'id':item.get('id',''),'name':name,'status':state,'status_code':value,'response_ms':response_times.get(metric_key),'group':_service_group(name,item.get('type',''))})
    order={'Down':0,'Pending':1,'Maintenance':2,'Unknown':3,'Up':4}
    services.sort(key=lambda x:(order.get(x['status'],9),x['name'].lower()))
    result={'services':services,'checked_at':int(now),'source_url':base}
    KUMA_STATUS_CACHE.update(at=now,data=result)
    return result

@app.get('/services')
def services():
    data=None; error=''
    try: data=_kuma_metrics()
    except Exception as e: error=str(e)
    services=(data or {}).get('services',[])
    groups=[]
    for group_name in ('Media Services','Media Automation','Docker Services','Infrastructure','External Services','Other Services'):
        items=[x for x in services if x['group']==group_name]
        if items: groups.append({'name':group_name,'items':items})
    up=sum(1 for x in services if x['status']=='Up'); down=sum(1 for x in services if x['status']=='Down')
    pending=sum(1 for x in services if x['status'] in ('Pending','Unknown')); maintenance=sum(1 for x in services if x['status']=='Maintenance')
    return render_template('services.html',groups=groups,total=len(services),up=up,down=down,pending=pending,maintenance=maintenance,error=error,checked_at=(data or {}).get('checked_at'))


@app.post('/uptime-kuma/hide-monitor')
def uptime_kuma_hide_monitor():
    monitor_id=(request.form.get('monitor_id') or '').strip()
    if monitor_id and monitor_id.isdigit():
        hidden={x.strip() for x in setting('uptime_kuma_hidden_monitor_ids','').split(',') if x.strip()}
        hidden.add(monitor_id)
        set_setting('uptime_kuma_hidden_monitor_ids',','.join(sorted(hidden,key=int)))
        KUMA_STATUS_CACHE.update(at=0,data=None)
        flash('Service hidden from MyCouch. Uptime Kuma history was not changed.','success')
    return redirect(url_for('services'))

@app.get('/api/services/status')
def services_status_api():
    try:
        data=_kuma_metrics(); return jsonify({'ok':True,**data})
    except Exception as e:
        return jsonify({'ok':False,'message':str(e)}),503

@app.route('/')
def dashboard():
    started=time.perf_counter()
    if not has_plex_access(): return render_template('landing.html')
    if not cache_ready(): return render_template('no_cache.html',db=get_db_path())
    html=render_template('dashboard.html',review_count=len(review_ids('movie'))+len(review_ids('tv')),cache=cache_meta())
    return html,200,{'Server-Timing':f'total;dur={(time.perf_counter()-started)*1000:.1f}'}

_DASHBOARD_STATS_CACHE={}
_DASHBOARD_STATS_LOCK=threading.Lock()

@app.get('/api/dashboard/<section>')
def dashboard_section(section):
    if not has_plex_access(): abort(403)
    if not cache_ready(): abort(503)
    started=time.perf_counter()
    if section=='added':
        html=render_template('dashboard_added.html',recently_added=_dashboard_recently_added())
    elif section=='watched':
        html=render_template('dashboard_watched.html',recently_watched=_dashboard_recently_watched())
    elif section=='stats':
        try: days=int(request.args.get('activity_days','30'))
        except ValueError: days=30
        days=days if days in (0,7,30,90,365) else 30
        stats=None
        if setting('tautulli_authoritative','0')=='1':
            with _DASHBOARD_STATS_LOCK:
                entry=_DASHBOARD_STATS_CACHE.get(days)
                if entry is None or time.monotonic()-entry[0]>=300:
                    entry=(time.monotonic(),tautulli_dashboard_stats(days))
                    _DASHBOARD_STATS_CACHE[days]=entry
                stats=entry[1]
        html=render_template('dashboard_stats.html',stats=stats,tautulli_last_sync=setting('tautulli_last_sync','Never'))
    else: abort(404)
    return html,200,{'Server-Timing':f'{section};dur={(time.perf_counter()-started)*1000:.1f}','Cache-Control':'private, no-store'}


@app.route('/cleanup')
def cleanup():
    if not cache_ready(): return render_template('no_cache.html',db=get_db_path())
    ms=movies(); tv=shows()
    old_tv=[x for x in tv if not x['protected'] and x['watched_episodes']==0 and x['age']>=3]
    inefficient=[x for x in tv if not x['protected'] and x['gbph']>=1.5]
    large720=[x for x in ms if x['resolution']=='720p' and x['codec']=='h264' and x['size_gb']>=4]
    old_movies=[x for x in ms if not x['protected'] and not x['watched'] and x['age']>=3]
    return render_template('cleanup.html',old_tv=old_tv,ineff=inefficient,large720=large720,old_movies=old_movies,
                           summary=_dashboard_library_summary(),user_count=_dashboard_user_count(),
                           review_count=len(review_ids('movie'))+len(review_ids('tv')),cache=cache_meta())

def _page_args():
    try: page=max(1,int(request.args.get('page','1')))
    except ValueError: page=1
    try: per_page=int(request.args.get('per_page','100'))
    except ValueError: per_page=100
    per_page=per_page if per_page in (50,100,200) else 100
    return page,per_page

def _mark_alternate_matches(rows, table, idcol, kind):
    # An unmatched Plex item may be an alternate/special edition of a title that
    # *is* managed by Arr.  We only label it Alternate / duplicate when another
    # Plex row with the exact same title + year has an exact-path Arr match.
    pending=[r for r in rows if not r.get('arr')]
    if not pending: return rows
    c=cache_conn(); c.execute('attach database ? as cfg',(os.path.abspath(CONFIG_DB),))
    sql=f'''select 1 from {table} sibling
            join cfg.arr_matches am on am.kind=? and am.item_id=sibling.{idcol}
            where sibling.{idcol}<>?
              and lower(sibling.title)=lower(?)
              and coalesce(sibling.year,0)=coalesce(?,0)
            limit 1'''
    for r in pending:
        r['arr_status']='alternate' if c.execute(sql,(kind,r[idcol],r['title'],r.get('year'))).fetchone() else 'unmatched'
    c.close(); return rows

def _enrich_movies(rows):
    prot=protected_set('movie'); rev=review_ids('movie'); matches=arr_matches('movie'); activity=tautulli_activity('movie'); base=setting('radarr_url','http://localhost:7878').rstrip('/')
    for r in rows:
        r['protected']=r['title'] in prot; r['review']=r['metadata_id'] in rev; r['tautulli']=activity.get(r['metadata_id']); r['arr']=matches.get(r['metadata_id']); r['arr_url']=(base+'/movie/'+r['arr']['title_slug']) if r['arr'] and r['arr'].get('title_slug') else None; r['arr_status']='matched' if r['arr'] else 'unmatched'
    return _mark_alternate_matches(rows,'movies','metadata_id','movie')

def _enrich_shows(rows):
    prot=protected_set('tv')|{'Star Trek: The Next Generation'}; rev=review_ids('tv'); matches=arr_matches('tv'); activity=tautulli_activity('tv'); base=setting('sonarr_url','http://localhost:7879').rstrip('/')
    for r in rows:
        r['protected']=r['title'] in prot; r['review']=r['show_id'] in rev; r['tautulli']=activity.get(r['show_id']); r['arr']=matches.get(r['show_id']); r['arr_url']=(base+'/series/'+r['arr']['title_slug']) if r['arr'] and r['arr'].get('title_slug') else None; r['arr_status']='matched' if r['arr'] else 'unmatched'
    return _mark_alternate_matches(rows,'shows','show_id','tv')

def _paged_cache(table, idcol, allowed_sort, default_sort, filt, term, kind):
    page,per_page=_page_args(); sort=request.args.get('sort',default_sort); direction=request.args.get('dir','desc').lower()
    sort=sort if sort in allowed_sort else default_sort; direction='asc' if direction=='asc' else 'desc'
    where=[]; args=[]
    if term:
        where.append('title like ?'); args.append('%'+term+'%')
    if table=='movies':
        if filt=='old_unwatched': where += ['watched=0','age>=3']
        elif filt=='large720': where += ["resolution='720p'","codec='h264'",'size_gb>=4']
        elif filt=='8gb720': where += ["resolution='720p'","codec='h264'",'size_gb>=8']
    else:
        if filt=='old_unwatched': where += ['watched_episodes=0','age>=3']
        elif filt=='inefficient': where += ['gbph>=1.5']
        elif filt=='large_unwatched': where += ['watched_episodes=0','size_gb>=20']
    # Review queue is tiny; constrain it in SQLite rather than loading the whole cache.
    if filt=='review':
        ids=sorted(review_ids(kind))
        if not ids: where.append('1=0')
        else:
            where.append(idcol+' in ('+','.join('?' for _ in ids)+')'); args.extend(ids)
    # Arr match filters use the local auditor DB directly, so even a 7,000+ movie
    # library stays server-side and does not hit SQLite's parameter limit.
    matched_sql=f"exists (select 1 from cfg.arr_matches am where am.kind=? and am.item_id={table}.{idcol})"
    sibling_sql=f"exists (select 1 from {table} sibling join cfg.arr_matches am2 on am2.kind=? and am2.item_id=sibling.{idcol} where sibling.{idcol}<>{table}.{idcol} and lower(sibling.title)=lower({table}.title) and coalesce(sibling.year,0)=coalesce({table}.year,0))"
    if filt=='matched':
        where.append(matched_sql); args.append(kind)
    elif filt=='unmatched':
        where.append('not '+matched_sql); args.append(kind)
    elif filt=='alternate':
        where += ['not '+matched_sql, sibling_sql]; args += [kind,kind]
    elif filt=='not_in_arr':
        where += ['not '+matched_sql, 'not '+sibling_sql]; args += [kind,kind]
    # Tautulli activity filters are based on all Plex users, not the single-account Plex watched flag.
    if filt=='tautulli_never':
        where.append(f'not exists (select 1 from cfg.tautulli_activity ta where ta.kind=? and ta.item_id={table}.{idcol} and ta.plays>0)'); args.append(kind)
    elif filt in ('tautulli_1y','tautulli_2y'):
        cutoff=int(time.time()-(365 if filt=='tautulli_1y' else 730)*86400)
        where.append(f'not exists (select 1 from cfg.tautulli_activity ta where ta.kind=? and ta.item_id={table}.{idcol} and ta.plays>0 and ta.last_watched>=?)'); args += [kind,cutoff]
    # Popularity filters use the detailed play-history cache. They keep the existing list UI
    # but rank the selected period by aggregate play count.
    popularity_days={'popular_7':7,'popular_30':30,'popular_90':90,'popular_365':365,'popular_all':0}
    popularity_expr=None
    if filt in popularity_days:
        days=popularity_days[filt]; cutoff=0 if days==0 else int(time.time()-days*86400)
        popularity_expr=f'(select count(*) from cfg.tautulli_history th where th.kind=\'{kind}\' and th.item_id={table}.{idcol} and th.watched_at>={cutoff})'
        where.append(popularity_expr+' > 0')
        sort='plays'; direction='desc'
    # Protected exclusions for cleanup filters. TNG is always protected.
    if filt in ('old_unwatched','large720','8gb720','inefficient','large_unwatched'):
        titles=sorted(protected_set(kind) | ({'Star Trek: The Next Generation'} if kind=='tv' else set()))
        if titles:
            where.append('title not in ('+','.join('?' for _ in titles)+')'); args.extend(titles)
    clause=(' where '+' and '.join(where)) if where else ''
    c=cache_conn()
    # Attach the small local settings DB for Matched/Unmatched filters.
    # Use the native Windows filename here. ATTACH does not reliably interpret
    # a parameterised file: URI on Windows, which caused /movies and /tv to 500.
    # These page queries are SELECT-only; application writes still use config_conn().
    c.execute("attach database ? as cfg", (os.path.abspath(CONFIG_DB),))
    summary=c.execute(f'select count(*) n,coalesce(sum(size_gb),0) gb from {table}'+clause,args).fetchone()
    pages=max(1,(summary['n']+per_page-1)//per_page); page=min(page,pages); offset=(page-1)*per_page
    sort_expr = (popularity_expr if sort=='plays' and popularity_expr else (f"(select coalesce(ta.plays,0) from cfg.tautulli_activity ta where ta.kind='{kind}' and ta.item_id={table}.{idcol})" if sort=='plays' else ('title COLLATE "NATURAL"' if sort=='title' else sort)))
    plays_select = f", {sort_expr} as played_count" if sort=='plays' else ''
    rows=[dict(r) for r in c.execute(f'select {table}.*'+plays_select+f' from {table}'+clause+f' order by {sort_expr} {direction}, title COLLATE "NATURAL" asc limit ? offset ?',args+[per_page,offset]).fetchall()]
    c.close()
    return rows,dict(summary),page,pages,per_page,sort,direction

@app.route('/movies')
def movie_page():
    if not cache_ready(): return render_template('no_cache.html',db=get_db_path())
    filt=request.args.get('filter','all'); term=request.args.get('q','').strip()
    rows,summary,page,pages,per_page,key,direction=_paged_cache('movies','metadata_id',{'title','year','size_gb','age','resolution','codec','plays'},'size_gb',filt,term,'movie')
    _enrich_movies(rows)
    return render_template('movies.html',rows=rows,total=summary['n'],total_tb=round(summary['gb']/1024,2),page=page,pages=pages,per_page=per_page,filt=filt,qterm=term,sort=key,dir=direction)

@app.route('/tv')
def tv_page():
    if not cache_ready(): return render_template('no_cache.html',db=get_db_path())
    filt=request.args.get('filter','all'); term=request.args.get('q','').strip()
    rows,summary,page,pages,per_page,key,direction=_paged_cache('shows','show_id',{'title','year','episodes','pct','age','size_gb','gbph','sd','p720','p1080','plays'},'size_gb',filt,term,'tv')
    _enrich_shows(rows)
    return render_template('tv.html',rows=rows,total=summary['n'],total_tb=round(summary['gb']/1024,2),page=page,pages=pages,per_page=per_page,filt=filt,qterm=term,sort=key,dir=direction)

@app.route('/movie/<int:item_id>')
def movie_detail(item_id):
    rows=qcache('select * from movies where metadata_id=? order by size_gb desc',(item_id,))
    if not rows: abort(404)
    _enrich_movies(rows)
    m=rows[0]
    m['plex_url']=_plex_web_link(item_id)
    m['genre_list']=_clean_genres(m.get('genres'))
    m['runtime_minutes']=round((m.get('duration') or 0)/60000) if (m.get('duration') or 0) > 10000 else round((m.get('duration') or 0)/60)
    m['runtime_display']=_runtime_display(m['runtime_minutes'])
    m['actor_list']=_split_people(m.get('actors'))[:12]; m['director_list']=_split_people(m.get('directors'))[:6]
    return render_template('movie_detail.html',m=m,versions=rows,total_gb=round(sum(x['size_gb'] for x in rows),2))

@app.route('/show/<int:item_id>')
def show_detail(item_id):
    rows=qcache('select * from shows where show_id=?',(item_id,))
    if not rows: abort(404)
    _enrich_shows(rows); s=rows[0]
    s['plex_url']=_plex_web_link(item_id)
    eps=qcache('select * from episodes where show_id=? order by season,episode',(item_id,))
    seasons=len({e['season'] for e in eps if e.get('season') is not None})
    watched=sum(1 for e in eps if e.get('watched'))
    return render_template('show_detail.html',s=s,episodes=eps,seasons=seasons,watched=watched)

def _cache_columns(table):
    c=cache_conn()
    try: return {r['name'] for r in c.execute(f'pragma table_info({table})').fetchall()}
    finally: c.close()

@app.get('/api/media-preview/<kind>/<int:item_id>')
def media_preview_api(kind,item_id):
    """One fast local preview endpoint used by every movie/show link in MyCouch."""
    if kind not in ('movie','show') or not cache_ready(): abort(404)
    table,idcol,activity_kind=('movies','metadata_id','movie') if kind=='movie' else ('shows','show_id','tv')
    rows=qcache(f'select * from {table} where {idcol}=? limit 1',(item_id,))
    if not rows: abort(404)
    r=rows[0]; cols=_cache_columns(table)
    activity=tautulli_activity(activity_kind).get(item_id) or {}
    data={
        'kind':kind,'item_id':item_id,'title':r.get('title') or 'Unknown title','year':r.get('year'),
        'item_id':item_id,'poster_url':url_for('smart_search_poster',item_id=item_id),'details_url':f"/{kind}/{item_id}" if kind=='movie' else f"/show/{item_id}",
        'plex_url':_plex_web_link(item_id),'summary':r.get('summary','') if 'summary' in cols else '',
        'genres':_clean_genres(r.get('genres','')) if 'genres' in cols else [],
        'actors':_split_people(r.get('actors',''))[:6] if 'actors' in cols else [],
        'directors':_split_people(r.get('directors',''))[:4] if 'directors' in cols else [],
        'content_rating':r.get('content_rating','') if 'content_rating' in cols else '',
        'rating':r.get('rating') if 'rating' in cols else None,
        'plays':int(activity.get('plays') or 0),'last_watched':activity.get('last_watched') or None,
    }
    if kind=='movie':
        mins=round((r.get('duration') or 0)/60000) if (r.get('duration') or 0)>10000 else round((r.get('duration') or 0)/60)
        data.update(runtime=_runtime_display(mins),watched=bool(r.get('watched')))
    else:
        eps=int(r.get('episodes') or 0); watched=int(r.get('watched_episodes') or 0)
        seasons=qcache('select count(distinct season) n from episodes where show_id=? and season is not null',(item_id,))
        data.update(episodes=eps,watched_episodes=watched,seasons=int(seasons[0]['n'] if seasons else 0),progress=round(watched*100/eps) if eps else 0)
    return data

@app.post('/protect')
def protect():
    kind=request.form['kind']; title=request.form['title']; action=request.form.get('action','protect'); c=config()
    if action=='unprotect': c.execute('delete from protected where kind=? and title=?',(kind,title))
    else: c.execute('insert or replace into protected(kind,title,note) values(?,?,?)',(kind,title,request.form.get('note','')))
    c.commit(); c.close(); return redirect(request.referrer or url_for('dashboard'))

@app.post('/review')
def review():
    kind=request.form['kind']; item_id=int(request.form['item_id']); title=request.form['title']; action=request.form.get('action','add'); c=config()
    if action=='remove': c.execute('delete from review where kind=? and item_id=?',(kind,item_id))
    else: c.execute('insert or replace into review(kind,item_id,title,action,note) values(?,?,?,?,?)',(kind,item_id,title,'review',request.form.get('note','')))
    c.commit(); c.close(); return redirect(request.referrer or url_for('review_page'))

@app.route('/review')
def review_page():
    c=config(); rows=[dict(r) for r in c.execute('select * from review order by added_at desc')]; c.close(); ms={x['metadata_id']:x for x in movies()}; ts={x['show_id']:x for x in shows()}
    for r in rows: r['data']=ms.get(r['item_id']) if r['kind']=='movie' else ts.get(r['item_id'])
    return render_template('review.html',rows=rows)

@app.route('/export/<kind>')
def export(kind):
    data=movies() if kind=='movies' else shows(); output=io.StringIO()
    if not data:return Response('',mimetype='text/csv')
    w=csv.DictWriter(output,fieldnames=data[0].keys()); w.writeheader(); w.writerows(data)
    return Response(output.getvalue(),mimetype='text/csv',headers={'Content-Disposition':f'attachment; filename={kind}.csv'})

@app.post('/refresh-cache')
def refresh_cache_route():
    if BUILD_STATUS.get('running'):
        return redirect(url_for('settings'))
    threading.Thread(target=refresh_worker,daemon=True).start()
    return redirect(url_for('settings',building='1'))

@app.get('/api/plex-backup-status')
def plex_backup_status():
    """Report the latest NAS backup without modifying the cache."""
    meta = cache_meta()
    cached_source = meta.get('source_db', '')
    backup_dir = os.environ.get('PLEX_BACKUP_DIR', '').strip()

    result = {
        'status': 'unknown',
        'cached_backup': os.path.basename(cached_source),
        'last_refreshed': meta.get('refreshed_at'),
        'latest_backup': None,
        'message': ''
    }

    if not backup_dir:
        result['status'] = 'manual'
        result['message'] = 'Manual Plex database mode'
        return jsonify(result)

    try:
        latest = discover_plex_backup()
        result['latest_backup'] = os.path.basename(latest)

        if not cached_source:
            result['status'] = 'update_available'
            result['message'] = 'Library cache needs building'
        elif latest == cached_source:
            result['status'] = 'current'
            result['message'] = 'Up to date'
        else:
            result['status'] = 'update_available'
            result['message'] = 'New backup available'

    except Exception as e:
        result['status'] = 'unavailable'
        result['message'] = 'NAS backup unavailable'
        result['error'] = str(e)

    return jsonify(result)

@app.get('/api/cache-status')
def cache_status_route():
    if BUILD_STATUS.get('started_at') and BUILD_STATUS.get('running'):
        BUILD_STATUS['elapsed']=round(time.time()-BUILD_STATUS['started_at'],1)
    return dict(BUILD_STATUS)

@app.get('/api/database-options')
def database_options():
    current=get_db_path()
    folder=os.path.dirname(current)
    try:
        names=[]
        for name in os.listdir(folder):
            full=os.path.join(folder,name)
            if not os.path.isfile(full):
                continue
            low=name.lower()
            if 'com.plexapp.plugins.library.db' not in low:
                continue
            try:
                st=os.stat(full)
                names.append({'name':name,'path':full,'size_mb':round(st.st_size/1024/1024,1),'modified':datetime.fromtimestamp(st.st_mtime).strftime('%Y-%m-%d %H:%M:%S'),'current':os.path.normcase(full)==os.path.normcase(current)})
            except OSError:
                pass
        names.sort(key=lambda x:x['modified'],reverse=True)
        return {'folder':folder,'databases':names}
    except Exception as e:
        return {'folder':folder,'databases':[],'error':str(e)},500

@app.post('/plex/use-live-db')
def plex_use_live_db():
    local=os.environ.get('LOCALAPPDATA','')
    path=os.path.join(local,'Plex Media Server','Plug-in Support','Databases','com.plexapp.plugins.library.db') if local else ''
    if not path or not os.path.exists(path):
        flash('Could not auto-detect the live Plex database for this Windows account. You can still select its path manually.','danger')
    else:
        try:
            c=source_conn(path); c.execute('select count(*) from library_sections').fetchone(); c.close(); set_setting('plex_db',path); flash('Live Plex database selected. Click Update Plex Now to build a safe snapshot and refresh the Auditor cache.','success')
        except Exception as e: flash('Found the live Plex database but could not open it: '+str(e),'danger')
    return redirect(url_for('settings'))

@app.post('/plex/schedule')
def plex_schedule():
    set_setting('plex_auto_enabled','1' if request.form.get('enabled')=='1' else '0')
    freq=request.form.get('frequency','daily'); set_setting('plex_auto_frequency',freq if freq in ('daily','6h','12h') else 'daily')
    t=request.form.get('time','03:00'); set_setting('plex_auto_time',t if len(t)==5 and t[2]==':' else '03:00')
    flash('Plex update schedule saved.','success'); return redirect(url_for('settings'))

@app.post('/plex/connection')
def plex_connection_save():
    set_setting('plex_url',(request.form.get('plex_url') or 'http://localhost:32400').strip().rstrip('/'))
    token=(request.form.get('plex_token') or '').strip()
    if token: set_setting('plex_token',token)
    try:
        base=setting('plex_url','http://localhost:32400'); tok=_plex_token()
        r=requests.get(base+'/identity',headers={'X-Plex-Token':tok,'Accept':'application/json'},timeout=15)
        if r.ok:
            try: machine=r.json().get('MediaContainer',{}).get('machineIdentifier')
            except Exception:
                m=re.search(r'machineIdentifier=["\']([^"\']+)',r.text); machine=m.group(1) if m else None
            if machine: set_setting('plex_machine_id',machine)
            flash('Plex connection saved and server identity detected.','success')
        else: flash('Plex settings saved, but the server identity test failed.','warning')
    except Exception as e: flash('Plex settings saved; connection test failed: '+str(e),'warning')
    return redirect(url_for('settings'))


# Seerr discovery foundation: administrator-only, read-only upstream calls.
def _seerr_url(value):
    from urllib.parse import urlsplit
    value=value.strip().rstrip('/')
    parsed=urlsplit(value)
    if parsed.scheme not in ('http','https') or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError('Enter a valid HTTP or HTTPS Seerr server URL.')
    if any(ch.isspace() for ch in value):
        raise ValueError('Invalid Seerr server URL.')
    return value

def _seerr_get(endpoint, params=None):
    if endpoint not in ('auth/me','discover/trending','search','user','request') and not re.fullmatch(r'(?:(movie|tv)/[1-9][0-9]{0,9}|user/[1-9][0-9]{0,9}/quota)',endpoint):
        raise ValueError('Unsupported discovery endpoint.')
    base=_seerr_url(setting('seerr_url',''))
    key=setting('seerr_api_key','')
    if not key:
        raise ValueError('Configure Seerr first.')
    with requests.Session() as client:
        client.trust_env=False
        response=client.get(base+'/api/v1/'+endpoint,params=params,
                            headers={'X-Api-Key':key,'Accept':'application/json'},
                            timeout=(3,10),allow_redirects=False)
        if response.status_code != 200:
            raise RuntimeError('Seerr returned HTTP '+str(response.status_code))
        return response.json()

def _seerr_matched_user(plex_id):
    matches=[]
    seen=set()
    for skip in range(0,10000,100):
        data=_seerr_get('user',{'take':100,'skip':skip})
        rows=data.get('results')
        if not isinstance(rows,list): raise ValueError('Unexpected user list')
        for row in rows:
            if not isinstance(row,dict): raise ValueError('Unexpected user')
            uid=row.get('id')
            if type(uid) is not int or uid<=0 or uid in seen: raise ValueError('Unexpected pagination')
            seen.add(uid)
            if str(row.get('plexId') or '')==plex_id: matches.append(row)
        total=(data.get('pageInfo') or {}).get('results')
        if type(total) is int and len(seen)>=total: break
        if not rows: break
    else: raise ValueError('User list limit exceeded')
    if len(matches)!=1: return None
    return matches[0]

@app.get('/api/seerr/account')
def seerr_account():
    if not has_plex_access(): abort(403)
    # Match only immutable Plex account IDs. Never match names or email addresses.
    plex_id=str(plex_user().get('id') or '')
    if not re.fullmatch(r'[1-9][0-9]{0,19}',plex_id):
        return jsonify(state='unverified')
    try:
        user=_seerr_matched_user(plex_id)
        if user is None: return jsonify(state='unverified')
        permissions=user.get('permissions')
        if type(permissions) is not int or permissions<0: return jsonify(state='unverified')
        quota=_seerr_get('user/'+str(user['id'])+'/quota')
        safe={}
        for kind in ('movie','tv'):
            row=quota.get(kind)
            if not isinstance(row,dict) or type(row.get('restricted')) is not bool: raise ValueError('Unexpected quota')
            safe[kind]={k:row[k] for k in ('limit','used','remaining','days','restricted') if type(row.get(k)) in (int,bool)}
        return jsonify(state='matched',permissions=permissions,quota=safe)
    except Exception:
        return jsonify(state='unavailable'),502

@app.post('/api/seerr/verify-session')
def seerr_verify_session():
    if not has_plex_access(): abort(403)
    def result(state, **fields):
        return jsonify(state=state,**fields),200,{'Cache-Control':'private, no-store'}
    profile=plex_user()
    plex_id=str(profile.get('id') or '')
    if not re.fullmatch(r'[1-9][0-9]{0,19}',plex_id): return result('unverified')
    token=_plex_user_token(profile)
    if not token: return result('sign_in_again')
    try:
        base=_seerr_url(setting('seerr_url',''))
        # Verify the saved token belongs to this exact Plex identity before forwarding.
        with requests.Session() as check:
            check.trust_env=False
            p=check.get('https://plex.tv/api/v2/user',headers={'X-Plex-Token':token,'Accept':'application/json'},timeout=(3,10),allow_redirects=False)
            if p.status_code!=200 or str(p.json().get('id') or '')!=plex_id:
                return result('sign_in_again')
        user=_seerr_matched_user(plex_id)
        if user is None: return result('unverified')
        expected=user['id']
        with requests.Session() as client:
            client.trust_env=False
            try:
                login=client.post(base+'/api/v1/auth/plex',json={'authToken':token},headers={'Accept':'application/json'},timeout=(3,15),allow_redirects=False)
                if login.status_code!=200 or login.json().get('id')!=expected or not client.cookies:
                    return result('authentication_failed')
                me=client.get(base+'/api/v1/auth/me',headers={'Accept':'application/json'},timeout=(3,10),allow_redirects=False)
                if me.status_code!=200: return result('authentication_failed')
                identity=me.json()
                if identity.get('id')!=expected or str(identity.get('plexId') or plex_id)!=plex_id:
                    return result('identity_mismatch')
                permissions=identity.get('permissions')
                if type(permissions) is not int or permissions<0 or permissions!=user.get('permissions'):
                    return result('permissions_mismatch')
                return result('verified',permissions=permissions)
            finally:
                if client.cookies:
                    try: client.post(base+'/api/v1/auth/logout',timeout=(3,5),allow_redirects=False)
                    except requests.RequestException: pass
    except Exception:
        return result('unavailable')

def _movie_requests_enabled():
    return bool(setting('seerr_movie_requests','0')=='1')

@app.post('/seerr/movie-requests')
def seerr_movie_toggle():
    if not is_admin(): abort(403)
    set_setting('seerr_movie_requests','1' if request.form.get('enabled')=='1' else '0')
    return redirect(url_for('settings'))

_MOVIE_REQUEST_LOCK=threading.Lock()

def _tv_requests_enabled():
    return bool(setting('seerr_tv_requests','0')=='1')

@app.post('/seerr/tv-requests')
def seerr_tv_toggle():
    if not is_admin(): abort(403)
    set_setting('seerr_tv_requests','1' if request.form.get('enabled')=='1' else '0')
    return redirect(url_for('settings'))

@app.post('/api/seerr/request/<kind>/<int:media_id>')
def seerr_movie_request(kind,media_id):
    if not has_plex_access(): abort(403)
    def result(state,code=200,**fields):
        return jsonify(state=state,**fields),code,{'Cache-Control':'private, no-store'}
    if kind not in ('movie','tv'): return result('invalid',400)
    enabled=_movie_requests_enabled if kind=='movie' else _tv_requests_enabled
    if not enabled(): return result('disabled',403)
    seasons=[]
    if kind=='tv':
        values=request.form.getlist('season')
        if not values or len(values)>100 or any(not re.fullmatch(r'[1-9][0-9]{0,3}',v) for v in values): return result('invalid_seasons',400)
        seasons=sorted(set(map(int,values)))
    if not 0<media_id<10000000000 or request.form.get('confirm')!='1': return result('invalid',400)
    profile=plex_user()
    plex_id=str(profile.get('id') or '')
    token=_plex_user_token(profile)
    if not token or not re.fullmatch(r'[1-9][0-9]{0,19}',plex_id): return result('sign_in_again',403)
    if not _MOVIE_REQUEST_LOCK.acquire(blocking=False): return result('busy',409)
    attempted=False
    try:
        base=_seerr_url(setting('seerr_url',''))
        with requests.Session() as check:
            check.trust_env=False
            p=check.get('https://plex.tv/api/v2/user',headers={'X-Plex-Token':token,'Accept':'application/json'},timeout=(3,10),allow_redirects=False)
            if p.status_code!=200 or str(p.json().get('id') or '')!=plex_id: return result('sign_in_again',403)
        allowed,_=_plex_account_has_server_access(token)
        if not allowed: return result('access_denied',403)
        user=_seerr_matched_user(plex_id)
        if user is None: return result('unverified',403)
        with requests.Session() as client:
            client.trust_env=False
            try:
                login=client.post(base+'/api/v1/auth/plex',json={'authToken':token},timeout=(3,15),allow_redirects=False)
                if login.status_code!=200 or login.json().get('id')!=user['id'] or not client.cookies: return result('authentication_failed',403)
                me=client.get(base+'/api/v1/auth/me',timeout=(3,10),allow_redirects=False)
                if me.status_code!=200: return result('authentication_failed',403)
                identity=me.json()
                permissions=identity.get('permissions')
                if identity.get('id')!=user['id'] or str(identity.get('plexId') or plex_id)!=plex_id or type(permissions) is not int or permissions<0 or permissions!=user.get('permissions'): return result('identity_mismatch',403)
                movie=client.get(base+'/api/v1/'+kind+'/'+str(media_id),timeout=(3,10),allow_redirects=False)
                if movie.status_code!=200: return result('unavailable',502)
                raw=movie.json()
                info=raw.get('mediaInfo') or {}
                payload={'mediaType':kind,'mediaId':media_id,'is4k':False}
                if kind=='movie':
                    if info.get('status',1)!=1 or info.get('requests'): return result('already_requested_or_available',409)
                else:
                    statuses={x.get('seasonNumber'):x.get('status') for x in info.get('seasons') or []}
                    pending={x.get('seasonNumber') for req in info.get('requests') or [] if req.get('status') in (1,2) for x in req.get('seasons') or []}
                    allowed={x.get('seasonNumber') for x in raw.get('seasons') or [] if statuses.get(x.get('seasonNumber'),1 if info.get('status',1)==1 else None)==1 and x.get('seasonNumber') not in pending}
                    if not set(seasons)<=allowed: return result('seasons_no_longer_available',409)
                    payload['seasons']=seasons
                if not enabled() or _seerr_url(setting('seerr_url',''))!=base: return result('disabled',403)
                attempted=True
                response=client.post(base+'/api/v1/request',json=payload,timeout=(3,20),allow_redirects=False)
                if response.status_code in (200,201):
                    data=response.json()
                    return result('submitted',request_status=data.get('status'))
                if response.status_code in (400,401,403,409,422,429): return result('rejected',409)
                return result('outcome_unknown',502)
            finally:
                if client.cookies:
                    try: client.post(base+'/api/v1/auth/logout',timeout=(3,5),allow_redirects=False)
                    except requests.RequestException: pass
    except Exception:
        return result('outcome_unknown' if attempted else 'unavailable',502)
    finally:
        _MOVIE_REQUEST_LOCK.release()

app.jinja_env.globals.update(movie_requests_enabled=_movie_requests_enabled,tv_requests_enabled=_tv_requests_enabled,request_admin=is_admin)

_REQUEST_ART_CACHE={}
_REQUEST_ART_LOCK=threading.Lock()

def _request_art(kind,mid):
    key=(setting('seerr_url',''),kind,mid)
    now=time.monotonic()
    with _REQUEST_ART_LOCK:
        cached=_REQUEST_ART_CACHE.get(key)
        if cached and now-cached[0]<3600: return cached[1]
    try:
        raw=_seerr_get(kind+'/'+str(mid))
        poster=raw.get('posterPath') or ''
        value=dict(title=raw.get('title') or raw.get('name') or '',year=(raw.get('releaseDate') or raw.get('firstAirDate') or '')[:4],poster=poster if re.fullmatch(r'/[A-Za-z0-9_-]+\.(?:jpg|png|webp)',poster) else '')
        with _REQUEST_ART_LOCK:
            if len(_REQUEST_ART_CACHE)>=1000: _REQUEST_ART_CACHE.clear()
            _REQUEST_ART_CACHE[key]=(now,value)
        return value
    except Exception: return {}

@app.get('/api/seerr/my-requests')
def seerr_my_requests():
    if not has_plex_access(): abort(403)
    try:
        plex_id=str(plex_user().get('id') or '')
        if not re.fullmatch(r'[1-9][0-9]{0,19}',plex_id): return jsonify(state='unverified'),403
        user=_seerr_matched_user(plex_id)
        if user is None: return jsonify(state='unverified'),403
        page=request.args.get('page','0')
        if not re.fullmatch(r'[0-9]{1,5}',page): return jsonify(state='invalid'),400
        skip=int(page)*12
        data=_seerr_get('request',{'take':12,'skip':skip,'requestedBy':user['id'],'sort':'added','filter':'all'})
        rows=[]
        for item in data['results']:
            if (item.get('requestedBy') or {}).get('id')!=user['id']: continue
            media=item.get('media') or {}
            kind=media.get('mediaType')
            mid=media.get('tmdbId')
            if kind not in ('movie','tv') or type(mid) is not int or not 0<mid<10000000000: continue
            rows.append(dict(kind=kind,id=mid,status=item.get('status'),media_status=media.get('status'),created=item.get('createdAt'),seasons=[x.get('seasonNumber') for x in item.get('seasons') or [] if type(x.get('seasonNumber')) is int]))
        return jsonify(state='matched',requests=rows,has_more=len(data['results'])>=12),200,{'Cache-Control':'private, no-store'}
    except Exception:
        return jsonify(state='unavailable'),502

@app.get('/api/seerr/request-art/<kind>/<int:mid>')
def seerr_request_art(kind,mid):
    if not has_plex_access(): abort(403)
    if kind not in ('movie','tv') or not 0<mid<10000000000: abort(404)
    return jsonify(_request_art(kind,mid)),200,{'Cache-Control':'private, max-age=300','Vary':'Cookie'}

@app.post('/seerr/save')
def seerr_save():
    if not is_admin(): abort(403)
    try:
        base=_seerr_url(request.form.get('seerr_url',''))
        region=request.form.get('seerr_region','NZ').strip().upper()
        if not re.fullmatch(r'[A-Z]{2}',region): raise ValueError('Use a two-letter region code.')
        key=request.form.get('seerr_api_key','').strip()
        if any(ch.isspace() for ch in key) or len(key)>512: raise ValueError('Invalid API key format.')
        if base != setting('seerr_url','') and not key and setting('seerr_api_key',''):
            raise ValueError('Re-enter the API key when changing the server URL.')
        c=config()
        try:
            values=[('seerr_url',base),('seerr_region',region)]
            if base!=setting('seerr_url','') or key: values.extend([('seerr_movie_requests','0'),('seerr_tv_requests','0')])
            if key: values.append(('seerr_api_key',key))
            c.executemany('insert or replace into settings(key,value) values(?,?)',values)
            c.commit()
        finally: c.close()
        flash('Seerr settings saved locally.','success')
    except ValueError as e: flash(str(e),'danger')
    return redirect(url_for('settings'))

@app.post('/seerr/test')
def seerr_test():
    if not is_admin(): abort(403)
    try:
        data=_seerr_get('discover/trending',{'page':1})
        if not isinstance(data,dict) or not isinstance(data.get('results'),list):
            raise RuntimeError('Unexpected discovery response.')
        flash('Seerr connected successfully · '+str(len(data['results']))+' trending results returned.','success')
    except Exception:
        flash('Seerr connection failed. Check the saved URL, API key and server connectivity.','danger')
    return redirect(url_for('settings'))


@app.get('/requests')
def request_page():
    started=time.perf_counter()
    if hasattr(g,'requests_timing'):
        g.requests_timing['gate']=(started-g.requests_started)*1000
    if not has_plex_access(): abort(403)
    checked=time.perf_counter()
    html=render_template('requests.html', detail=None)
    if hasattr(g,'requests_timing'):
        g.requests_timing['access']=(checked-started)*1000
        g.requests_timing['template']=(time.perf_counter()-checked)*1000
    return html

@app.get('/requests/<kind>/<int:media_id>')
def request_detail(kind,media_id):
    if not has_plex_access(): abort(403)
    if kind not in ('movie','tv') or not 0<media_id<10000000000: abort(404)
    try:
        raw=_seerr_get(f'{kind}/{media_id}',{'language':'en'})
        detail={k:raw.get(k) for k in ('title','name','overview','releaseDate','firstAirDate','posterPath','voteAverage')}
        detail['kind']=kind
        detail['id']=media_id
        detail['status']=(raw.get('mediaInfo') or {}).get('status',1)
        info=raw.get('mediaInfo') or {}
        statuses={x.get('seasonNumber'):x.get('status') for x in (info.get('seasons') or []) if isinstance(x,dict)}
        pending=set()
        for req in info.get('requests') or []:
            if req.get('status') in (1,2):
                pending.update(x.get('seasonNumber') for x in (req.get('seasons') or []) if isinstance(x,dict))
        detail['seasons']=[]
        for x in raw.get('seasons') or []:
            n=x.get('seasonNumber')
            if not isinstance(n,int) or n<=0: continue
            status=statuses.get(n,1 if detail['status']==1 else None)
            label={1:'Request',2:'Pending request',3:'Processing',4:'Partially available on Plex',5:'Available on Plex'}.get(status,'Check availability')
            if n in pending and status not in (3,5): label='Already requested'
            detail['seasons'].append({'number':n,'name':x.get('name'),'label':label,'selectable':status==1 and n not in pending})
        detail['seasons'].sort(key=lambda x:x['number'])
        detail['poster']=detail['posterPath'] if re.fullmatch(r'/[A-Za-z0-9_.-]+',detail['posterPath'] or '') else None
        return render_template('requests.html',detail=detail)
    except Exception:
        return render_template('requests.html',detail=None,error='Programme details unavailable. Please try again.'),502


@app.get('/api/seerr/discovery')
def seerr_discovery():
    if not has_plex_access(): abort(403)
    q=request.args.get('q','').strip()[:200]
    local=[]
    results=[]
    configured=bool(setting('seerr_url') and setting('seerr_api_key'))
    unavailable=False
    if cache_ready() and q:
        c=cache_conn()
        try:
            for kind,table,idcol in [('movie','movies','metadata_id'),('tv','shows','show_id')]:
                rows=c.execute(f"select distinct {idcol} item_id,title,year from {table} where instr(lower(title),lower(?))>0 order by case when lower(title)=lower(?) then 0 else 1 end,title limit 12",(q,q))
                for row in rows:
                    local.append(dict(row,mediaType=kind))
        finally: c.close()
    if configured:
        try:
            data=_seerr_get('search' if q else 'discover/trending',({'query':q,'page':1,'language':'en'} if q else {'page':1}))
            for item in data.get('results',[])[:20]:
                kind=item.get('mediaType')
                if kind not in ('movie','tv'): continue
                entry={k:item.get(k) for k in ('id','mediaType','title','name','posterPath','releaseDate','firstAirDate','overview')}
                info=item.get('mediaInfo') or {}
                entry['availability']={1:'Request',2:'Pending request',3:'Processing',4:'Partially available on Plex',5:'Available on Plex'}.get(info.get('status',1),'Check availability')
                results.append(entry)
        except Exception as e:
            unavailable=True
            print('[seerr] '+('search' if q else 'trending')+' failed: '+(str(e) if isinstance(e,RuntimeError) else type(e).__name__),flush=True)
    if q:
        # Conservative fallback: match only unique title/year/type combinations.
        def identity(item):
            title=item.get('title') or item.get('name') or ''
            year=str(item.get('year') or item.get('releaseDate') or item.get('firstAirDate') or '')[:4]
            return (item.get('mediaType'),title.strip().casefold(),year) if title and year.isdigit() and year!='0000' else None
        def release(item):
            date=item.get('releaseDate') or item.get('firstAirDate') or ''
            return date if re.fullmatch(r'\d{4}-\d{2}-\d{2}',date) else str(item.get('year') or '0000').zfill(4)+'-00-00'
        matches={}
        for item in local:
            key=identity(item)
            if key: matches.setdefault(key,[]).append(item)
        counts={}
        for item in results:
            key=identity(item)
            if key: counts[key]=counts.get(key,0)+1
        remaining=[]
        for item in results:
            key=identity(item)
            if key and len(matches.get(key,[]))==1 and counts[key]==1:
                match=matches[key][0]
                for field in ('releaseDate','firstAirDate'):
                    match[field]=item.get(field)
            else: remaining.append(item)
        local.sort(key=release,reverse=True)
        results=sorted(remaining,key=release,reverse=True)
    response=jsonify(local=local,results=results,configured=configured,unavailable=unavailable)
    response.headers['Cache-Control']='private, no-store'
    return response

@app.post('/uptime-kuma/save')
def uptime_kuma_save():
    set_setting('uptime_kuma_url',(request.form.get('uptime_kuma_url') or 'http://192.168.1.200:3001').strip().rstrip('/'))
    key=(request.form.get('uptime_kuma_api_key') or '').strip()
    if key: set_setting('uptime_kuma_api_key',key)
    hidden=(request.form.get('uptime_kuma_hidden_monitor_ids') or '').strip()
    hidden=','.join(x.strip() for x in hidden.split(',') if x.strip().isdigit())
    set_setting('uptime_kuma_hidden_monitor_ids',hidden)
    KUMA_STATUS_CACHE.update(at=0,data=None)
    flash('Uptime Kuma settings saved locally.','success')
    return redirect(url_for('settings'))

@app.post('/uptime-kuma/test')
def uptime_kuma_test():
    KUMA_STATUS_CACHE.update(at=0,data=None)
    try:
        data=_kuma_metrics(force=True)
        flash(f"Uptime Kuma connected successfully · {len(data['services'])} monitors found.",'success')
    except Exception as e:
        flash('Uptime Kuma connection failed: '+str(e),'danger')
    return redirect(url_for('settings'))

@app.post('/integrations/save')
def integrations_save():
    for kind,default in [('radarr','http://localhost:7878'),('sonarr','http://localhost:7879')]:
        set_setting(kind+'_url',request.form.get(kind+'_url',default).strip().rstrip('/'))
        key=request.form.get(kind+'_api_key','').strip()
        if key: set_setting(kind+'_api_key',key)
    flash('Integration settings saved locally.','success'); return redirect(url_for('settings'))

@app.post('/integrations/test/<kind>')
def integrations_test(kind):
    if kind not in ('radarr','sonarr'): abort(404)
    try:
        st=arr_request(kind,'system/status'); flash(f"{kind.title()} connected: {st.get('appName',kind.title())} {st.get('version','')}",'success')
    except Exception as e: flash(f'{kind.title()} connection failed: {e}','danger')
    return redirect(url_for('settings'))

@app.post('/integrations/sync')
def integrations_sync():
    if not ARR_STATUS.get('running'):
        threading.Thread(target=arr_sync_worker,daemon=True).start()
    return redirect(url_for('settings'))

@app.get('/api/arr-sync-status')
def arr_sync_status():
    if ARR_STATUS.get('started_at') and ARR_STATUS.get('running'):
        ARR_STATUS['elapsed']=round(time.time()-ARR_STATUS['started_at'],1)
    return dict(ARR_STATUS)


@app.post('/tautulli/save')
def tautulli_save():
    set_setting('tautulli_url',request.form.get('tautulli_url','http://localhost:8181').strip().rstrip('/'))
    key=request.form.get('tautulli_api_key','').strip()
    if key: set_setting('tautulli_api_key',key)
    flash('Tautulli settings saved locally.','success'); return redirect(url_for('settings'))

@app.post('/tautulli/test')
def tautulli_test():
    try:
        users=tautulli_request('get_users') or []
        flash(f'Tautulli connected successfully · {len(users):,} Plex users found.','success')
    except Exception as e: flash(f'Tautulli connection failed: {e}','danger')
    return redirect(url_for('settings'))

@app.post('/tautulli/sync')
def tautulli_sync_route():
    if not TAUTULLI_STATUS.get('running'): threading.Thread(target=tautulli_worker,kwargs={'full':False},daemon=True).start()
    return redirect(url_for('settings'))

@app.post('/tautulli/full-rescan')
def tautulli_full_rescan_route():
    if not TAUTULLI_STATUS.get('running'): threading.Thread(target=tautulli_worker,kwargs={'full':True},daemon=True).start()
    return redirect(url_for('settings'))

@app.post('/tautulli/schedule')
def tautulli_schedule():
    set_setting('tautulli_auto_enabled','1' if request.form.get('enabled')=='1' else '0')
    freq=request.form.get('frequency','daily'); set_setting('tautulli_auto_frequency',freq if freq in ('daily','6h','12h','weekly') else 'daily')
    t=request.form.get('time','01:00'); set_setting('tautulli_auto_time',t if len(t)==5 and t[2]==':' else '01:00')
    day=request.form.get('day','mon'); set_setting('tautulli_auto_day',day if day in ('mon','tue','wed','thu','fri','sat','sun') else 'mon')
    flash('Tautulli update schedule saved.','success'); return redirect(url_for('settings'))

@app.get('/api/tautulli-sync-status')
def tautulli_sync_status():
    if TAUTULLI_STATUS.get('started_at') and TAUTULLI_STATUS.get('running'): TAUTULLI_STATUS['elapsed']=round(time.time()-TAUTULLI_STATUS['started_at'],1)
    return dict(TAUTULLI_STATUS)


@app.post('/discord/save')
def discord_save():
    webhook=request.form.get('webhook_url','').strip()
    if webhook: set_setting('discord_webhook_url',webhook)
    bot_token=request.form.get('bot_token','').strip()
    if bot_token: set_setting('discord_bot_token',bot_token)
    set_setting('discord_bot_enabled','1' if request.form.get('bot_enabled')=='1' else '0')
    set_setting('discord_bot_ephemeral','1' if request.form.get('bot_ephemeral')=='1' else '0')
    guild_id=re.sub(r'\D','',request.form.get('bot_guild_id','') or '')
    set_setting('discord_bot_guild_id',guild_id)
    movie_webhook=request.form.get('movie_webhook_url','').strip()
    tv_webhook=request.form.get('tv_webhook_url','').strip()
    if movie_webhook: set_setting('discord_movie_webhook_url',movie_webhook)
    if tv_webhook: set_setting('discord_tv_webhook_url',tv_webhook)
    set_setting('discord_auto_enabled','1' if request.form.get('enabled')=='1' else '0')
    freq=request.form.get('frequency','weekly'); set_setting('discord_frequency',freq if freq in ('daily','3xweek','weekly') else 'weekly')
    t=request.form.get('time','19:00'); set_setting('discord_post_time',t if len(t)==5 and t[2]==':' else '19:00')
    try: wd=max(0,min(int(request.form.get('weekday','4')),6))
    except ValueError: wd=4
    set_setting('discord_weekday',str(wd))
    try: cooldown=max(1,min(int(request.form.get('cooldown','90')),3650))
    except ValueError: cooldown=90
    set_setting('discord_cooldown_days',str(cooldown))
    try: days=int(request.form.get('stats_days','30'))
    except ValueError: days=30
    set_setting('discord_stats_days',str(days if days in (7,30,90,365) else 30))
    cats=[x for x in ('popular_movie','popular_tv','viewing_hours','storage_hog','forgotten','movie_recommendation','tv_recommendation') if request.form.get('cat_'+x)=='1']
    set_setting('discord_categories',','.join(cats))
    flash('Discord settings saved.','success'); return redirect(url_for('settings'))

@app.post('/discord/test')
def discord_test():
    try: discord_webhook_send(embed=_discord_embed('MyCouch','Discord connection is working.',[{'name':'Status','value':'Connected ✓','inline':True}],'MyCouch • Test message')); flash('Test message sent to Discord.','success')
    except Exception as e: flash('Discord test failed: '+str(e),'danger')
    return redirect(url_for('settings'))

@app.post('/discord/test-recommendation/<kind>')
def discord_test_recommendation(kind):
    if kind not in ('movie','tv'): abort(404)
    key='discord_movie_webhook_url' if kind=='movie' else 'discord_tv_webhook_url'
    target=setting(key,'').strip() or setting('discord_webhook_url','').strip()
    label='Movie Recommendations' if kind=='movie' else 'TV Recommendations'
    try:
        discord_webhook_send(embed=_discord_embed(label,'Recommendation webhook routing is working.',[{'name':'Status','value':'Connected ✓','inline':True}],'MyCouch • Test message'),webhook_url=target)
        flash(label+' test sent to Discord.','success')
    except Exception as e: flash(label+' test failed: '+str(e),'danger')
    return redirect(url_for('settings'))

@app.post('/discord/send-recommendation/<kind>')
def discord_send_recommendation(kind):
    if kind not in ('movie','tv'): abort(404)
    try:
        days=int(setting('discord_stats_days','30') or 30)
        pick=_recommendation_pick(kind,days,force=True)
        if not pick: raise RuntimeError('No eligible recommendation could be found')
        key='discord_movie_webhook_url' if kind=='movie' else 'discord_tv_webhook_url'
        target=setting(key,'').strip() or setting('discord_webhook_url','').strip()
        discord_webhook_send(embed=pick[2],webhook_url=target)
        _record_discord(pick[0],pick[1],json.dumps(pick[2]))
        flash(('Movie' if kind=='movie' else 'TV')+' recommendation sent.','success')
    except Exception as e: flash('Could not send recommendation: '+str(e),'danger')
    return redirect(url_for('settings'))

@app.post('/discord/send-stat')
def discord_send_stat():
    try:
        x=send_random_discord_stat(force=True); flash('Discord stat sent: '+x[0].replace('_',' ').title()+'.','success')
    except Exception as e: flash('Could not send Discord stat: '+str(e),'danger')
    return redirect(url_for('settings'))

@app.get('/leaving-soon')
def leaving_soon_page():
    c=config(); rows=[dict(r) for r in c.execute('select * from leaving_soon order by status,deadline,title')]; c.close()
    return render_template('leaving_soon.html',rows=rows)

@app.post('/leaving-soon/add')
def leaving_soon_add():
    kind=request.form.get('kind'); item_id=int(request.form.get('item_id','0')); title=request.form.get('title','').strip()
    if kind not in ('movie','tv') or not item_id or not title: abort(400)
    info=_title_for(kind,item_id) or {}; days=max(1,min(int(setting('leaving_soon_days','14') or 14),90)); deadline=int(time.time()+days*86400)
    c=config(); c.execute('insert or replace into leaving_soon(kind,item_id,title,size_gb,deadline,status,discord_posted) values(?,?,?,?,?,\"announced\",0)',(kind,item_id,title,info.get('size_gb'),deadline)); c.commit(); c.close()
    flash(f'{title} added to Leaving Soon.','success'); return redirect(url_for('leaving_soon_page'))

@app.post('/leaving-soon/post')
def leaving_soon_post():
    kind=request.form.get('kind'); item_id=int(request.form.get('item_id','0')); c=config(); r=c.execute('select * from leaving_soon where kind=? and item_id=?',(kind,item_id)).fetchone(); c.close()
    if not r: abort(404)
    days=max(0,int((r['deadline']-time.time())/86400)+1); size=f" · {r['size_gb']:,.1f} GB" if r['size_gb'] is not None else ''
    fields=[]
    if r['size_gb'] is not None: fields.append({'name':'Size','value':f'{r["size_gb"]:,.1f} GB','inline':True})
    fields.extend([{'name':'Review In','value':f'About {days} days','inline':True},{'name':'Feedback','value':'ðŸ‘ Keep  •  ðŸ—‘ï¸ Fine to remove','inline':False}])
    embed=_discord_embed(f'Leaving Soon: {r["title"]}','This title is being reviewed for removal from the Plex library. Any Keep response should be treated as a reason to protect it.',fields,'MyCouch • No automatic deletion'); embed['_plex_item_id']=str(item_id)
    try:
        discord_webhook_send(embed=embed); c=config(); c.execute('update leaving_soon set discord_posted=1 where kind=? and item_id=?',(kind,item_id)); c.commit(); c.close(); flash('Leaving Soon announcement posted.','success')
    except Exception as e: flash('Discord post failed: '+str(e),'danger')
    return redirect(url_for('leaving_soon_page'))

@app.post('/leaving-soon/status')
def leaving_soon_status():
    kind=request.form.get('kind'); item_id=int(request.form.get('item_id','0')); status=request.form.get('status','announced')
    if status not in ('announced','keep','approved','removed'): abort(400)
    c=config(); c.execute('update leaving_soon set status=? where kind=? and item_id=?',(status,kind,item_id)); c.commit(); c.close(); return redirect(url_for('leaving_soon_page'))

@app.post('/leaving-soon/settings')
def leaving_soon_settings():
    try: days=max(1,min(int(request.form.get('days','14')),90))
    except ValueError: days=14
    set_setting('leaving_soon_days',str(days)); flash('Leaving Soon period saved.','success'); return redirect(url_for('settings'))

@app.get('/changelog')
def changelog():
    versions = [
        ('v3.1.1', 'Production Requests: enables independent administrator controls for movie and TV requests through Seerr. Requests use the signed-in Plex user’s matched Seerr account and personal request history.'),
        ('v3.1.0', 'Discovery & Requests: faster dashboard with independently loaded sections, unified Plex and Seerr search and trending discovery, movie and TV season requests, and personal request history with artwork and availability statuses.'),
        ('v3.0.0', 'Development & Release Management: administrator-only browser-driven development updates, verified SQLite backups, running-build verification and automatic rollback. Production upgrades remain manual.'),
        ('v2.9.21', 'Automatic Plex Backup Management: automatically discovers the newest valid Plex database backup from a configured NAS directory, safely builds the local library cache from a read-only SQLite snapshot, and skips scheduled refreshes when the backup is unchanged. Failed refreshes preserve the existing cache. Admin Settings now displays the selected backup filename, last successful refresh and live backup status. Added Waitress production serving and portable Docker Compose configuration.'),
        ('v2.9.20', 'File Processing: read-only FileFlows processing, processed totals, problems and reported space savings; refreshed Services dashboard with status cards and icons; interface and encoding fixes.'),
        ('v2.9.19.2', 'Services: Uptime Kuma status and response-time dashboard, settings connection test, periodic refresh and reorganised navigation.'),
        ('v2.9.19.1', 'Smart Search can now create named Smart Playlists and optionally sync them to Plex. Synced Smart Lists automatically reconcile after Plex cache refreshes, with Sync Now and Stop Syncing controls.'),
        ('v2.9.19', 'My Playlists: discovers all Plex video playlists for the signed-in user, lets titles be added to an existing or newly named playlist, and adds personal Smart Lists built from the local MyCouch cache.'),
        ('v2.9.18.8', 'My Playlist inside MyCouch: adds a dedicated MyCouch Picks page with movie and TV artwork, details, hover previews, remove controls and a random pick action while keeping Plex as the source of truth.'),
        ('v2.9.18.7', 'MyCouch Picks navigation: add View My Playlist links to Tonight on MyCouch and successful playlist actions, opening the signed-in Plex user’s own playlist.'),
        ('v2.9.18.6', 'Playlist API fix: import Flask jsonify so successful MyCouch Picks additions return JSON correctly instead of a false HTTP 500.'),
        ('v2.9.18.5', 'Playlist confirmation fix: if Plex applies a MyCouch Picks change but returns an error response, MyCouch now verifies the playlist contents before reporting failure.'),
        ('v2.9.18.4', 'Playlist response polish: Universal Media Preview and shared playlist buttons now handle non-JSON proxy responses safely, preventing a false JSON error after Plex has successfully added the title.'),
        ('v2.9.18.3', 'MyCouch Picks everywhere: Add to My Playlist is now a shared movie and TV action across title pages, search results and Universal Media Preview hover cards, using the signed-in Plex user’s MyCouch Picks playlist.'),
        ('v2.9.18.2', 'Tonight on MyCouch polish: compact posters, faster cache-only recommendations, site-consistent movie titles, improved Comfort Watch familiarity ranking, and user-specific Add to My Playlist support through a Plex playlist named MyCouch Picks.'),
        ('v2.9.18', 'Tonight on MyCouch: adds five local recommendation modes — Quick Watch, Movie Night, Something Different, Comfort Watch and Surprise Me — with three focused movie picks, plain-language reasons, Plex links, Universal Media Preview support and a Nah, try again reshuffle that avoids immediate repeats.'),
        ('v2.9.17', 'Settings & Page Polish: fixed repeated Settings reloads after completed Plex refreshes, stabilised progress/status panels, refreshed static/PWA caching, and introduced centered mascot-led page headers. Movies and TV Export CSV controls moved to the far-right of their filter bars.'),
        ('v2.9.16', 'Universal Media Preview: larger rich movie and TV preview cards now work across MyCouch wherever a local movie/show detail link appears, including Dashboard shelves, Now Playing, Movies, TV, Smart Search, History, Review Queue and Leaving Soon. Previews are fetched from the local cache on demand and reused in-browser.'),
        ('v2.9.15.2', 'Smart Search intent fix: multi-person searches such as “Ben Affleck and Matt Damon togetherâ€ now require both people in the same title, while person-plus-role searches such as “Robin Williams in a serious roleâ€ combine the actor match with dramatic genre intent instead of matching unrelated words.'),
        ('v2.9.15.1', 'Smart Search people-ranking fix: full actor/director name matches now receive a strong ranking boost, and the People match badge is only shown when the searched person actually matches cached Plex people metadata. Also restores the missing v2.9.15 entry on the visible Changelog page.'),
        ('v2.9.15', 'Smart Search, Discord & UI Polish: added people-aware searching using cached Plex cast and director metadata, cast/director details on movie results and detail pages, natural runtime display, shared Smart Search behaviour for Discord /search, responsive result improvements and light-mode polish. Run Update Plex Now once after upgrading to populate people metadata.'),
        ('v2.9.14.3', 'Fixed stale Plex ratingKeys that still existed in the local MyCouch cache: historical items are now validated against the live Plex server before being treated as current, stale title/year candidates are filtered, and poster requests can retry through the historical identity relinker.'),
        ('v2.9.14.2', 'Historical Plex relinking fix: normalized title matching now tolerates punctuation differences, persists successful old-to-current ratingKey mappings, and uses one resolver for Popular and Recently Watched poster/detail links.'),
        ('v2.9.14.1', 'Poster reliability fix: Recently Watched now relinks historical Tautulli ratingKeys to current Plex items, and dashboard poster cards use a consistent fallback when artwork is genuinely unavailable.'),
        ('v2.9.14', 'Security & Private Access: Plex login is now required for library and data pages, and MyCouch verifies that the signed-in Plex account can access the configured Plex server. Added server-side route protection, noindex/robots controls, stronger private response headers, and lightweight 30-day Security Activity logging for noteworthy access events.'),
        ('v2.9.13', 'Server Stats visual refresh: Popular Movies and Popular TV are now compact Top 10 poster grids with ranking badges and hover activity details. Movie and TV detail pages have richer artwork, metadata, activity, storage and quality information. Historical Tautulli titles are retained locally and old Plex rating keys can be relinked to the current title/year match, restoring current artwork and working detail links without slowing Dashboard loads.'),
        ('v2.9.12', 'Smart Search update: year and decade constraints are now honoured, relevance labels use absolute match quality, results rank by relevance instead of favouring newer titles within a decade, and recent searches are separated by signed-in Plex user with shared history for signed-out visitors.'),
        ('v2.9.11', 'Redesigned the Dashboard with a visual welcome hero and mascot shortcuts, introduced a responsive left-hand navigation sidebar, moved account/admin controls to the bottom, and removed duplicated page-heading mascot artwork.'),
        ('v2.9.10', 'Added the MyCouch couch artwork to the dashboard, navigation and section headings, with a light-theme logo and GitHub avatar.'),
        ('v2.9.9', 'Dashboard redesign: Welcome moved to the top, library summary cards moved to Server Stats, Recently Added and Recently Watched poster panels added, split primary/secondary navigation, and retained live Now Playing and Tautulli activity.'),
        ('v2.9.8', 'UI and navigation update: reordered the main menu, renamed Cleanup to Server Stats, added a collapsible linked MyCouch introduction to the Dashboard, and documented Discord /search directly on Smart Search.'),
        ('v2.9.7', 'Renamed LibraryLens to MyCouch. Added GitHub-ready project hygiene, removed machine-specific defaults, refreshed documentation and branding, and renamed the dashboard Now Playing section to “What’s Playing on MyCouch?â€. Existing auditor.db, auditor-cache.db and .pla-secret files remain compatible.'),
        ('v2.9.6.2', 'Fixed natural title sorting for Unicode numeric characters such as superscript ² by treating only ASCII 0–9 groups as numeric sort tokens.'),
        ('v2.9.6.1', 'Fixed SQLite sorting failure caused by the NATURAL collation name being parsed as SQL syntax; the custom collation is now quoted correctly.'),
        ('v2.9.6', 'Added Plex account sign-in and private personal play-history/stats, sortable Movies/TV columns with natural and numeric ordering, popularity period filters, and clearer Played Count terminology.'),
        ('v2.9.5.3', 'Light mode added by special request from Kyle, who apparently prefers staring into the sun. Includes a persistent Dark / Light theme toggle that remembers each browser’s choice.'),
        ('v2.9.5.2', 'Dashboard performance update: moved cleanup analysis to a dedicated Cleanup page, replaced full-library dashboard hydration with fast SQLite aggregates, and made Now Playing load asynchronously.'),
        ('v2.9.5.1', 'Discord slash-command hotfix: registers /search directly to the configured guild, reports the exact command sync count/names, and surfaces sync errors.'),
        ('v2.9.5.0', 'Discord bot: adds /search using the same MyCouch Smart Search, with Plex posters and Open in Plex links. Optional private/ephemeral replies and guild-specific command sync.'),
        ('v2.9.4.9', 'Dashboard polish: richer Now Playing cards with Plex posters, direct Plex links, playback progress bars, playback-mode badges, and cleaner episode labels.'),
        ('v2.9.4.8', 'Fixed Smart Search query URLs so new searches replace rather than append to the previous query. Recent-search buttons now use the same in-page search flow and show the animated progress indicator.'),
        ('v2.9.4.7', 'Renamed the website to MyCouch. Smart Search now performs the page request with fetch so the animated Searching indicator remains visible for the entire search. Movie and TV detail pages now include Plex posters and an Open in Plex link.'),
        ('v2.9.4.5', 'Fixed Smart Search progress feedback so the animated Searching indicator is painted before navigation. Added safe cleanup of Auditor-owned Plex snapshot .db/.db-wal/.db-shm files after refreshes and stale snapshot housekeeping at startup.'),
        ('v2.9.4.4', 'Fixed Plex token discovery for Smart Search posters by reusing the saved token or recovering the local Plex Media Server token from Preferences.xml. Corrected Plex connection status so a stale server identity no longer masks a missing token.'),
        ('v2.9.4.3', 'Fixed Smart Search poster compatibility with Plex XML or JSON metadata responses, added direct-thumb fallback and useful poster diagnostics. Added an animated Searching progress indicator.'),
        ('v2.9.4.2', 'Fixed Smart Search poster retrieval by resolving each item’s real Plex thumb path. Added persistent, deduplicated recent Smart Search history with click-to-search and admin Clear History.'),
        ('v2.9.4.1', 'Smart Search result polish: clean genre-only indexing/display, compact synopsis cards, Plex poster thumbnails, relevance labels, and direct Open in Plex links.'),
        ('v2.9.4', 'Smart Search for natural-language movie discovery, live Now Playing dashboard, All Time Tautulli stats, safe live Plex database snapshots with scheduled updates, Discord/Plex groundwork, and status/UI fixes.'),
        ('v2.9.3', 'Movie and TV recommendations using Plex ratings and Tautulli discovery/activity signals, with optional separate Movie and TV Discord webhooks that fall back to the main webhook.'),
        ('v2.9.2', 'Discord embed layout: Jellyseerr-style cards for tests, random stats and Leaving Soon announcements.'),
        ('v2.9.1', 'SQLite compatibility hotfix for Discord/Leaving Soon timestamps.'),
        ('v2.9', 'Discord integration: configurable webhook, test post, scheduled random aggregate library/activity stats with category controls and cooldowns, plus a safe Leaving Soon announcement workflow with no automatic deletion.'),
        ('v2.8.1', 'Public Dashboard, Movies, TV and title details without login; Settings and administrative actions remain protected. Added Remember me with adjustable duration, fixed the Popular TV dashboard layout, and improved missing-title resolution for Tautulli history.'),
        ('v2.8', 'Security update: admin login, password hashing, server-side route protection, CSRF protection, private settings/actions, and privacy-filtered public read-only pages that never expose Tautulli usernames or individual viewing identities.'),
        ('v2.7.1', 'Safe SQLite online backups for auditor.db and auditor-cache.db; manual Back Up Now; adjustable daily backup time, destination and retention.'),
        ('v2.7', 'Incremental Tautulli updates, manual Update Now and Full Rescan, adjustable automatic schedule, Tautulli-authoritative activity, and dashboard popularity/activity stats.'),
        ('v2.6', 'Tautulli integration across all Plex users; background activity sync; never-watched and no-activity filters; Changelog page.'),
        ('v2.5.4', 'Distinguishes exact Arr matches, alternate/duplicate media, and items genuinely not matched in Radarr/Sonarr.'),
        ('v2.5.3.1', 'Fixed Windows SQLite ATTACH handling used by Arr match filters.'),
        ('v2.5.3', 'Added Radarr/Sonarr matched and unmatched options to the Movies and TV filter dropdowns.'),
        ('v2.5.2', 'Server-side SQLite pagination, filtering and sorting; direct detail queries; fixed Movies/TV page slowdowns and freezes.'),
        ('v2.5.1', 'Background Arr matching with progress display; 120-second Sonarr timeout; faster exact-path matching.'),
        ('v2.5', 'Read-only Radarr/Sonarr integration, exact-path matching and Open in Radarr/Sonarr links.'),
        ('v2.4.1', 'Fixed the Choose Database popup by loading the Bootstrap JavaScript bundle.'),
        ('v2.4', 'Added a popup Plex database picker that scans the current backup folder.'),
        ('v2.3', 'Background Plex cache refresh with real progress, stages, item counts and elapsed time.'),
        ('v2.2', 'Introduced the local indexed auditor-cache.db for dramatically faster browsing.'),
        ('v2.1', 'Added changing and validating the Plex database from Settings.'),
        ('v2.0', 'Added movie/TV detail pages, Review Queue, filters, CSV exports and protected-content handling.'),
        ('v1.0', 'Initial Plex Library Auditor dashboard and movie/TV cleanup analysis.')
    ]
    return render_template('changelog.html', versions=versions)


@app.post('/backup/settings')
def backup_settings_route():
    set_setting('backup_auto_enabled','1' if request.form.get('enabled')=='1' else '0')
    set_setting('backup_path',request.form.get('path','').strip().strip('\"'))
    t=request.form.get('time','02:00'); set_setting('backup_time',t if len(t)==5 and t[2]==':' else '02:00')
    try: keep=max(1,min(int(request.form.get('keep','14')),365))
    except ValueError: keep=14
    set_setting('backup_keep',str(keep))
    flash('Backup settings saved.','success')
    return redirect(url_for('settings'))

@app.post('/backup/run')
def backup_run_route():
    if BACKUP_STATUS.get('running'):
        flash('A backup is already running.','warning')
    elif not setting('backup_path'):
        flash('Set a backup destination first.','danger')
    else:
        ok=run_backup()
        flash('SQLite backup completed successfully.' if ok else 'Backup failed: '+str(BACKUP_STATUS.get('error') or 'Unknown error'),'success' if ok else 'danger')
    return redirect(url_for('settings'))

@app.post('/security/settings')
def security_settings_route():
    try: days=max(1,min(int(request.form.get('remember_days','30')),365))
    except (TypeError,ValueError): days=30
    set_setting('remember_days',str(days))
    flash('Login security settings saved. Security Activity retains noteworthy events for 30 days.','success')
    return redirect(url_for('settings'))

@app.get('/security-activity')
def security_activity():
    c=config()
    events=[dict(r) for r in c.execute('select * from security_events order by created_at desc limit 250').fetchall()]
    c.close()
    return render_template('security_activity.html',events=events)


@app.route('/settings', methods=['GET','POST'])
def settings():
    if request.method=='POST':
        new_path=request.form.get('plex_db','').strip().strip('\"')
        if not new_path:
            flash('Enter a Plex database path.','danger')
            return redirect(url_for('settings'))
        try:
            uri='file:'+new_path.replace('\\','/')+'?mode=ro'
            test=sqlite3.connect(uri,uri=True)
            test.execute('select count(*) from library_sections').fetchone()
            test.close()
        except Exception as e:
            flash('Could not open that Plex database: '+str(e),'danger')
            return redirect(url_for('settings'))
        c=config(); c.execute("insert or replace into settings(key,value) values('plex_db',?)",(new_path,)); c.commit(); c.close()
        flash('Plex database changed. Click Refresh Library to rebuild the local cache.','success')
        return redirect(url_for('settings'))
    c=config(); p=c.execute('select * from protected order by kind,title').fetchall(); c.close();
    mc=config(); counts={r['kind']:r['n'] for r in mc.execute('select kind,count(*) n from arr_matches group by kind')}; mc.close()
    kuma={'url':setting('uptime_kuma_url','http://192.168.1.200:3001'),'key':bool(setting('uptime_kuma_api_key')),'hidden_ids':setting('uptime_kuma_hidden_monitor_ids','')}
    integrations={'radarr_url':setting('radarr_url','http://localhost:7878'),'sonarr_url':setting('sonarr_url','http://localhost:7879'),'radarr_key':bool(setting('radarr_api_key')),'sonarr_key':bool(setting('sonarr_api_key')),'movie_matches':counts.get('movie',0),'tv_matches':counts.get('tv',0)}
    tc=config(); tautulli_items=tc.execute('select count(*) n from tautulli_activity').fetchone()['n']; tc.close()
    tautulli={'url':setting('tautulli_url','http://localhost:8181'),'key':bool(setting('tautulli_api_key')),'last_sync':setting('tautulli_last_sync','Never'),'items':tautulli_items,'authoritative':setting('tautulli_authoritative','0')=='1','auto_enabled':setting('tautulli_auto_enabled','0')=='1','frequency':setting('tautulli_auto_frequency','daily'),'time':setting('tautulli_auto_time','01:00'),'day':setting('tautulli_auto_day','mon')}
    plex_update={'enabled':setting('plex_auto_enabled','0')=='1','frequency':setting('plex_auto_frequency','daily'),'time':setting('plex_auto_time','03:00')}
    plex_connection={'url':setting('plex_url','http://localhost:32400'),'token':bool(_plex_token()),'machine':bool(setting('plex_machine_id'))}
    security={'remember_days':setting('remember_days','30')}
    backup={'enabled':setting('backup_auto_enabled','0')=='1','path':setting('backup_path',''),'time':setting('backup_time','02:00'),'keep':setting('backup_keep','14'),'last_success':setting('backup_last_success','Never'),'running':BACKUP_STATUS.get('running',False),'error':BACKUP_STATUS.get('error')}
    discord={'enabled':setting('discord_auto_enabled','0')=='1','webhook':bool(setting('discord_webhook_url')),'frequency':setting('discord_frequency','weekly'),'time':setting('discord_post_time','19:00'),'weekday':setting('discord_weekday','4'),'cooldown':setting('discord_cooldown_days','90'),'stats_days':setting('discord_stats_days','30'),'categories':set(setting('discord_categories','popular_movie,popular_tv,viewing_hours,storage_hog,forgotten,movie_recommendation,tv_recommendation').split(',')),'movie_webhook':bool(setting('discord_movie_webhook_url')),'tv_webhook':bool(setting('discord_tv_webhook_url')),'last_post':setting('discord_last_post','Never'),'last_error':setting('discord_last_error',''),'leaving_days':setting('leaving_soon_days','14'),'bot_enabled':setting('discord_bot_enabled','0')=='1','bot_token':bool(setting('discord_bot_token')),'bot_guild_id':setting('discord_bot_guild_id',''),'bot_ephemeral':setting('discord_bot_ephemeral','1')=='1','bot_status':dict(DISCORD_BOT_STATUS)}
    seerr={'url':setting('seerr_url',''),'key':bool(setting('seerr_api_key')),'region':setting('seerr_region','NZ')}
    return render_template('settings.html',seerr=seerr,db=get_db_path(),protected=p,cache=cache_meta(),kuma=kuma,integrations=integrations,tautulli=tautulli,backup=backup,security=security,discord=discord,plex_update=plex_update,plex_connection=plex_connection)


# --- v2.9.20 FileFlows read-only dashboard ---------------------------------
def _fileflows_db_path():
    explicit=(os.environ.get('FILEFLOWS_DB') or setting('fileflows_db','')).strip()
    if explicit:
        return os.path.expandvars(os.path.expanduser(explicit))
    if os.name=='nt':
        appdata=os.environ.get('APPDATA','')
        if appdata:
            return os.path.join(appdata,'FileFlows','Data','FileFlows.sqlite')
    return '/fileflows/FileFlows.sqlite'

def _fileflows_conn():
    path=_fileflows_db_path()
    uri='file:'+os.path.abspath(path).replace('\\','/')+'?mode=ro'
    c=sqlite3.connect(uri,uri=True,timeout=3)
    c.row_factory=sqlite3.Row
    c.execute('pragma query_only=ON')
    return c

def _ff_dt(value):
    if not value or str(value).startswith('1970-01-01'): return None
    try: return datetime.fromisoformat(str(value).replace('Z','+00:00')).replace(tzinfo=None)
    except Exception: return None

def _ff_file_name(path):
    return re.split(r'[\\/]',path or '')[-1] or path or 'Unknown file'

def _ff_duration_filter(seconds):
    try: seconds=max(0,int(seconds or 0))
    except Exception: return '—'
    if seconds < 60: return f'{seconds}s'
    minutes=seconds//60
    if minutes < 60: return f'{minutes}m'
    hours,minutes=divmod(minutes,60)
    if hours < 24: return f'{hours}h {minutes}m'
    days,hours=divmod(hours,24)
    return f'{days}d {hours}h'

def _ff_filesize_filter(value):
    try: n=float(value or 0)
    except Exception: return '—'
    sign='-' if n < 0 else ''
    n=abs(n)
    units=['B','KB','MB','GB','TB','PB']
    for unit in units:
        if n < 1024 or unit==units[-1]:
            if unit=='B': return f'{sign}{int(n)} {unit}'
            return f'{sign}{n:.1f} {unit}'
        n/=1024
    return f'{sign}{n:.1f} PB'

app.jinja_env.filters['filesize']=_ff_filesize_filter
app.jinja_env.filters['duration']=_ff_duration_filter

def _fileflows_dashboard():
    path=_fileflows_db_path()
    result={'db_path':path,'error':'','version':'','snapshot_time':datetime.now().strftime('%d %b %Y %H:%M'),
            'summary':{'processing':0,'processed':0,'problems':0,'saved':0},
            'periods':{'today':{'count':0,'saved':0,'duration':0},'week':{'count':0,'saved':0,'duration':0},'all':{'count':0,'saved':0,'duration':0}},
            'current':[],'recent':[],'failures':[],'libraries':[]}
    try:
        c=_fileflows_conn()
        tables={r[0] for r in c.execute("select name from sqlite_master where type='table'")}
        if 'LibraryFile' not in tables: raise RuntimeError('LibraryFile table was not found.')
        row=c.execute('select Version from FileFlows limit 1').fetchone() if 'FileFlows' in tables else None
        result['version']=(row[0] if row else '') or 'Unknown'
        counts={int(r['Status']):int(r['n']) for r in c.execute('select Status,count(*) n from LibraryFile where IsDirectory=0 group by Status')}
        result['summary'].update(processing=counts.get(2,0),processed=counts.get(1,0),problems=counts.get(4,0))
        totals=c.execute('select coalesce(sum(OriginalSize),0) o,coalesce(sum(FinalSize),0) f from LibraryFile where IsDirectory=0 and Status=1').fetchone()
        result['summary']['saved']=int(totals['o'] or 0)-int(totals['f'] or 0)

        now=datetime.now(); today=now.replace(hour=0,minute=0,second=0,microsecond=0); week=now-timedelta(days=7)
        completed=c.execute("""select Name,LibraryName,FlowName,OriginalSize,FinalSize,ProcessingStarted,ProcessingEnded
                               from LibraryFile where IsDirectory=0 and Status=1 and ProcessingEnded>'1971-01-01'
                               order by ProcessingEnded desc""").fetchall()
        for r in completed:
            ended=_ff_dt(r['ProcessingEnded']); started=_ff_dt(r['ProcessingStarted'])
            saved=int(r['OriginalSize'] or 0)-int(r['FinalSize'] or 0)
            duration=max(0,int((ended-started).total_seconds())) if ended and started else 0
            result['periods']['all']['duration']+=duration
            if ended and ended>=week:
                result['periods']['week']['count']+=1; result['periods']['week']['saved']+=saved; result['periods']['week']['duration']+=duration
            if ended and ended>=today:
                result['periods']['today']['count']+=1; result['periods']['today']['saved']+=saved; result['periods']['today']['duration']+=duration
        result['periods']['all']['count']=result['summary']['processed']; result['periods']['all']['saved']=result['summary']['saved']

        for r in c.execute("""select Name,LibraryName,FlowName,ProcessingStarted from LibraryFile
                              where IsDirectory=0 and Status=2 order by ProcessingStarted asc limit 12"""):
            started=_ff_dt(r['ProcessingStarted'])
            result['current'].append({'name':_ff_file_name(r['Name']),'path':r['Name'],'library':r['LibraryName'] or 'Unknown library',
                                      'flow':r['FlowName'] or '','started':started.strftime('%H:%M') if started else '—',
                                      'elapsed':int((now-started).total_seconds()) if started else 0})
        for r in completed[:15]:
            ended=_ff_dt(r['ProcessingEnded']); original=int(r['OriginalSize'] or 0); final=int(r['FinalSize'] or 0)
            result['recent'].append({'name':_ff_file_name(r['Name']),'path':r['Name'],'library':r['LibraryName'] or 'Unknown library',
                                     'ended':ended.strftime('%d %b %H:%M') if ended else '—','original':original,'final':final,'saved':original-final})
        for r in c.execute("""select Name,LibraryName,FailureReason,DateModified from LibraryFile
                              where IsDirectory=0 and Status=4 order by DateModified desc limit 10"""):
            when=_ff_dt(r['DateModified'])
            result['failures'].append({'name':_ff_file_name(r['Name']),'path':r['Name'],'library':r['LibraryName'] or 'Unknown library',
                                       'reason':r['FailureReason'] or '','when':when.strftime('%d %b %H:%M') if when else '—'})
        for r in c.execute("""select coalesce(nullif(LibraryName,''),'Unknown') name,count(*) n,
                                     coalesce(sum(OriginalSize),0) o,coalesce(sum(FinalSize),0) f
                              from LibraryFile where IsDirectory=0 and Status=1 group by LibraryName order by (sum(OriginalSize)-sum(FinalSize)) desc"""):
            result['libraries'].append({'name':r['name'],'count':int(r['n']),'original':int(r['o'] or 0),'final':int(r['f'] or 0),
                                        'saved':int(r['o'] or 0)-int(r['f'] or 0)})
        c.close()
    except Exception as e:
        result['error']=f'{type(e).__name__}: {e}'
    return result

@app.get('/file-processing')
def file_processing():
    return render_template('fileflows.html', **_fileflows_dashboard())
# --- end FileFlows dashboard ------------------------------------------------


if __name__=='__main__':
    cleanup_plex_snapshots()
    if setting('discord_bot_enabled','0')=='1' and setting('discord_bot_token','').strip():
        threading.Thread(target=_discord_bot_worker,daemon=True,name='MyCouchDiscordBot').start()
    app.run(host='0.0.0.0',port=int(os.environ.get('PORT','8090')),debug=False)

# Development updater: controlled Python recovery test.

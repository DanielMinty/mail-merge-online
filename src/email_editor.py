"""Serve the editor and previews on a private loopback connection."""

import json
import secrets
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from rich_content import RichContentError, RichTemplate


ASSETS = Path(__file__).resolve().parent / 'assets' / 'email_editor'
MAX_REQUEST = 36 * 1024 * 1024
CSP = ("default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
       "img-src https: http: data: blob:; connect-src 'self'; frame-src 'self'; "
       "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


class EditorRequest(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def respond(self, code, content, content_type='application/json; charset=utf-8'):
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(content)))
        self.send_header('Content-Security-Policy', CSP)
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(content)

    def send_json(self, code, value):
        self.respond(code, json.dumps(value, ensure_ascii=False).encode())

    def session(self):
        _, _, path = self.path.partition('/')
        token, _, file = path.partition('/')
        state = self.server.editor.lookup(token)
        if self.headers.get('Host') != self.server.editor.host or state is None:
            self.send_json(404, {'error': 'This tab has expired. Open it again from Web Mail Merge.'})
            return None, None, None
        return token, file, state

    def do_GET(self):
        _, file, state = self.session()
        if state is None:
            return
        if file == 'data':
            self.send_json(200, state[1])
            return
        assets = {'': ('index.html', 'text/html'), 'editor.js': ('editor.js', 'text/javascript'),
                  'editor.css': ('editor.css', 'text/css')}
        if file not in assets:
            self.send_json(404, {'error': 'Page not found.'})
            return
        name, mime = assets[file]
        self.respond(200, (ASSETS / name).read_bytes(), mime + '; charset=utf-8')

    def do_POST(self):
        token, action, state = self.session()
        if state is None:
            return
        if action not in ('clean', 'save', 'cancel') or state[2] is None:
            self.send_json(404, {'error': 'This tab cannot edit a template.'})
            return
        if self.headers.get('Origin') != self.server.editor.origin or self.headers.get_content_type() != 'application/json':
            self.send_json(403, {'error': 'Open the editor from Web Mail Merge.'})
            return
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= MAX_REQUEST:
                raise ValueError
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict) or not isinstance(data.get('html'), str):
                raise ValueError
            if action == 'cancel':
                self.server.editor.finish(token, None)
                self.send_json(200, {})
                return
            template = RichTemplate(data['html'])
            html = template.for_editing()
            if action == 'save':
                if not template.has_content:
                    raise RichContentError('Add text or an image before saving.')
                if not self.server.editor.finish(token, html):
                    raise RichContentError('This editor tab has expired. Open it again from Web Mail Merge.')
            self.send_json(200, {'html': html} if action == 'clean' else {})
        except RichContentError as exc:
            self.send_json(400, {'error': str(exc)})
        except (ValueError, UnicodeError):
            self.send_json(400, {'error': 'The HTML could not be read. Try a smaller template or smaller images.'})


class EmailEditor:
    def __init__(self):
        self.sessions = {}
        self.lock = threading.Lock()
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), EditorRequest)
        self.server.editor = self
        self.host = f'127.0.0.1:{self.server.server_port}'
        self.origin = f'http://{self.host}'
        threading.Thread(target=self.server.serve_forever, daemon=True, name='email-editor').start()

    def lookup(self, token):
        with self.lock:
            return self.sessions.get(token)

    def finish(self, token, html):
        with self.lock:
            state = self.sessions.pop(token, None)
        if state and state[2]:
            state[2](html)
            return True
        return False

    def open(self, data, on_result=None):
        token = secrets.token_urlsafe(24)
        with self.lock:
            now = time.monotonic()
            self.sessions = {key: state for key, state in self.sessions.items()
                             if state[2] is not None or now - state[0] < 3600}
            self.sessions[token] = (now, data, on_result)
        if not webbrowser.open_new_tab(f'{self.origin}/{token}/'):
            with self.lock:
                self.sessions.pop(token, None)
            raise OSError('Could not open your default browser.')
        return token

    def revoke(self, token):
        with self.lock:
            self.sessions.pop(token, None)

    def close(self):
        self.server.shutdown()
        self.server.server_close()

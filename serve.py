#!/usr/bin/env python3
"""Start Motus-Touch on this computer only (127.0.0.1) and open it in your browser.

- No caching, so updates show up right away.
- Security headers on every file, including the AI model worker.
- Cross-origin isolation, which lets AI models use several CPU cores.
"""
import functools, http.server, json, os, signal, socket, subprocess, sys, threading, time, urllib.request, webbrowser
from importlib.util import find_spec
from pathlib import Path

ROOT = os.path.dirname(os.path.abspath(__file__))
CSP = ("default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; worker-src 'self'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data: blob:; connect-src 'self' blob:; object-src 'none'; base-uri 'none'; form-action 'none'")

WARM_LAMA_API = '/api/warm-lama'
WARM_LAMA_SIZE = 768


class LocalWarmLaMa:
    def __init__(self):
        root = Path(ROOT)
        self.warm = Path(os.environ.get('MOTUS_WARM_CHECKPOINT',
                         Path.home() / 'Documents/Personal/acne-pilot/warm-3k-best.pt')).expanduser()
        self.lama = Path(os.environ.get('MOTUS_LAMA_CHECKPOINT',
                         root.parent / 'motus-warm-lama/big-lama.pt')).expanduser()
        self.parser = root / 'models/face_parsing_bisenet_resnet18.onnx'
        self.models = None
        self.lock = threading.Lock()

    def available(self):
        return (all(path.is_file() for path in (self.warm, self.lama, self.parser))
                and all(find_spec(name) for name in ('torch', 'onnxruntime', 'PIL', 'numpy', 'scipy')))

    def retouch(self, payload):
        from io import BytesIO
        import numpy as np
        import torch
        from PIL import Image, UnidentifiedImageError
        from tools.warm_lama.motus_warm_lama_auto import load_models, panel, repair

        try:
            with Image.open(BytesIO(payload), formats=['PNG']) as photo:
                if photo.size != (WARM_LAMA_SIZE, WARM_LAMA_SIZE):
                    raise ValueError('Expected a 768×768 PNG')
                original = np.asarray(photo.convert('RGB'), dtype=np.float32)
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as error:
            raise ValueError('Invalid PNG crop') from error

        device = torch.device('cpu')
        with self.lock:
            if self.models is None:
                self.models = load_models(self.warm, self.lama, self.parser, device)
            _, _, edited = repair(original, *self.models, device)
        return panel(edited).tobytes()


warm_lama = LocalWarmLaMa()


class Handler(http.server.SimpleHTTPRequestHandler):
    extensions_map = {**http.server.SimpleHTTPRequestHandler.extensions_map,
                      '.js': 'text/javascript', '.mjs': 'text/javascript', '.wasm': 'application/wasm', '.onnx': 'application/octet-stream'}

    def end_headers(self):
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Security-Policy', CSP)
        self.send_header('Cross-Origin-Opener-Policy', 'same-origin')
        self.send_header('Cross-Origin-Embedder-Policy', 'require-corp')
        self.send_header('X-Content-Type-Options', 'nosniff')
        super().end_headers()

    def log_message(self, *args):
        pass

    def api_response(self, content_type, body):
        self.send_response(200)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == WARM_LAMA_API:
            self.api_response('application/json', json.dumps({
                'available': warm_lama.available(), 'size': WARM_LAMA_SIZE,
            }).encode())
        else:
            super().do_GET()

    def do_POST(self):
        if self.path != WARM_LAMA_API:
            self.send_error(404)
            return
        host = self.headers.get('Host')
        port = self.server.server_port
        if host not in (f'127.0.0.1:{port}', f'localhost:{port}') or self.headers.get('Origin') != f'http://{host}':
            self.send_error(403)
            return
        if self.headers.get_content_type() != 'image/png':
            self.send_error(415)
            return
        length = self.headers.get('Content-Length', '')
        if not length.isascii() or not length.isdecimal() or len(length) > 7 or not 0 < int(length) <= 4 * 1024 * 1024:
            self.send_error(413)
            return
        if not warm_lama.available():
            self.send_error(503, 'Warm + LaMa model files or Python packages are missing')
            return
        self.connection.settimeout(10)
        try:
            body = self.rfile.read(int(length))
        except TimeoutError:
            self.send_error(408)
            return
        try:
            edited = warm_lama.retouch(body)
        except ValueError:
            self.send_error(400, 'Expected a valid 768×768 PNG')
            return
        except Exception as error:
            print(f'Warm + LaMa failed: {error}', file=sys.stderr)
            self.send_error(500, 'Warm + LaMa could not retouch this crop')
            return
        self.api_response('application/octet-stream', edited)


PORT = 4173   # always the same address: the browser keeps your library per address


BROWSERS = {'chrome': 'Google Chrome', 'edge': 'Microsoft Edge'}
CHOICE = (sys.argv[1] if len(sys.argv) > 1 else 'chrome').lower()


def open_browser(url):
    # Open the chosen browser on a Mac (Chrome unless told "edge"), otherwise the default browser
    if sys.platform == 'darwin' and CHOICE in BROWSERS and subprocess.call(['open', '-a', BROWSERS[CHOICE], url], stderr=subprocess.DEVNULL) == 0:
        return
    webbrowser.open(url)


def port_in_use():
    with socket.socket() as s:
        return s.connect_ex(('127.0.0.1', PORT)) == 0


def stale_servers():
    """PIDs of old Python web servers (http.server / serve.py) listening on our port. Mac/Linux only."""
    try:
        pids = subprocess.run(['lsof', '-nP', f'-iTCP:{PORT}', '-sTCP:LISTEN', '-t'], capture_output=True, text=True, timeout=5).stdout.split()
    except Exception:
        return []
    found = []
    for pid in pids:
        try:
            cmd = subprocess.run(['ps', '-o', 'command=', '-p', pid], capture_output=True, text=True, timeout=5).stdout
        except Exception:
            continue
        if 'python' in cmd.lower() and ('http.server' in cmd or 'serve.py' in cmd) and int(pid) != os.getpid():
            found.append(int(pid))
    return found


def stop_stale():
    pids = stale_servers()
    if not pids:
        return False
    print('Stopping an older Motus-Touch server…')
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    for _ in range(30):
        if not port_in_use():
            return True
        time.sleep(.1)
    return not port_in_use()


def same_app_running(url):
    try:
        with urllib.request.urlopen(url + 'index.html', timeout=2) as r, open(os.path.join(ROOT, 'index.html'), 'rb') as f:
            if r.read() != f.read():
                return False
        with urllib.request.urlopen(url.rstrip('/') + WARM_LAMA_API, timeout=2) as response:
            return json.load(response).get('size') == WARM_LAMA_SIZE
    except Exception:
        return False


if __name__ == '__main__':
    url = f'http://127.0.0.1:{PORT}/'
    if port_in_use():
        if same_app_running(url):
            print(f'Motus-Touch is already running. Opening {url}')
            open_browser(url)
            sys.exit(0)
        if not stop_stale():
            print(f'Another program is using {url}, so Motus-Touch can\'t start.\n'
                  'Close other Motus-Touch Terminal windows (or restart the Mac), then double-click the starter again.')
            input('Press Return to close this window.')
            sys.exit(1)
    server = http.server.ThreadingHTTPServer(('127.0.0.1', PORT), functools.partial(Handler, directory=ROOT))
    print(f'Motus-Touch is running at {url}\nKeep this window open while you edit. Press Ctrl+C to stop.')
    threading.Timer(.6, lambda: open_browser(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\nStopped.')

#!/usr/bin/env python3
"""
LinkedIn Poster - publish posts to your own LinkedIn profile via the official API.

No third-party dependencies: Python 3.9+ standard library only.

Usage:
    python linkedin_poster.py                 # start the web app at http://localhost:8000
    python linkedin_poster.py login           # sign in with LinkedIn (opens browser)
    python linkedin_poster.py post "Hello!"   # publish a text post from the terminal
    python linkedin_poster.py post -f post.txt --image photo.jpg
    python linkedin_poster.py whoami          # show the signed-in account
    python linkedin_poster.py logout          # delete the saved token

Configuration (environment variables or a .env file next to this script):
    LINKEDIN_CLIENT_ID       required - from your LinkedIn developer app
    LINKEDIN_CLIENT_SECRET   required - from your LinkedIn developer app
    LINKEDIN_REDIRECT_URI    optional - default http://localhost:8000/callback
    LINKEDIN_API_VERSION     optional - YYYYMM, default below
    PORT                     optional - default 8000
"""

from __future__ import annotations

import argparse
import base64
import html
import json
import mimetypes
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOKEN_DIR = Path.home() / ".linkedin_poster"
TOKEN_FILE = TOKEN_DIR / "token.json"

AUTH_URL = "https://www.linkedin.com/oauth/v2/authorization"
TOKEN_URL = "https://www.linkedin.com/oauth/v2/accessToken"
USERINFO_URL = "https://api.linkedin.com/v2/userinfo"
POSTS_URL = "https://api.linkedin.com/rest/posts"
IMAGES_INIT_URL = "https://api.linkedin.com/rest/images?action=initializeUpload"
SCOPES = "openid profile w_member_social"

DEFAULT_API_VERSION = "202611"
MAX_POST_CHARS = 3000
MAX_IMAGE_BYTES = 8 * 1024 * 1024


# --------------------------------------------------------------------------- config

def load_dotenv(path: Path = HERE / ".env") -> None:
    """Minimal .env loader: KEY=VALUE lines; does not override real env vars."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), value)


class Config:
    def __init__(self) -> None:
        load_dotenv()
        self.client_id = os.environ.get("LINKEDIN_CLIENT_ID", "").strip()
        self.client_secret = os.environ.get("LINKEDIN_CLIENT_SECRET", "").strip()
        self.port = int(os.environ.get("PORT", "8000"))
        self.redirect_uri = os.environ.get(
            "LINKEDIN_REDIRECT_URI", f"http://localhost:{self.port}/callback"
        ).strip()
        self.api_version = os.environ.get("LINKEDIN_API_VERSION", DEFAULT_API_VERSION).strip()

    def require_credentials(self) -> None:
        if not self.client_id or not self.client_secret:
            raise LinkedInError(
                "LINKEDIN_CLIENT_ID and LINKEDIN_CLIENT_SECRET are not set. "
                "Copy .env.example to .env and fill them in (see README.md)."
            )


# --------------------------------------------------------------------------- API client

class LinkedInError(Exception):
    pass


def _http(method: str, url: str, *, headers: dict | None = None, data: bytes | None = None,
          timeout: int = 60) -> tuple[int, dict, bytes]:
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as e:
        body = e.read()
        try:
            detail = json.loads(body).get("message") or body.decode("utf-8", "replace")
        except Exception:
            detail = body.decode("utf-8", "replace")
        raise LinkedInError(f"LinkedIn API error {e.code}: {detail}") from None
    except urllib.error.URLError as e:
        raise LinkedInError(f"Network error contacting LinkedIn: {e.reason}") from None


def save_token(token: dict) -> None:
    TOKEN_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    TOKEN_FILE.write_text(json.dumps(token, indent=2), encoding="utf-8")
    try:
        os.chmod(TOKEN_FILE, 0o600)
    except OSError:
        pass


def load_token() -> dict | None:
    if not TOKEN_FILE.exists():
        return None
    try:
        token = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if token.get("expires_at", 0) <= time.time() + 60:
        return None
    return token


def delete_token() -> None:
    if TOKEN_FILE.exists():
        TOKEN_FILE.unlink()


def authorization_url(cfg: Config, state: str) -> str:
    params = {
        "response_type": "code",
        "client_id": cfg.client_id,
        "redirect_uri": cfg.redirect_uri,
        "state": state,
        "scope": SCOPES,
    }
    return f"{AUTH_URL}?{urllib.parse.urlencode(params)}"


def exchange_code(cfg: Config, code: str) -> dict:
    data = urllib.parse.urlencode({
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": cfg.redirect_uri,
        "client_id": cfg.client_id,
        "client_secret": cfg.client_secret,
    }).encode()
    _, _, body = _http("POST", TOKEN_URL, data=data,
                       headers={"Content-Type": "application/x-www-form-urlencoded"})
    payload = json.loads(body)
    access_token = payload["access_token"]
    profile = fetch_userinfo(access_token)
    token = {
        "access_token": access_token,
        "expires_at": time.time() + int(payload.get("expires_in", 0)),
        "person_urn": f"urn:li:person:{profile['sub']}",
        "name": profile.get("name", ""),
        "picture": profile.get("picture", ""),
    }
    save_token(token)
    return token


def fetch_userinfo(access_token: str) -> dict:
    _, _, body = _http("GET", USERINFO_URL,
                       headers={"Authorization": f"Bearer {access_token}"})
    return json.loads(body)


def _rest_headers(cfg: Config, token: dict) -> dict:
    return {
        "Authorization": f"Bearer {token['access_token']}",
        "LinkedIn-Version": cfg.api_version,
        "X-Restli-Protocol-Version": "2.0.0",
        "Content-Type": "application/json",
    }


# LinkedIn's post "commentary" uses its "little text" format, where these characters
# have special meaning. Unescaped, they can make LinkedIn silently cut the post short.
# '#' is left alone so that #hashtags keep working.
_RESERVED = re.compile(r"([\\|{}@\[\]()<>*_~])")


def escape_commentary(text: str) -> str:
    return _RESERVED.sub(r"\\\1", text)


def upload_image(cfg: Config, token: dict, data: bytes) -> str:
    if len(data) > MAX_IMAGE_BYTES:
        raise LinkedInError("Image is larger than 8 MB.")
    init_body = json.dumps({"initializeUploadRequest": {"owner": token["person_urn"]}}).encode()
    _, _, body = _http("POST", IMAGES_INIT_URL, headers=_rest_headers(cfg, token), data=init_body)
    value = json.loads(body)["value"]
    _http("PUT", value["uploadUrl"], data=data, timeout=120,
          headers={"Authorization": f"Bearer {token['access_token']}",
                   "Content-Type": "application/octet-stream"})
    return value["image"]


def create_post(cfg: Config, token: dict, text: str, *, visibility: str = "PUBLIC",
                image: bytes | None = None, image_alt: str = "") -> str:
    text = text.strip()
    if not text:
        raise LinkedInError("Post text is empty.")
    if len(text) > MAX_POST_CHARS:
        raise LinkedInError(f"Post is {len(text)} characters; LinkedIn allows {MAX_POST_CHARS}.")
    if visibility not in ("PUBLIC", "CONNECTIONS"):
        raise LinkedInError("Visibility must be PUBLIC or CONNECTIONS.")

    post = {
        "author": token["person_urn"],
        "commentary": escape_commentary(text),
        "visibility": visibility,
        "distribution": {
            "feedDistribution": "MAIN_FEED",
            "targetEntities": [],
            "thirdPartyDistributionChannels": [],
        },
        "lifecycleState": "PUBLISHED",
        "isReshareDisabledByAuthor": False,
    }
    if image:
        media = {"id": upload_image(cfg, token, image)}
        if image_alt:
            media["altText"] = image_alt[:4086]
        post["content"] = {"media": media}

    _, headers, _ = _http("POST", POSTS_URL, headers=_rest_headers(cfg, token),
                          data=json.dumps(post).encode())
    post_urn = headers.get("x-restli-id", "")
    return f"https://www.linkedin.com/feed/update/{post_urn}/" if post_urn else ""


# --------------------------------------------------------------------------- web app

PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>LinkedIn Poster</title>
<style>
  :root { --blue:#0a66c2; --bg:#f4f2ee; --card:#fff; --text:#1d2226; --muted:#666; --line:#e0dfdc; }
  * { box-sizing:border-box; }
  body { margin:0; font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
         background:var(--bg); color:var(--text); }
  main { max-width:640px; margin:40px auto; padding:0 16px; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:20px; }
  h1 { font-size:20px; margin:0 0 16px; }
  .who { display:flex; align-items:center; gap:10px; margin-bottom:14px; }
  .who img { width:40px; height:40px; border-radius:50%; }
  .who .name { font-weight:600; }
  .who a { margin-left:auto; color:var(--muted); font-size:13px; }
  textarea { width:100%; min-height:220px; padding:12px; border:1px solid var(--line); border-radius:8px;
             font:inherit; resize:vertical; }
  textarea:focus, input:focus, select:focus { outline:2px solid var(--blue); outline-offset:-1px; }
  .row { display:flex; flex-wrap:wrap; gap:12px; align-items:center; margin-top:12px; }
  .count { margin-left:auto; color:var(--muted); font-size:13px; }
  .count.over { color:#b24020; font-weight:600; }
  select, input[type=text] { padding:7px 10px; border:1px solid var(--line); border-radius:6px; font:inherit; }
  input[type=text] { flex:1; min-width:200px; }
  button, .btn { background:var(--blue); color:#fff; border:0; border-radius:20px; padding:9px 22px;
                 font:inherit; font-weight:600; cursor:pointer; text-decoration:none; display:inline-block; }
  button:disabled { opacity:.5; cursor:default; }
  #preview { max-width:100%; max-height:240px; border-radius:8px; margin-top:12px; display:none; }
  .msg { margin-top:14px; padding:10px 12px; border-radius:8px; display:none; }
  .msg.ok { background:#e6f4ea; display:block; }
  .msg.err { background:#fde8e4; display:block; }
  .hint { color:var(--muted); font-size:13px; }
</style></head>
<body><main><div class="card">
<h1>LinkedIn Poster</h1>
{{BODY}}
</div></main></body></html>
"""

LOGIN_BODY = """
<p>Sign in with LinkedIn once to let this app publish posts to your profile.
The access token is stored only on this computer and lasts about 60 days.</p>
<a class="btn" href="/login">Sign in with LinkedIn</a>
{{ERROR}}
"""

SETUP_BODY = """
<p class="msg err" style="display:block">{{ERROR}}</p>
<p class="hint">Restart the app after setting the credentials.</p>
"""

COMPOSE_BODY = """
<div class="who">
  {{AVATAR}}<span class="name">{{NAME}}</span>
  <a href="/logout">Sign out</a>
</div>
<form id="f">
  <textarea id="text" placeholder="What do you want to talk about?" autofocus></textarea>
  <div class="row">
    <select id="visibility">
      <option value="PUBLIC">Anyone</option>
      <option value="CONNECTIONS">Connections only</option>
    </select>
    <label class="hint">Image: <input type="file" id="image" accept="image/png,image/jpeg,image/gif"></label>
    <span class="count" id="count">0 / 3000</span>
  </div>
  <img id="preview" alt="">
  <div class="row" id="altrow" style="display:none">
    <input type="text" id="alt" placeholder="Image description (alt text, optional)">
  </div>
  <div class="row">
    <button id="send" type="submit">Post to LinkedIn</button>
    <span class="hint">Ctrl/Cmd + Enter to post</span>
  </div>
</form>
<div id="msg" class="msg"></div>
<script>
const $ = id => document.getElementById(id);
const text = $("text"), count = $("count"), send = $("send"), msg = $("msg");
let imageB64 = null;
function update() {
  const n = text.value.trim().length;
  count.textContent = n + " / 3000";
  count.classList.toggle("over", n > 3000);
  send.disabled = n === 0 || n > 3000;
}
text.addEventListener("input", update); update();
text.addEventListener("keydown", e => {
  if ((e.ctrlKey || e.metaKey) && e.key === "Enter") $("f").requestSubmit();
});
$("image").addEventListener("change", e => {
  const file = e.target.files[0];
  imageB64 = null; $("preview").style.display = "none"; $("altrow").style.display = "none";
  if (!file) return;
  if (file.size > 8 * 1024 * 1024) { show("Image must be under 8 MB.", false); e.target.value = ""; return; }
  const reader = new FileReader();
  reader.onload = () => {
    $("preview").src = reader.result; $("preview").style.display = "block";
    $("altrow").style.display = "flex";
    imageB64 = reader.result.split(",")[1];
  };
  reader.readAsDataURL(file);
});
function show(t, ok, link) {
  msg.className = "msg " + (ok ? "ok" : "err");
  msg.textContent = t;
  if (link) { const a = document.createElement("a"); a.href = link; a.target = "_blank";
              a.textContent = " View post"; msg.appendChild(a); }
}
$("f").addEventListener("submit", async e => {
  e.preventDefault();
  if (!confirm("Publish this post to LinkedIn now?")) return;
  send.disabled = true; send.textContent = "Posting…";
  try {
    const r = await fetch("/api/post", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({text: text.value, visibility: $("visibility").value,
                            image: imageB64, image_alt: $("alt").value})
    });
    const data = await r.json();
    if (!r.ok) throw new Error(data.error || "Failed to post");
    show("Posted!", true, data.url);
    text.value = ""; $("image").value = ""; $("alt").value = ""; imageB64 = null;
    $("preview").style.display = "none"; $("altrow").style.display = "none";
  } catch (err) {
    show(err.message, false);
  } finally {
    send.textContent = "Post to LinkedIn"; update();
  }
});
</script>
"""


def make_handler(cfg: Config):
    pending_states: set[str] = set()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            sys.stderr.write("  %s\n" % (fmt % args))

        def _send(self, status: int, body: str | bytes, ctype: str = "text/html; charset=utf-8",
                  extra: dict | None = None):
            data = body.encode() if isinstance(body, str) else body
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _page(self, body: str, status: int = 200):
            self._send(status, PAGE.replace("{{BODY}}", body))

        def _redirect(self, location: str):
            self._send(302, "", extra={"Location": location})

        def _json(self, status: int, obj: dict):
            self._send(status, json.dumps(obj), "application/json")

        def do_GET(self):
            url = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(url.query)
            try:
                cfg.require_credentials()
            except LinkedInError as e:
                return self._page(SETUP_BODY.replace("{{ERROR}}", html.escape(str(e))))

            if url.path == "/":
                token = load_token()
                if not token:
                    return self._page(LOGIN_BODY.replace("{{ERROR}}", ""))
                avatar = (f'<img src="{html.escape(token["picture"])}" alt="">'
                          if token.get("picture") else "")
                body = (COMPOSE_BODY.replace("{{AVATAR}}", avatar)
                        .replace("{{NAME}}", html.escape(token.get("name") or "Signed in")))
                return self._page(body)

            if url.path == "/login":
                state = secrets.token_urlsafe(24)
                pending_states.add(state)
                return self._redirect(authorization_url(cfg, state))

            if url.path == "/callback":
                state = qs.get("state", [""])[0]
                if "error" in qs:
                    err = qs.get("error_description", qs["error"])[0]
                    return self._page(LOGIN_BODY.replace(
                        "{{ERROR}}", f'<p class="msg err">{html.escape(err)}</p>'))
                if state not in pending_states:
                    return self._page(LOGIN_BODY.replace(
                        "{{ERROR}}", '<p class="msg err">Login expired or invalid. Try again.</p>'), 400)
                pending_states.discard(state)
                try:
                    exchange_code(cfg, qs.get("code", [""])[0])
                except LinkedInError as e:
                    return self._page(LOGIN_BODY.replace(
                        "{{ERROR}}", f'<p class="msg err">{html.escape(str(e))}</p>'))
                return self._redirect("/")

            if url.path == "/logout":
                delete_token()
                return self._redirect("/")

            self._send(404, "Not found", "text/plain")

        def do_POST(self):
            if self.path != "/api/post":
                return self._send(404, "Not found", "text/plain")
            # Only accept same-origin requests so other websites can't post on your behalf.
            origin = self.headers.get("Origin", "")
            host = self.headers.get("Host", "")
            if origin and urllib.parse.urlparse(origin).netloc != host:
                return self._json(403, {"error": "Cross-origin request refused."})
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return self._json(415, {"error": "Expected JSON."})
            token = load_token()
            if not token:
                return self._json(401, {"error": "Not signed in (or token expired). Reload the page."})
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length > 16 * 1024 * 1024:
                    return self._json(413, {"error": "Request too large."})
                req = json.loads(self.rfile.read(length))
                image = base64.b64decode(req["image"]) if req.get("image") else None
                url = create_post(cfg, token, req.get("text", ""),
                                  visibility=req.get("visibility", "PUBLIC"),
                                  image=image, image_alt=req.get("image_alt", ""))
                return self._json(200, {"ok": True, "url": url})
            except LinkedInError as e:
                return self._json(400, {"error": str(e)})
            except (ValueError, KeyError) as e:
                return self._json(400, {"error": f"Bad request: {e}"})

    return Handler


def serve(cfg: Config, open_browser: bool = True) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", cfg.port), make_handler(cfg))
    url = f"http://localhost:{cfg.port}/"
    print(f"LinkedIn Poster running at {url}  (Ctrl+C to stop)")
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()


# --------------------------------------------------------------------------- CLI

def cli_login(cfg: Config) -> dict:
    """Run a one-shot local server to complete OAuth from the terminal."""
    cfg.require_credentials()
    state = secrets.token_urlsafe(24)
    result: dict = {}
    done = threading.Event()

    class CallbackHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if qs.get("state", [""])[0] != state:
                msg = "Invalid state."
            elif "error" in qs:
                msg = qs.get("error_description", qs["error"])[0]
            else:
                try:
                    result["token"] = exchange_code(cfg, qs["code"][0])
                    msg = "Signed in. You can close this tab."
                except LinkedInError as e:
                    msg = str(e)
            body = PAGE.replace("{{BODY}}", f"<p>{html.escape(msg)}</p>").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)
            done.set()

    server = ThreadingHTTPServer(("127.0.0.1", cfg.port), CallbackHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    auth = authorization_url(cfg, state)
    print("Opening LinkedIn sign-in in your browser. If it doesn't open, visit:\n" + auth)
    webbrowser.open(auth)
    done.wait(timeout=300)
    server.shutdown()
    if "token" not in result:
        raise LinkedInError("Sign-in did not complete.")
    print(f"Signed in as {result['token'].get('name')}.")
    return result["token"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Post to LinkedIn from your computer.")
    sub = parser.add_subparsers(dest="cmd")

    p_serve = sub.add_parser("serve", help="start the web app (default)")
    p_serve.add_argument("--no-browser", action="store_true", help="don't open a browser tab")

    sub.add_parser("login", help="sign in with LinkedIn")
    sub.add_parser("logout", help="delete the saved token")
    sub.add_parser("whoami", help="show the signed-in account")

    p_post = sub.add_parser("post", help="publish a post")
    p_post.add_argument("text", nargs="?", help="post text (or use -f / stdin)")
    p_post.add_argument("-f", "--file", help="read post text from a file ('-' for stdin)")
    p_post.add_argument("--image", help="attach an image (JPG, PNG, GIF)")
    p_post.add_argument("--alt", default="", help="alt text for the image")
    p_post.add_argument("--connections", action="store_true",
                        help="visible to connections only (default: anyone)")
    p_post.add_argument("-y", "--yes", action="store_true", help="skip the confirmation prompt")

    args = parser.parse_args(argv)
    cfg = Config()

    try:
        if args.cmd in (None, "serve"):
            serve(cfg, open_browser=not getattr(args, "no_browser", False))
        elif args.cmd == "login":
            cli_login(cfg)
        elif args.cmd == "logout":
            delete_token()
            print("Signed out.")
        elif args.cmd == "whoami":
            token = load_token()
            print(f"Signed in as {token.get('name')} ({token['person_urn']})" if token
                  else "Not signed in.")
        elif args.cmd == "post":
            if args.file:
                text = (sys.stdin.read() if args.file == "-"
                        else Path(args.file).read_text(encoding="utf-8"))
            elif args.text:
                text = args.text
            elif not sys.stdin.isatty():
                text = sys.stdin.read()
            else:
                parser.error("give the post text, -f FILE, or pipe text on stdin")
            image = Path(args.image).read_bytes() if args.image else None
            if args.image and not (mimetypes.guess_type(args.image)[0] or "").startswith("image/"):
                raise LinkedInError("--image must be a JPG, PNG or GIF file.")

            token = load_token() or cli_login(cfg)
            if not args.yes:
                print(f"--- Posting as {token.get('name')} "
                      f"({'connections' if args.connections else 'anyone'}) ---\n{text.strip()}\n---")
                if input("Publish now? [y/N] ").strip().lower() not in ("y", "yes"):
                    print("Cancelled.")
                    return 1
            url = create_post(cfg, token, text,
                              visibility="CONNECTIONS" if args.connections else "PUBLIC",
                              image=image, image_alt=args.alt)
            print(f"Posted! {url}")
    except LinkedInError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

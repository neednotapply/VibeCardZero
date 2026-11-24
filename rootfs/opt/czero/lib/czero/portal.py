"""Sign-in pages (captive portals): finding them, and signing in to xfinitywifi.

    check()                 'online', 'offline', or the URL of the sign-in page in the way
    sign_in(url, user, pw)  work through the sign-in pages like a person would: follow the
                            sign-in link, fill in the Xfinity ID and password, submit,
                            follow the pages that pass you along. Returns a Result.
    XfinitySigner           czerod's helper (via czero.wifi.Roamer): signs in on xfinitywifi,
                            backs off after failures, stops for good on a rejected password
    status_text()           the last attempt, for Settings

Xfinity remembers a device by its hardware address after it signs in once, so later joins
usually go straight through (czero.wifi keeps that address fixed on xfinitywifi).

The password is only ever sent over HTTPS, certificate checked, to Xfinity's or Comcast's
own servers, so a fake "xfinitywifi" hotspot can't collect it. CAPTCHAs are never answered:
they need a person. Each step is logged (page address without its query, title, form
fields' names and types, status), never what was typed, so a changed page can be fixed
from the log: journalctl -u czerod | grep portal
"""
import hashlib
import html.parser
import http.client
import http.cookiejar
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

PROBES = [("http://network-test.debian.org/nm", b"NetworkManager is online"),
          ("http://connectivitycheck.gstatic.com/generate_204", None)]     # None: expects 204
UA = "Mozilla/5.0 (X11; Linux aarch64) czero-os (sign-in helper)"
TRUSTED = ("xfinity.com", "comcast.net", "comcast.com")
STATUS = "/run/czero/xfinity.json"
LOCK = "/run/czero/portal.lock"

USER_RX = re.compile(r"user|login|e-?mail|account|ident|xfinity.?id|^id$|uid", re.I)
CAPTCHA_RX = re.compile(r"captcha|hcaptcha|turnstile|are you a (?:human|robot)", re.I)
SIGNIN_RX = re.compile(r"sign\s*-?\s*in|log\s*-?\s*in|xfinity\s*id|existing customer", re.I)
AVOID_RX = re.compile(r"\bpass(?!word)|purchase|\bbuy\b|complimentary|trial|free|guest|"
                      r"sign\s*-?\s*up|create|forgot|reset|help|support|privacy|terms", re.I)
JS_GO_RX = re.compile(r"""(?:window\.|document\.|top\.|self\.)?location(?:\.href)?\s*=\s*["']([^"']+)["']"""
                      r"""|location\.(?:replace|assign)\(\s*["']([^"']+)["']""")
JS_SUBMIT_RX = re.compile(r"\.submit\(\s*\)")


class Result:
    """ok, kind (signed-in, rejected, captcha, unsupported, untrusted, error), message."""

    def __init__(self, ok, kind, message):
        self.ok, self.kind, self.message = ok, kind, message

    def __repr__(self):
        return f"Result({self.ok}, {self.kind!r}, {self.message!r})"


# is the internet there? ----------------------------------------------------------------------
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _opener(*handlers):
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), *handlers)


def check(timeout=8):
    """'online', 'offline' (no answer at all), or the URL of a sign-in page that answered in
    place of the test page."""
    opener = _opener(_NoRedirect)
    for url, expect in PROBES:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Cache-Control": "no-cache"})
        try:
            with opener.open(req, timeout=timeout) as r:
                status, body, final = r.status, r.read(65536), r.geturl()
        except urllib.error.HTTPError as e:      # a redirect (not followed) or an error page
            loc = e.headers.get("Location") if e.headers else None
            if 300 <= e.code < 400 and loc:
                return urllib.parse.urljoin(url, loc)
            if e.code >= 500 and e.code != 511:   # the test server's own trouble (511: a portal)
                continue
            status, body, final = e.code, (e.read(65536) if e.fp else b""), url
        except (OSError, http.client.HTTPException, ValueError):
            continue                             # no DNS, no route, timed out: try the next
        if (status == 204 and expect is None) or (expect and status == 200 and body.startswith(expect)):
            return "online"
        page = _Page.of(body.decode("utf-8", "replace"))
        return urllib.parse.urljoin(final, page.next_url() or "") or url
    return "offline"


# reading pages ---------------------------------------------------------------------------------
class _Page(html.parser.HTMLParser):
    """The parts of an HTML page that matter for signing in."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.forms, self.links, self.scripts, self.refresh = [], [], [], None
        self.title, self.text, self.onload = "", [], ""
        self._form = self._a = self._button = None
        self._in = None

    @classmethod
    def of(cls, text):
        p = cls()
        try:
            p.feed(text)
            p.close()
        except Exception:      # html.parser copes with most junk; keep what it got
            pass
        return p

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "form":
            self._form = {"action": a.get("action", ""), "method": a.get("method", "get").lower(),
                          "id": a.get("id") or a.get("name", ""), "inputs": []}
            self.forms.append(self._form)
        elif tag in ("input", "button", "select", "textarea") and self._form is not None:
            kind = a.get("type", "").lower() or {"input": "text", "button": "submit"}.get(tag, tag)
            field = {"type": kind, "name": a.get("name", ""), "value": a.get("value", ""),
                     "checked": "checked" in a, "required": "required" in a,
                     "id": a.get("id", ""), "hint": " ".join(a.get(k, "") for k in
                                                             ("id", "autocomplete", "placeholder", "aria-label")),
                     "text": ""}
            self._form["inputs"].append(field)
            if tag == "button":
                self._button = field
        elif tag == "a" and a.get("href"):
            self._a = {"href": a["href"], "text": a.get("aria-label", "") + a.get("title", "")}
            self.links.append(self._a)
        elif tag == "meta" and a.get("http-equiv", "").lower() == "refresh":
            m = re.search(r"url\s*=\s*['\"]?([^'\">]+)", a.get("content", ""), re.I)
            if m:
                self.refresh = m.group(1).strip()
        elif tag == "body":
            self.onload = a.get("onload", "")
        if tag in ("title", "script", "style"):
            self._in = tag

    def handle_endtag(self, tag):
        if tag == "form":
            self._form = None
        elif tag == "a":
            self._a = None
        elif tag == "button":
            self._button = None
        if tag == self._in:
            self._in = None

    def handle_data(self, data):
        if self._in == "script":
            self.scripts.append(data)
        elif self._in == "title":
            self.title += data
        elif self._in != "style":
            if self._a is not None:
                self._a["text"] += data
            if self._button is not None:
                self._button["text"] += data
            self.text.append(data)

    def visible_text(self):
        return re.sub(r"\s+", " ", " ".join(self.text)).strip()

    def next_url(self):
        """Where the page sends you by itself: meta refresh or a script setting location."""
        if self.refresh:
            return self.refresh
        for s in self.scripts + [self.onload]:
            m = JS_GO_RX.search(s)
            if m:
                return m.group(1) or m.group(2)
        return None


def _visible(form):
    return [f for f in form["inputs"] if f["type"] not in ("hidden", "submit", "button", "image", "reset")]


def _password_field(form):
    """The password field of a sign-in form (a sign-up form, with two, doesn't count)."""
    pws = [f for f in form["inputs"] if f["type"] == "password"]
    return pws[0] if len(pws) == 1 else None


def _user_field(form, strict=False):
    """The Xfinity ID field: one named like it, or (not strict) the first text field."""
    texts = [f for f in form["inputs"] if f["type"] in ("text", "email", "tel")]
    return next((f for f in texts if USER_RX.search(f["name"] + " " + f["hint"])),
                None if strict or not texts else texts[0])


def _form_data(form, fill):
    """The fields a browser would send, with fill = {field name: value} typed in."""
    data, submitted = [], False
    for f in form["inputs"]:
        name, kind = f["name"], f["type"]
        if not name:
            continue
        if name in fill:
            data.append((name, fill[name]))
        elif kind in ("checkbox", "radio"):
            if f["checked"] or (kind == "checkbox" and f["required"]):
                data.append((name, f["value"] or "on"))
        elif kind in ("submit", "image"):
            if not submitted:            # the first button, as if it was clicked
                data.append((name, f["value"]))
                submitted = True
        elif kind not in ("button", "reset", "file"):
            data.append((name, f["value"]))
    return data


def _trusted(url, trusted, https_only):
    u = urllib.parse.urlsplit(url)
    host = (u.hostname or "").lower()
    ok_host = any(host == t or host.endswith("." + t) for t in trusted)
    return ok_host and (u.scheme == "https" or not https_only)


def _where(url):
    u = urllib.parse.urlsplit(url)
    return f"{u.scheme}://{u.netloc}{u.path}"


def _describe(page, base):
    forms = []
    for f in page.forms:
        names = ",".join(f"{x['name'] or '?'}:{x['type']}" for x in _visible(f))
        hidden = sum(1 for x in f["inputs"] if x["type"] == "hidden")
        forms.append(f"[{f['method']} {_where(urllib.parse.urljoin(base, f['action'] or base))} "
                     f"{names or '-'} +{hidden} hidden]")
    return " ".join(forms) or "no forms"


# signing in ------------------------------------------------------------------------------------
def sign_in(url, user, password, log=print, trusted=TRUSTED, https_only=True, steps=14,
            online=None, opener=None):
    """Work through sign-in pages starting at url (from check()). Returns a Result."""
    online = online or (lambda: check() == "online")
    if opener is None:
        opener = _opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    data, method, sent_password, seen = None, "GET", False, {}
    if online():
        return Result(True, "signed-in", "already online")
    for n in range(1, steps + 1):
        try:
            final, status, body = _fetch(opener, url, data)
        except (OSError, http.client.HTTPException, ValueError) as e:
            log(f"[portal] {n}: {method} {_where(url)} failed: {e}")
            return Result(False, "error", f"couldn't load {urllib.parse.urlsplit(url).hostname}: {e}")
        page = _Page.of(body)
        log(f"[portal] {n}: {method} {_where(url)} -> {status} {_where(final)} "
            f"{page.title.strip()[:50]!r} {_describe(page, final)}")
        url, data, method = final, None, "GET"
        if online():
            return Result(True, "signed-in", "signed in")
        key = (_where(final), _describe(page, final))
        seen[key] = seen.get(key, 0) + 1
        if seen[key] > 2:
            log(f"[portal] the same page keeps coming back; it says: {page.visible_text()[:200]!r}")
            return Result(False, "unsupported", "the sign-in page keeps coming back")
        if CAPTCHA_RX.search(body):
            return Result(False, "captcha", "the sign-in page asks for a CAPTCHA, which needs a person")

        pw_form = next((f for f in page.forms if _password_field(f)), None)
        user_form = next((f for f in page.forms if _user_field(f, strict=True)
                          and not any(x["type"] == "password" for x in f["inputs"])
                          and len(_visible(f)) <= 2), None)    # step one of two: the ID alone
        if pw_form or user_form:
            form = pw_form or user_form
            target = urllib.parse.urljoin(final, form["action"] or final)
            if pw_form and sent_password:
                log(f"[portal] asked for the password again; the page says: {page.visible_text()[:200]!r}")
                return Result(False, "rejected", "Xfinity didn't accept the Xfinity ID or password")
            if not _trusted(target, trusted, https_only) or form["method"] != "post":
                log(f"[portal] not sending the Xfinity ID to {_where(target)} ({form['method']})")
                return Result(False, "untrusted", f"the sign-in form goes to "
                              f"{urllib.parse.urlsplit(target).hostname}, not Xfinity: not signing in")
            fill = {}
            uf = _user_field(form)
            if uf and uf["name"]:
                fill[uf["name"]] = user
            if pw_form:
                fill[_password_field(form)["name"]] = password
                sent_password = True
            url, method = target, "POST"
            data = urllib.parse.urlencode(_form_data(form, fill)).encode()
            typed = " and ".join(w for w, on in (("the Xfinity ID", uf and uf["name"]), ("the password", pw_form)) if on)
            log(f"[portal] filling in {typed}")
            continue

        auto = next((f for f in page.forms if not _visible(f) and
                     (any(JS_SUBMIT_RX.search(s) for s in page.scripts + [page.onload])
                      or any(SIGNIN_RX.search(x["value"] + x["text"]) for x in f["inputs"]
                             if x["type"] in ("submit", "image")))), None)
        if auto:          # a page that passes you along (OAuth/SAML style), or one Sign In button
            url = urllib.parse.urljoin(final, auto["action"] or final)
            pairs = _form_data(auto, {})
            if auto["method"] == "post":
                method, data = "POST", urllib.parse.urlencode(pairs).encode()
            else:
                url = url.split("?")[0] + ("?" + urllib.parse.urlencode(pairs) if pairs else "")
            log("[portal] submitting the page's own form")
            continue

        link = next((a for a in page.links if SIGNIN_RX.search(a["text"]) and not AVOID_RX.search(a["text"])), None)
        nxt = page.next_url()
        if link or nxt:
            url = urllib.parse.urljoin(final, link["href"] if link else nxt)
            log(f"[portal] following {'the sign-in link' if link else 'the redirect'}")
            continue

        log(f"[portal] nothing to do on this page; it says: {page.visible_text()[:300]!r}")
        return Result(False, "unsupported",
                      "the sign-in page needs a web browser (it has nothing to fill in without one)")
    return Result(False, "unsupported", f"gave up after {steps} pages")


def _fetch(opener, url, data):
    req = urllib.request.Request(url, data, headers={
        "User-Agent": UA, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.8"})
    try:
        with opener.open(req, timeout=25) as r:
            return r.geturl(), r.status, _text(r)
    except urllib.error.HTTPError as e:          # error pages still have forms and links
        return e.geturl() or url, e.code, (_text(e) if e.fp else "")


def _text(r):
    raw = r.read(2 << 20)
    m = re.search(r"charset=([\w-]+)", r.headers.get("Content-Type", "") or "")
    try:
        return raw.decode(m.group(1) if m else "utf-8", "replace")
    except LookupError:
        return raw.decode("utf-8", "replace")


# czerod's xfinitywifi helper --------------------------------------------------------------------
def _write_status(ok, kind, message):
    os.makedirs(os.path.dirname(STATUS), exist_ok=True)
    tmp = STATUS + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"time": time.time(), "ok": ok, "kind": kind, "message": message}, f)
    os.replace(tmp, STATUS)


def status():
    try:
        with open(STATUS) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def status_text():
    s = status()
    if not s:
        return "not tried yet"
    mins = int((time.time() - s.get("time", 0)) // 60)
    when = "just now" if mins < 1 else f"{mins} min ago" if mins < 120 else f"{mins // 60} h ago"
    return f"{'ok' if s.get('ok') else s.get('kind', 'failed')}, {when}"


def sign_in_xfinity(url, log=print):
    """Sign in on xfinitywifi with the saved Xfinity ID (one attempt at a time). Result."""
    from . import wifi
    acct = wifi.account()
    if not (acct.get("user") and acct.get("password")):
        r = Result(False, "no-account", "add your Xfinity ID in Settings > Network > Xfinity WiFi")
        _write_status(r.ok, r.kind, r.message)
        return r
    import fcntl
    os.makedirs(os.path.dirname(LOCK), exist_ok=True)
    with open(LOCK, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            r = sign_in(url, acct["user"], acct["password"], log=log)
        except Exception as e:     # a page this code didn't expect: say so, don't kill czerod
            log(f"[portal] {type(e).__name__}: {e}")
            r = Result(False, "error", f"{type(e).__name__}: {e}")
    _write_status(r.ok, r.kind, r.message)
    log(f"[portal] xfinitywifi: {r.message}")
    return r


class XfinitySigner:
    """sign_in callback for czero.wifi.Roamer: on xfinitywifi, sign in when a sign-in page
    is in the way. After a failure it waits (2, 6, 18... up to 60 min) before trying again,
    and after a rejected Xfinity ID or password it waits until they are changed in Settings,
    since retrying a wrong password could get the account locked."""

    def __init__(self, log=print):
        self.log, self.fails, self.next, self.rejected = log, 0, 0.0, None

    def __call__(self, net, url):
        from . import wifi
        if net["ssid"] != wifi.XFINITY_SSID:
            return False
        acct = wifi.account()
        fp = hashlib.sha256(f"{acct.get('user')}\0{acct.get('password')}".encode()).hexdigest()
        if fp == self.rejected or time.monotonic() < self.next:
            return False
        r = sign_in_xfinity(url, log=self.log)
        if r.ok:
            self.fails, self.next, self.rejected = 0, 0.0, None
            return True
        self.fails += 1
        if r.kind in ("rejected", "no-account"):
            self.rejected = fp
        wait = 3600 if r.kind in ("captcha", "unsupported", "untrusted") else min(120 * 3 ** (self.fails - 1), 3600)
        self.next = time.monotonic() + wait
        return False

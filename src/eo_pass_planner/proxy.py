"""Company proxy: which proxy to use, and the Windows login on it.

Same approach as automatiic:

* The proxy comes from ``--proxy`` (a URL), else from a ``proxy_config.json``
  (first enabled proxy, its ``no_proxy`` list), else from the Windows
  settings / HTTPS_PROXY.
* Proxies that require a login get a Kerberos ``Negotiate`` token in the
  CONNECT request, made with the Windows login. The token comes from pyspnego
  if installed, else straight from Windows, so nothing needs to be installed.
"""

from __future__ import annotations

import base64
import http.client
import json
import logging
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path

log = logging.getLogger(__name__)

ENV_PROXY_CONFIG = "EO_PASS_PLANNER_PROXY_CONFIG"


def default_proxy_configs() -> list[Path]:
    """Where a proxy_config.json is looked for when none is given."""
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return [Path(base) / "eo-pass-planner" / "proxy_config.json"]


class Network:
    def __init__(self, proxies: dict, no_proxy: list[str], login: bool, source: str):
        self.proxies = proxies
        self.no_proxy = no_proxy
        self.login = login
        self.source = source
        handlers = [urllib.request.ProxyHandler(proxies)]
        if login and proxies:
            handlers.append(NegotiateHTTPSHandler())
        self.via_proxy = urllib.request.build_opener(*handlers)
        self.direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def opener(self, url: str):
        host = urllib.parse.urlsplit(url).hostname or ""
        return self.direct if bypass(host, self.no_proxy) else self.via_proxy

    def describe(self) -> str:
        if not self.proxies:
            return "no proxy (direct)"
        p = self.proxies.get("https") or next(iter(self.proxies.values()))
        login = f"Windows login ({token_backend()})" if self.login else "no login"
        out = f"proxy {p} from {self.source}, {login}"
        return out + (f", direct for {', '.join(self.no_proxy)}" if self.no_proxy else "")


def bypass(host: str, patterns: list[str]) -> bool:
    host = host.lower().rstrip(".")
    for p in patterns or []:
        p = p.strip().lower()
        if p == "*" or host == p.lstrip(".") or (p and host.endswith("." + p.lstrip("."))):
            return True
    return False


def read_proxy_file(path: Path) -> tuple[str | None, list[str] | None]:
    """First enabled proxy URL and the no_proxy list of a proxy_config.json."""
    data = json.loads(path.read_text(encoding="utf-8"))
    url = None
    for p in data.get("proxies", []):
        if p.get("enabled", True) and p.get("url"):
            url = p["url"]
            break
    url = url or data.get("url") or data.get("proxy")
    no_proxy = data.get("no_proxy")
    if isinstance(no_proxy, str):
        no_proxy = no_proxy.split(",")
    return url, no_proxy


def setup(proxy: str | None = "auto", proxy_config: str | Path | None = None,
          login: bool = True) -> Network:
    """Proxy settings: an explicit URL or 'none', else a proxy_config.json, else the system."""
    choice = str(proxy or "auto").strip()
    proxies: dict = {}
    no_proxy: list[str] | None = None
    source = ""
    if choice.lower() == "none":
        source = "--proxy none"
    elif "://" in choice:
        proxies, source = {"http": choice, "https": choice}, "--proxy"
    else:
        given = proxy_config or os.environ.get(ENV_PROXY_CONFIG)
        if given:
            path = Path(given).expanduser()
            if not path.is_file():
                origin = "" if proxy_config else f" (from {ENV_PROXY_CONFIG})"
                raise FileNotFoundError(f"proxy config {path} not found{origin}")
        else:
            path = next((p for p in default_proxy_configs() if p.is_file()), None)
        if path is not None:
            url, no_proxy = read_proxy_file(path)
            if url:
                proxies, source = {"http": url, "https": url}, str(path)
        if not proxies:
            sysp = urllib.request.getproxies()
            proxies = {k: v for k, v in sysp.items() if k in ("http", "https")}
            source = "Windows settings / environment"
    return Network(proxies, list(no_proxy or []), login and bool(proxies), source)


_network: Network | None = None


def configure(**kwargs) -> Network:
    global _network
    _network = setup(**kwargs)
    return _network


def network() -> Network:
    global _network
    if _network is None:
        _network = setup()
    return _network


def urlopen(req: urllib.request.Request, timeout: float):
    """Open ``req`` through the configured proxy (or directly for no_proxy hosts)."""
    return network().opener(req.full_url).open(req, timeout=timeout)


# --- Negotiate (Kerberos) on the CONNECT tunnel ----------------------------------------

class NegotiateHTTPSConnection(http.client.HTTPSConnection):
    """Adds ``Proxy-Authorization: Negotiate`` to the CONNECT request.

    urllib creates the connection to the proxy host, then calls set_tunnel with
    the target host; ``self.host`` is the proxy at that point.
    """

    def set_tunnel(self, host, port=None, headers=None):
        headers = dict(headers or {})
        if not any(k.lower() == "proxy-authorization" for k in headers):
            token = negotiate_token(self.host)
            if token:
                headers["Proxy-Authorization"] = f"Negotiate {token}"
        super().set_tunnel(host, port, headers)


class NegotiateHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(NegotiateHTTPSConnection, req, context=self._context)


def token_backend() -> str:
    try:
        import spnego  # noqa: F401
        return "pyspnego"
    except ImportError:
        return "Windows SSPI" if sys.platform == "win32" else "not available on this system"


_warned = set()


def negotiate_token(proxy_host: str) -> str:
    """Base64 Negotiate token for HTTP/<proxy_host>, or '' if none can be made."""
    try:
        try:
            import spnego
        except ImportError:
            spnego = None
        if spnego is not None:
            out = spnego.client(hostname=proxy_host, service="http", protocol="negotiate").step()
        elif sys.platform == "win32":
            out = _sspi_token(f"HTTP/{proxy_host}")
        else:
            return ""
        return base64.b64encode(out).decode() if out else ""
    except Exception as exc:      # no ticket, not in the domain, ...: try without
        if proxy_host not in _warned:
            _warned.add(proxy_host)
            log.warning("no Windows login for proxy %s: %s", proxy_host, exc)
        return ""


def _sspi_token(spn: str) -> bytes:
    """First Negotiate token from Windows SSPI (secur32.dll), with the logged-in user."""
    import ctypes
    from ctypes import wintypes

    secur32 = ctypes.WinDLL("secur32")

    class SecHandle(ctypes.Structure):
        _fields_ = [("lower", ctypes.c_size_t), ("upper", ctypes.c_size_t)]

    class SecBuffer(ctypes.Structure):
        _fields_ = [("cbBuffer", wintypes.ULONG), ("BufferType", wintypes.ULONG),
                    ("pvBuffer", ctypes.c_void_p)]

    class SecBufferDesc(ctypes.Structure):
        _fields_ = [("ulVersion", wintypes.ULONG), ("cBuffers", wintypes.ULONG),
                    ("pBuffers", ctypes.POINTER(SecBuffer))]

    TimeStamp = ctypes.c_longlong
    acquire = secur32.AcquireCredentialsHandleW
    acquire.restype = ctypes.c_long
    acquire.argtypes = [wintypes.LPWSTR, wintypes.LPWSTR, wintypes.ULONG, ctypes.c_void_p,
                        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                        ctypes.POINTER(SecHandle), ctypes.POINTER(TimeStamp)]
    init = secur32.InitializeSecurityContextW
    init.restype = ctypes.c_long
    init.argtypes = [ctypes.POINTER(SecHandle), ctypes.POINTER(SecHandle), wintypes.LPWSTR,
                     wintypes.ULONG, wintypes.ULONG, wintypes.ULONG, ctypes.c_void_p,
                     wintypes.ULONG, ctypes.POINTER(SecHandle),
                     ctypes.POINTER(SecBufferDesc), ctypes.POINTER(wintypes.ULONG),
                     ctypes.POINTER(TimeStamp)]
    secur32.FreeContextBuffer.argtypes = [ctypes.c_void_p]
    secur32.DeleteSecurityContext.argtypes = [ctypes.POINTER(SecHandle)]
    secur32.FreeCredentialsHandle.argtypes = [ctypes.POINTER(SecHandle)]

    SECPKG_CRED_OUTBOUND, SECBUFFER_TOKEN = 2, 2
    ISC_REQ_ALLOCATE_MEMORY, SECURITY_NATIVE_DREP = 0x100, 0x10
    OK = (0, 0x00090312)          # SEC_E_OK, SEC_I_CONTINUE_NEEDED

    cred, ctx, expiry = SecHandle(), SecHandle(), TimeStamp()
    st = acquire(None, "Negotiate", SECPKG_CRED_OUTBOUND, None, None, None, None,
                 ctypes.byref(cred), ctypes.byref(expiry))
    if st != 0:
        raise OSError(f"AcquireCredentialsHandle failed (0x{st & 0xFFFFFFFF:08x})")
    try:
        buf = SecBuffer(0, SECBUFFER_TOKEN, None)
        desc = SecBufferDesc(0, 1, ctypes.pointer(buf))
        attrs = wintypes.ULONG()
        st = init(ctypes.byref(cred), None, spn, ISC_REQ_ALLOCATE_MEMORY, 0,
                  SECURITY_NATIVE_DREP, None, 0, ctypes.byref(ctx), ctypes.byref(desc),
                  ctypes.byref(attrs), ctypes.byref(expiry))
        if st & 0xFFFFFFFF not in OK:
            raise OSError(f"InitializeSecurityContext for {spn} failed "
                          f"(0x{st & 0xFFFFFFFF:08x})")
        try:
            return ctypes.string_at(buf.pvBuffer, buf.cbBuffer)
        finally:
            if buf.pvBuffer:
                secur32.FreeContextBuffer(buf.pvBuffer)
            secur32.DeleteSecurityContext(ctypes.byref(ctx))
    finally:
        secur32.FreeCredentialsHandle(ctypes.byref(cred))

"""Read management responses in a native browser window, without a CLI bridge."""
from __future__ import annotations

import json
import ipaddress
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse

from .config import atomic_write, read_bytes
from .crypto import ConfigError

BROWSERS = ("内置登录窗口", "Brave", "Chrome")
_CAPTURE_HINTS = {
    "unsupported_storage": "后台登录保存格式暂不支持，请在窗口重新登录；程序会从网页请求读取客户端密钥。",
    "invalid_storage": "保存的后台登录信息无法读取，请在窗口重新登录。",
    "storage_unavailable": "无法读取后台登录存储，请在窗口登录并从网页请求获取。",
    "login_required": "请在窗口完成后台登录；原登录可能已失效。",
    "permission_denied": "后台拒绝访问，请检查管理权限或服务端访问限制，重新登录不一定能解决。",
    "connection_failed": "连接后台超时或失败，请检查网络后重试。",
    "service_unavailable": "后台暂时不可用，请稍后重试，无需反复重新登录。",
    "unsupported_api": "后台未提供兼容的配置接口，请检查管理地址或服务版本。",
    "invalid_config": "后台配置响应格式不兼容，请检查服务版本及客户端 API 密钥。",
    "magpie_api_required": "请在主窗口补充 Magpie 的实际 API 基础地址；远程管理页的内部回环地址不能作为本机网关。",
    "magpie_key_required": "请在 Gateway 页面复制已启用的普通客户端 Key，或在主窗口填写；管理 Key 和掩码不适用。",
    "magpie_connection_failed": "本地后台未运行或地址已过期，请从原管理器重新打开后台并更新地址。",
    "page_load_failed": "后台页面未能加载，请确认后台已运行；关闭此窗口后，在主程序重新打开即可重试。",
}


def _capture_state(result: dict, *, source="cliproxyapi") -> dict:
    if not isinstance(result, dict):
        raise ConfigError("登录窗口返回了无效数据，请重新获取。")
    if result.get("status") == "ok":
        keys = result.get("keys")
        if (not isinstance(keys, list) or len(keys) > 256 or any(
                not isinstance(key, str) or not 1 <= len(key) <= 8192
                or any(ord(c) < 33 or ord(c) == 127 for c in key) for key in keys)):
            keys = []
        state = {"status": "ok", "keys": keys}
        if source == "magpie" and result.get("base_url"):
            from .magpie import api_address
            try:
                state["base_url"] = api_address(result["base_url"])
            except ConfigError:
                pass
        return state
    status = result.get("status")
    if source == "magpie" and status == "failed":
        reason = result.get("reason")
        return {"status": "failed", "reason": reason if isinstance(reason, str) and reason in _CAPTURE_HINTS
                else "invalid_config"}
    state = {"status": status if isinstance(status, str) and status in
             ("waiting", "wrong_origin", "closed", "cancelled", "loading") else "waiting"}
    reason = result.get("reason")
    if isinstance(reason, str) and reason in _CAPTURE_HINTS:
        state["reason"] = reason
    return state


class BrowserUnavailable(ConfigError):
    """An external browser cannot be read; the built-in window can be used."""


def _local_magpie_available(page: str) -> bool:
    """Probe only the exact HTTP loopback endpoint; send no request or secret."""
    parsed = urllib.parse.urlsplit(page)
    host = parsed.hostname or ""
    try:
        local = host.lower() == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        local = False
    if parsed.scheme != "http" or not local:
        return True
    try:
        with socket.create_connection((host, parsed.port or 80), timeout=3):
            return True
    except (OSError, ValueError):
        return False


class _InitialPageLoad:
    """Use public WebView events without depending on a native error delegate."""

    def __init__(self, window, page, finished, on_failure, *, timeout=15):
        self.window, self.finished, self.on_failure = window, finished, on_failure
        self.timeout = timeout
        self.loaded = self.failed = self.cancelled = False
        self._lock = threading.Lock()
        self._page = self._page_key(page)

    @staticmethod
    def _page_key(url):
        parsed = urllib.parse.urlsplit(url)
        return (parsed.scheme.lower(), (parsed.hostname or "").lower(),
                parsed.port or (443 if parsed.scheme == "https" else 80), parsed.path or "/", parsed.query)

    def cancel(self):
        with self._lock:
            self.cancelled = True

    def on_loaded(self):
        with self._lock:
            self.loaded = True

    def _fail(self):
        with self._lock:
            if self.cancelled or self.failed:
                return
            self.failed = True
        self.on_failure()

    def on_response(self, response):
        try:
            main_page = self._page_key(response.url) == self._page
            # A 401/403 page can be the backend's native login form. Leave that
            # document intact so the user can complete its authentication.
            failed = isinstance(response.status_code, int) and (response.status_code in (404, 410)
                                                               or 500 <= response.status_code <= 599)
        except (AttributeError, TypeError, ValueError):
            return
        if main_page and failed:
            self._fail()

    def on_shown(self):
        # This event runs on pywebview's callback thread. Closing the window
        # wakes the wait immediately; a normal login has no time limit.
        deadline = time.monotonic() + self.timeout
        while not self.finished.wait(.1):
            with self._lock:
                if self.cancelled or self.failed or self.loaded:
                    return
            if self.window.events.loaded.is_set():
                self.on_loaded()
                return
            if time.monotonic() >= deadline:
                self._fail()
                return


def capture_script(origin: str, prefix: str = "") -> str:
    # Management authorization stays in this page's private closures, never in state.
    return r'''(() => {
      if (location.origin !== ORIGIN) return JSON.stringify({status:'wrong_origin'});
      const prefix = PREFIX;
      const existing = window.__cliproxyCapture;
      if (existing) {existing.refresh?.(); return JSON.stringify(existing);}
      const state = window.__cliproxyCapture = {status:'waiting'};
      let active=true, fetching=false, controller, timeout, pending;
      let savedText, savedAuthorization, lastAuthorization, lastVersion, attempts=0, retryAt=0;
      const waiting = reason => {if (active && state.status!=='ok') state.reason=reason;};
      const authorizationValid = value => typeof value==='string' && value.length>0 &&
        value.length<=8200 && !/[\x00-\x1f\x7f]/.test(value);
      const valid = u => {
        try { const p = new URL(u, location.href);
          return p.origin === ORIGIN && /^\/v[08]\/management\//.test(p.pathname.slice(prefix.length)) &&
            p.pathname.startsWith(prefix+'/');
        } catch { return false; }
      };
      const config = u => valid(u) && /\/management\/config$/.test(new URL(u, location.href).pathname);
      const configResponse = (u, responseURL) => config(u) && (!responseURL || config(responseURL));
      const currentAuthorization = () => pending?.authorization ?? lastAuthorization;
      const accept = (body, authorization) => {
        if (!active || state.status==='ok' || authorization!==currentAuthorization()) return;
        try {
          if (typeof body === 'string') body = JSON.parse(body);
          const keys = body?.access?.['api-keys'] ?? body?.['api-keys'];
          if (!Array.isArray(keys)) {waiting('invalid_config'); return;}
          state.keys=keys.length<=256 && keys.every(k=>typeof k==='string' && k.length>0 &&
            k.length<=8192 && !/[\x00-\x20\x7f]/.test(k)) ? keys : [];
          state.status='ok';
          delete state.reason;
        } catch {waiting('invalid_config');}
      };
      const originalFetch = window.fetch;
      const requestConfig = (u, authorization) => {
        if (!active || !valid(u) || !authorizationValid(authorization) || state.status==='ok') return;
        const p = new URL(u, location.href);
        const version = p.pathname.slice(prefix.length).startsWith('/v8/') ? 'v8' : 'v0';
        if (fetching) {
          pending=authorization===lastAuthorization && version===lastVersion ? undefined : {u,authorization};
          return;
        }
        if (authorization!==lastAuthorization || version!==lastVersion) {
          lastAuthorization=authorization; lastVersion=version; attempts=0; retryAt=0;
        }
        if (attempts>=3 || Date.now()<retryAt) return;
        attempts++;
        fetching=true;
        retryAt=Infinity;
        const paths=[prefix+'/'+version+'/management/config',
          prefix+'/'+(version==='v8' ? 'v0' : 'v8')+'/management/config'];
        const current=new AbortController();
        controller=current;
        const timer=setTimeout(()=>current.abort(),10000);
        timeout=timer;
        (async()=>{
          for (const candidate of paths) {
            const response=await originalFetch.call(window,ORIGIN+candidate,
              {headers:{Authorization:authorization},credentials:'same-origin',redirect:'error',signal:current.signal});
            if (!active || current.signal.aborted ||
                (pending && pending.authorization!==authorization)) return;
            if (response.ok) {
              try {
                const body=await response.json();
                accept(body,authorization);
              }
              catch (error) {
                const transient=current.signal.aborted || error?.name!=='SyntaxError';
                waiting(transient ? 'connection_failed' : 'invalid_config');
                if (transient) retryAt=Date.now()+3000;
              }
              break;
            }
            if (response.status===404) {waiting('unsupported_api'); continue;}
            if (response.status===401) waiting('login_required');
            else if (response.status===403) waiting('permission_denied');
            else {
              waiting('service_unavailable');
              if (response.status===429 || response.status>=500) retryAt=Date.now()+3000;
            }
            break;
          }
        })().catch(()=>{
          waiting('connection_failed');
          retryAt=Date.now()+3000;
        }).finally(()=>{
          clearTimeout(timer);
          if (controller===current) controller=undefined;
          fetching=false;
          if (active && pending) {const next=pending; pending=undefined; requestConfig(next.u,next.authorization);}
        });
      };
      const fetchHook = function(input, options) {
        const u = typeof input === 'string' || input instanceof URL ? String(input) : input.url;
        const headers = new Headers(options?.headers ?? input?.headers);
        requestConfig(u, headers.get('Authorization'));
        const authorization=headers.get('Authorization') ?? currentAuthorization();
        return originalFetch.call(this,input,options).then(r => {
          if (configResponse(u,r.url) && r.ok)
            r.clone().json().then(body=>accept(body,authorization)).catch(()=>waiting('invalid_config'));
          return r;
        });
      };
      window.fetch=fetchHook;
      const open = XMLHttpRequest.prototype.open, send = XMLHttpRequest.prototype.send;
      const setHeader = XMLHttpRequest.prototype.setRequestHeader;
      const requests = new WeakMap();
      const openHook = function(method, u, ...args) {
        requests.set(this, {url:u}); return open.call(this, method, u, ...args);
      };
      const headerHook = function(k,v) {
        const r=requests.get(this);
        if (r && k.toLowerCase() === 'authorization') r.authorization=v;
        return setHeader.call(this,k,v);
      };
      const sendHook = function(...args) {
        const r=requests.get(this);
        if (r) {
          requestConfig(r.url,r.authorization);
          const authorization=r.authorization ?? currentAuthorization();
          if (config(r.url)) this.addEventListener('load',()=>{
            if (this.status===200 && configResponse(r.url,this.responseURL))
              accept(this.responseType==='json'?this.response:this.responseText,authorization);
          }, {once:true});
        }
        return send.apply(this,args);
      };
      XMLHttpRequest.prototype.open=openHook;
      XMLHttpRequest.prototype.setRequestHeader=headerHook;
      XMLHttpRequest.prototype.send=sendHook;
      Object.defineProperty(state, 'cleanup', {value: () => {
        active=false;
        pending=savedAuthorization=savedText=lastAuthorization=lastVersion=undefined;
        clearTimeout(timeout);
        controller?.abort();
        if (window.fetch===fetchHook) window.fetch=originalFetch;
        if (XMLHttpRequest.prototype.open===openHook) XMLHttpRequest.prototype.open=open;
        if (XMLHttpRequest.prototype.send===sendHook) XMLHttpRequest.prototype.send=send;
        if (XMLHttpRequest.prototype.setRequestHeader===headerHook) XMLHttpRequest.prototype.setRequestHeader=setHeader;
        delete window.__cliproxyCapture;
      }});
      Object.defineProperty(state, 'refresh', {value: () => {
        if (!active || state.status==='ok') return;
        let saved;
        try {saved=localStorage.getItem('cli-proxy-auth');}
        catch {waiting('storage_unavailable'); return;}
        const changed=saved!==savedText;
        if (changed) {
          savedText=saved;
          savedAuthorization=undefined;
          if (!saved) {waiting('login_required'); return;}
          try {
            if (typeof saved!=='string' || saved.length>65536) throw new Error();
            if (saved.startsWith('enc::')) {
              if (!saved.startsWith('enc::v1::') && !saved.startsWith('enc::v2::')) {
                waiting('unsupported_storage'); return;
              }
              const bytes=Uint8Array.from(atob(saved.slice(9)),c=>c.charCodeAt(0));
              const seed='cli-proxy-api-webui::secure-storage|'+location.host+
                (saved.startsWith('enc::v1::') ? '|'+navigator.userAgent : '');
              const mask=new TextEncoder().encode(seed);
              saved=new TextDecoder('utf-8',{fatal:true}).decode(bytes.map((n,i)=>n^mask[i%mask.length]));
            }
            const stored=JSON.parse(saved), auth=stored?.state ?? stored;
            if (!auth || typeof auth!=='object' || Array.isArray(auth) ||
                (auth.apiBase && (typeof auth.apiBase!=='string' || new URL(auth.apiBase).origin!==ORIGIN)) ||
                !authorizationValid(auth.managementKey) || auth.managementKey.length>8192) throw new Error();
            savedAuthorization='Bearer '+auth.managementKey;
          } catch {waiting('invalid_storage');}
        }
        if (savedAuthorization) requestConfig(pending?.u ?? ORIGIN+prefix+'/'+(lastVersion ?? 'v8')+'/management/config',
          changed ? savedAuthorization : (pending?.authorization ?? lastAuthorization ?? savedAuthorization));
      }});
      state.refresh();
      // Fresh authenticated page traffic remains a fallback for unknown saved formats.
      if (location.hash !== '#/login') {
        const previous=location.hash;
        location.hash = previous === '#/config' ? '#/' : '#/config';
        if (previous === '#/config') setTimeout(()=>{if(active) location.hash='#/config';},300);
      }
      return JSON.stringify(state);
    })()'''.replace("ORIGIN", json.dumps(origin)).replace("PREFIX", json.dumps(prefix.rstrip("/")))


def _reader_script(page, origin, source, need_base, need_key):
    if source == "magpie":
        from .magpie import capture_script as magpie_capture
        return magpie_capture(origin, urllib.parse.urlsplit(page).path.rstrip("/"),
                              need_base=need_base, need_key=need_key)
    return capture_script(origin, urllib.parse.urlsplit(page).path.removesuffix("/management.html"))


def _native_eval(page: str, browser: str, script: str, *, open_if_missing=False) -> dict:
    application = {"Brave": "Brave Browser", "Chrome": "Google Chrome"}[browser]
    source = '''on run argv
    set pageURL to item 1 of argv
    set pagePrefix to item 2 of argv
    set scriptSource to item 3 of argv
    tell application "APPLICATION"
        repeat with browserWindow in windows
            repeat with browserTab in tabs of browserWindow
                if URL of browserTab starts with pagePrefix then
                    return execute browserTab javascript scriptSource
                end if
            end repeat
        end repeat
        if item 4 of argv is not "open" then return "{\\"status\\":\\"closed\\"}"
        if (count of windows) is 0 then make new window
        set newTab to make new tab at end of tabs of front window with properties {URL:pageURL}
        activate
        return "{\\"status\\":\\"loading\\"}"
    end tell
end run
'''.replace("APPLICATION", application)
    try:
        response = subprocess.run(["/usr/bin/osascript", "-", page, page.split("#")[0], script,
                                   "open" if open_if_missing else "existing"],
                                  input=source, capture_output=True, text=True, timeout=12)
        if response.returncode:
            raise BrowserUnavailable("无法读取外部浏览器，将改用内置登录窗口。")
        result = json.loads(response.stdout)
        if not isinstance(result, dict):
            raise ValueError()
        return result
    except (OSError, subprocess.TimeoutExpired, ValueError):
        raise BrowserUnavailable("外部浏览器暂不可读取，将改用内置登录窗口。") from None


def read_native(page: str, browser: str, origin: str, *, source="cliproxyapi", need_base=True, need_key=True) -> dict:
    if sys.platform != "darwin":
        raise BrowserUnavailable("此系统使用内置登录窗口获取网页数据。")
    script = _reader_script(page, origin, source, need_base, need_key)
    deadline = time.monotonic() + 180
    slot = "__magpieImportCapture" if source == "magpie" else "__cliproxyCapture"
    cleanup = "window." + slot + "?.cleanup?.(); JSON.stringify({status:'done'})"
    _native_eval(page, browser, cleanup, open_if_missing=True)
    reason = None
    try:
        while time.monotonic() < deadline:
            result = _capture_state(_native_eval(page, browser, script), source=source)
            reason = result.get("reason", reason)
            if result["status"] == "ok":
                return result
            if source == "magpie" and result["status"] == "failed":
                raise ConfigError(_CAPTURE_HINTS[result["reason"]])
            if result["status"] == "closed":
                raise ConfigError("后台标签页已关闭，已取消网页获取。" + _CAPTURE_HINTS.get(reason, ""))
            time.sleep(.6)
    finally:
        try:
            _native_eval(page, browser, cleanup)
        except ConfigError:
            pass
    if reason in _CAPTURE_HINTS:
        raise ConfigError("未能获取后台配置。" + _CAPTURE_HINTS[reason])
    raise BrowserUnavailable("外部浏览器读取超时，将改用内置登录窗口。")


def _stop_browser_child(process):
    """Reap only the dedicated helper created by this read operation."""
    try:
        process.terminate()
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        process.wait(timeout=5)


def _wait_browser_result(process, destination, *, login_only):
    deadline = None if login_only else time.monotonic() + 300
    exited = False
    while not destination.is_file():
        interval = .2 if deadline is None else min(.2, max(0, deadline - time.monotonic()))
        if interval <= 0:
            if destination.is_file():
                break
            _stop_browser_child(process)
            raise ConfigError("等待登录超时，请重新获取模型。")
        try:
            process.wait(timeout=interval)
            exited = True
            break
        except subprocess.TimeoutExpired:
            continue
    if destination.is_file() and not exited:
        # An atomic result means our work is complete. pywebview can leave a
        # non-daemon JS callback waiting after the last window has closed.
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            _stop_browser_child(process)


def read_builtin(page: str, origin: str, *, source="cliproxyapi", need_base=True, need_key=True,
                 login_only=False) -> dict:
    with tempfile.TemporaryDirectory(prefix="cliproxy-browser-") as folder:
        destination = Path(folder).resolve() / "result.json"
        if getattr(sys, "frozen", False):
            command, cwd = [sys.executable, "--browser-reader", page, origin, str(destination)], None
        else:
            # -m resolves the package from the working directory, not from the caller's sys.path.
            command = [sys.executable, "-m", "cliproxy_config.browser", page, origin, str(destination)]
            cwd = Path(__file__).resolve().parents[1]
        if source == "magpie":
            command.extend(["--magpie", "need-api" if need_base else "known-api", "need-key" if need_key else "known-key"])
            if login_only:
                command.append("--login-only")
        try:
            process = subprocess.Popen(command, cwd=cwd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                _wait_browser_result(process, destination, login_only=login_only)
            finally:
                # The helper belongs to this operation even if waiting or
                # reading its result fails. Never leave its window orphaned.
                if process.poll() is None:
                    _stop_browser_child(process)
            if not destination.is_file():
                raise ConfigError("内置登录窗口无法启动。请检查 pywebview 及系统 WebView 组件，或选择 Brave / Chrome。")
            result = _capture_state(json.loads(read_bytes(destination, 3 * 1024 * 1024)), source=source)
            if source == "magpie" and login_only and result["status"] == "closed":
                return {"status": "closed"}
            if result["status"] != "ok":
                hint = _CAPTURE_HINTS.get(result.get("reason"), "请在登录窗口完成后台登录后再试。")
                if result["status"] == "failed" or result.get("reason") in ("page_load_failed", "magpie_connection_failed"):
                    raise ConfigError(hint)
                raise ConfigError("已取消网页获取；" + hint)
            return result
        except OSError:
            raise ConfigError("无法启动内置登录窗口。") from None
        except (ValueError, RecursionError):
            raise ConfigError("登录窗口返回了无效数据，请重新获取。") from None


def browser_main(arguments: list[str]) -> None:
    page, origin, output = arguments[:3]
    destination = Path(output).resolve()
    magpie = len(arguments) > 3 and arguments[3] == "--magpie"
    login_only = magpie and "--login-only" in arguments[4:]
    if magpie and not _local_magpie_available(page):
        atomic_write(destination, json.dumps({"status": "waiting", "reason": "magpie_connection_failed"}).encode("utf-8"))
        return
    import webview
    source = "magpie" if magpie else "cliproxyapi"
    script = ("" if login_only else _reader_script(page, origin, source, not magpie or "known-api" not in arguments[4:],
                                                  not magpie or "known-key" not in arguments[4:]))
    finished = threading.Event()
    latest = {"status": "waiting"}
    completed = False
    state_lock = threading.Lock()
    label = "Magpie" if magpie else "CLIProxyAPI"
    title = "登录 " + label + " 后台" + ("" if login_only else " · 登录后自动获取模型")
    window = webview.create_window(title, page, width=1080, height=760)

    def page_failed():
        nonlocal latest
        with state_lock:
            if completed:
                return
            latest = {"status": "cancelled", "reason": "page_load_failed"}
        message = _CAPTURE_HINTS["page_load_failed"]
        try:
            window.set_title("登录 " + label + " 后台 · 页面加载失败")
        except Exception:
            pass
        try:
            # Fixed local content only: never display a backend response,
            # exception description, address, cookie or authentication header.
            window.load_html('<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width,initial-scale=1">'
                '<title>页面加载失败</title><body style="font:16px system-ui,sans-serif;line-height:1.7;'
                'max-width:640px;margin:100px auto;padding:24px;color:#1f2937;background:#f3f5f8">'
                '<h1 style="font-size:24px">后台页面未能加载</h1><p>' + message + '</p></body></html>')
        except Exception:
            pass

    initial_load = _InitialPageLoad(window, page, finished, page_failed)
    window.events.shown += initial_load.on_shown
    window.events.loaded += initial_load.on_loaded
    window.events.response_received += initial_load.on_response

    def capture():
        nonlocal latest, completed
        while not finished.wait(.5):
            if initial_load.failed:
                return
            try:
                value = window.evaluate_js(script)
                result = _capture_state(json.loads(value) if isinstance(value, str) else value, source=source)
            except Exception:
                # Navigation invalidates the current JS context; reinstall on the next page.
                continue
            with state_lock:
                if completed or initial_load.failed:
                    return
                old_reason = latest.get("reason")
                latest = result
                if result["status"] in ("ok", "failed"):
                    completed = True
            if result.get("reason") != old_reason and result.get("reason"):
                try:
                    window.set_title("登录 " + label + " 后台 · " + _CAPTURE_HINTS[result["reason"]])
                except Exception:
                    pass
            if result["status"] in ("ok", "failed"):
                try:
                    atomic_write(destination, json.dumps(result).encode("utf-8"))
                finally:
                    initial_load.cancel()
                    finished.set()
                    window.destroy()

    def closed():
        nonlocal completed
        with state_lock:
            completed = True
        initial_load.cancel()
        finished.set()
    window.events.closed += closed
    storage = (Path(arguments[3]).resolve() if len(arguments) > 3 and not magpie
               else Path.home() / ".config/cliproxyapi-config" / ("magpie-browser-data" if magpie else "browser-data"))
    storage.mkdir(parents=True, exist_ok=True, mode=0o700)
    if login_only:
        webview.start(private_mode=False, storage_path=str(storage))
        initial_load.cancel()
        finished.set()
        result = latest if latest.get("reason") == "page_load_failed" else {"status": "closed"}
        atomic_write(destination, json.dumps(result).encode("utf-8"))
        return
    webview.start(capture, private_mode=False, storage_path=str(storage))
    initial_load.cancel()
    finished.set()
    if not destination.exists():
        result = {"status": "cancelled"}
        if latest.get("reason"):
            result["reason"] = latest["reason"]
        atomic_write(destination, json.dumps(result).encode("utf-8"))


if __name__ == "__main__":
    browser_main(sys.argv[1:])

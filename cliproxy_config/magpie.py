"""Read Magpie's public model gateway separately from its management page."""
from __future__ import annotations

from copy import deepcopy
import json
import urllib.parse

from .config import _url
from .crypto import ConfigError
from .model_support import DISCOVERY_FIELDS


API_HINT = "请填写 Magpie 的 API 基础地址；远程管理代理显示的内部地址不能作为本机模型网关。"
KEY_HINT = "请填写普通客户端 API Key，或在登录窗口的 Gateway 页面复制一个已启用的普通客户端 Key；管理密钥、掩码和账号 Token 不适用。"
MODELS_HINT = "现有普通客户端 Key 均未返回可用的对话模型，请在 Magpie 核对 Key 是否启用及其模型、账号范围，或填写另一把已有普通 Key。"


def management_page(value: str) -> str:
    try:
        if not isinstance(value, str) or len(value) > 2048:
            raise ValueError()
        parsed = urllib.parse.urlsplit(value.strip())
        if (not parsed.hostname or parsed.port == 0 or parsed.username or parsed.password
                or parsed.query or any(ord(c) < 33 or ord(c) == 127 for c in value.strip())):
            raise ValueError()
        # Reuse the node URL policy, including the explicit-loopback HTTP exception.
        _url(urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, "/v1", "", "")), allow_loopback=True)
        path = parsed.path.rstrip("/")
        if path.endswith("/v1"):
            path = path[:-3]
        return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path + "/", "", parsed.fragment))
    except (ValueError, ConfigError):
        raise ConfigError("请输入 Magpie 的 HTTPS 管理地址，或明确的本机回环 HTTP 管理地址。") from None


def api_address(value: str) -> str:
    if not isinstance(value, str):
        raise ConfigError(API_HINT)
    value = value.strip().rstrip("/")
    try:
        parsed = urllib.parse.urlsplit(value)
        if not parsed.path.rstrip("/").endswith("/v1"):
            parsed = parsed._replace(path=parsed.path.rstrip("/") + "/v1")
        result = urllib.parse.urlunsplit(parsed)
        _url(result, allow_loopback=True)
        return result
    except (ValueError, ConfigError):
        raise ConfigError(API_HINT) from None


def _client_key(value: str) -> str:
    if (not isinstance(value, str) or not 1 <= len(value) <= 8192
            or any(ord(c) < 33 or ord(c) == 127 for c in value)
            or "…" in value or "***" in value):
        raise ConfigError(KEY_HINT)
    return value


def open_login(url: str) -> None:
    from .browser import read_builtin
    page = management_page(url)
    parsed = urllib.parse.urlsplit(page)
    origin = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
    read_builtin(page, origin, source="magpie", login_only=True)


def read_gateway(url: str, browser: str, *, base_url="", api_key=""):
    from .browser import BROWSERS, read_builtin, read_native
    from .gateway import Gateway, fetch_models

    page = management_page(url)
    if browser not in BROWSERS:
        raise ConfigError("请选择内置登录窗口、Brave 或 Chrome。")
    base = api_address(base_url) if base_url else ""
    key = _client_key(api_key) if api_key else ""
    keys = (key,) if key else ()
    if not base or not key:
        parsed = urllib.parse.urlsplit(page)
        origin = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
        options = {"source": "magpie", "need_base": not bool(base), "need_key": not bool(key)}
        captured = (read_builtin(page, origin, **options) if browser == BROWSERS[0]
                    else read_native(page, browser, origin, **options))
        if not base:
            candidate = captured.get("base_url")
            if candidate:
                candidate = api_address(candidate)
                target = urllib.parse.urlsplit(candidate)
                # A remote page may describe its own loopback. Only its exact
                # origin is eligible without an explicit API address from the user.
                if target.scheme == "https" or (target.scheme, target.netloc) == (parsed.scheme, parsed.netloc):
                    base = candidate
            if not base:
                raise ConfigError(API_HINT)
        if not keys:
            raw = captured.get("keys")
            if not isinstance(raw, list) or not raw or len(raw) > 256:
                raise ConfigError(KEY_HINT)
            keys = tuple(dict.fromkeys(_client_key(value) for value in raw))[:8]
    available = []
    for candidate in keys:
        try:
            models = fetch_models(base, candidate, source="magpie")
        except ConfigError as error:
            # These prefixes are fixed by the shared transport, not copied from
            # a server response. Other failures retain their existing diagnosis.
            if str(error).startswith(("HTTP 401：", "HTTP 403：")):
                continue
            raise
        if models:
            available.append((candidate, models))
    if not available:
        raise ConfigError(MODELS_HINT)
    available.sort(key=lambda item: len(item[1]), reverse=True)
    return Gateway(base, tuple(item[0] for item in available), available[0][1], "magpie")


def _codex_client_fields(row: dict) -> None:
    """Fill Codex client choices while retaining the server's model metadata."""
    if (type(row.get("context_window")) is not int or row["context_window"] <= 0
            or not isinstance(row.get("supported_reasoning_levels"), list)):
        return
    # Local coding tools follow Magpie's own third-party Codex adapter:
    # github.com/yetone/magpie/blob/main/internal/codexcat/codexcat.go (entriesAt).
    # Model context, reasoning, modalities and remote capabilities remain server-owned.
    defaults = {"display_name": row["slug"], "shell_type": "unified_exec", "visibility": "list",
                "supported_in_api": True, "priority": 0, "support_verbosity": False,
                "truncation_policy": {"mode": "tokens", "limit": 10000},
                "experimental_supported_tools": [], "apply_patch_tool_type": "freeform"}
    for field, value in defaults.items():
        row.setdefault(field, value)
    messages = row.get("model_messages")
    if not isinstance(messages, dict) or "instructions_template" not in messages:
        row.setdefault("base_instructions", "You are a coding assistant.")
    for level in row["supported_reasoning_levels"]:
        if isinstance(level, dict) and isinstance(level.get("effort"), str):
            level.setdefault("description", level["effort"])


def fetch_catalog(base_url: str, key: str) -> tuple[dict, ...]:
    from .gateway import _request

    rows = _request(base_url, key, "/models", allow_loopback=True).get("data")
    if not isinstance(rows, list) or len(rows) > 2048:
        raise ConfigError("Magpie 没有返回有效的对话模型目录，请检查客户端 Key 的模型权限。")
    if not rows:
        return ()
    models = {}
    metadata = (*DISCOVERY_FIELDS, "context_window", "max_output_tokens", "supported_reasoning_levels",
                "default_reasoning_level", "modalities", "reasoning", "kind", "display_name", "description")
    for row in rows:
        name = row.get("id") if isinstance(row, dict) else None
        if (not isinstance(name, str) or not 1 <= len(name) <= 1024
                or any(ord(c) < 32 or ord(c) == 127 for c in name) or name in models):
            raise ConfigError("Magpie 模型目录包含无效或重复的名称。")
        owner = row.get("owned_by", "Magpie")
        models[name] = {"id": name, "owned_by": owner if isinstance(owner, str) else "Magpie"}
        models[name].update({field: deepcopy(row[field]) for field in metadata if field in row})
        native_fields = ("context_window", "supported_reasoning_levels", "default_reasoning_level",
                         "display_name", "description", "input_modalities", "output_modalities", "max_output_tokens",
                         "shell_type", "visibility", "supported_in_api", "priority", "support_verbosity",
                         "truncation_policy", "experimental_supported_tools", "base_instructions", "model_messages",
                         "apply_patch_tool_type", "default_verbosity", "supports_reasoning_summary_parameter")
        native = {field: deepcopy(row[field]) for field in native_fields if field in row}
        if "supported_reasoning_levels" not in native and isinstance(row.get("reasoning_levels"), list):
            levels = row["reasoning_levels"]
            if all(isinstance(level, str) for level in levels):
                native["supported_reasoning_levels"] = [{"effort": level} for level in levels]
        if "input_modalities" not in native and isinstance(row.get("modalities"), list):
            native["input_modalities"] = deepcopy(row["modalities"])
        if native:
            models[name]["codex"] = {"slug": name, **native}
    # Magpie's ordinary catalog covers all enabled providers, whereas its native
    # Codex catalog may reflect the user's existing Codex visibility selection.
    catalog = _request(base_url, key, "/codex/models?client_version=0.166.0",
                       allow_not_found=True, allow_loopback=True).get("models", [])
    if not isinstance(catalog, list) or len(catalog) > 2048:
        raise ConfigError("Magpie 的 Codex 能力目录格式不正确。")
    seen = set()
    for row in catalog:
        name = row.get("slug") if isinstance(row, dict) else None
        if not isinstance(name, str) or not name or name in seen:
            raise ConfigError("Magpie 的 Codex 能力目录包含无效或重复的模型。")
        seen.add(name)
        if name in models:
            models[name]["codex"] = {**models[name].get("codex", {}), **deepcopy(row)}
    for model in models.values():
        if "codex" in model:
            _codex_client_fields(model["codex"])
    return tuple(models[name] for name in sorted(models))


def capture_script(origin: str, prefix="", *, need_base=True, need_key=True) -> str:
    """Read existing ordinary keys through Magpie's copy action; never edit them."""
    return r'''(() => {
      if (location.origin !== ORIGIN) return JSON.stringify({status:'wrong_origin'});
      const previous=window.__magpieImportCapture;
      if (previous) {previous.refresh?.(); return JSON.stringify(previous);}
      const state=window.__magpieImportCapture={status:'waiting'};
      const prefix=PREFIX, needBase=NEED_BASE, needKey=NEED_KEY;
      let active=true, busy=false, rounds=0, totalRounds=0, retryAt=0, controller, timeout;
      let rows=[], base='', keys=[], authenticated=false, loginRequired=false, recovered=false, keyList=false;
      let failure='magpie_key_required', copyCount=0, candidatesReady=false, refresh=()=>{};
      const copied=new Map(), copyTries=new Map();
      const keyValid=k=>typeof k==='string' && k.length>0 && k.length<=8192 &&
        !/[\x00-\x20\x7f…]/.test(k) && !k.includes('***');
      const ordinary=row=>row && typeof row==='object' && !row.off && !row.admin &&
        !row.readOnly && !row.browser && (!row.expires || (typeof row.expires==='string' &&
        (row.expires.startsWith('0001-') || (Number.isFinite(Date.parse(row.expires)) && Date.parse(row.expires)>Date.now()))));
      const keyID=id=>typeof id==='string' && id.length>0 && id.length<=256 && !/[\x00-\x1f\x7f]/.test(id);
      const unrestricted=row=>!(Array.isArray(row.models)&&row.models.length) && !(Array.isArray(row.accounts)&&row.accounts.length);
      const width=row=>Array.isArray(row.models)&&row.models.length?row.models.length:Number.MAX_SAFE_INTEGER;
      const ordered=()=>rows.filter(ordinary).sort((a,b)=>Number(unrestricted(b))-Number(unrestricted(a))||width(b)-width(a));
      const candidates=()=>ordered().filter(row=>keyID(row.id)&&rows.filter(r=>r&&r.id===row.id).length===1&&
        (!row.secret||keyValid(row.secret))).slice(0,8);
      const terminal=()=>state.status==='ok'||state.status==='failed';
      const fail=reason=>{if(active&&!terminal()){state.status='failed';state.reason=reason;}};
      const pathOf=u=>{
        try {const p=new URL(u,location.href);
          if(p.origin!==ORIGIN || !p.pathname.startsWith(prefix+'/')) return '';
          const path=p.pathname.slice(prefix.length);
          return ['/api/settings','/api/state','/api/providers','/api/caller-keys','/api/caller-keys/copy-key'].includes(path)?path:'';
        } catch {return '';}
      };
      const address=value=>{
        if(typeof value!=='string' || !value || value.length>2048 || /[\x00-\x20\x7f]/.test(value)) return '';
        try {const u=new URL(value);
          if(u.username || u.password || u.search || u.hash) return '';
          if(u.protocol!=='https:' && !(u.protocol==='http:' && u.origin===ORIGIN)) return '';
          const path=u.pathname.replace(/\/$/,'');
          u.pathname=path.endsWith('/v1')?path:path+'/v1';
          return u.href.replace(/\/$/,'');
        } catch {return '';}
      };
      const complete=()=>{
        if(!active||terminal()) return;
        if((!needBase||base) && (!needKey||(candidatesReady&&keys.length))) {
          state.status='ok'; state.keys=keys;
          if(base) state.base_url=base;
          delete state.reason;
        } else {state.reason=needBase&&!base?'magpie_api_required':'magpie_key_required';}
      };
      const authenticatedAt=()=>{
        authenticated=true;
        const resumed=loginRequired;
        loginRequired=false;
        if(resumed&&!recovered){recovered=true;rounds=0;retryAt=0;}
        if(resumed&&!busy&&!terminal()) refresh();
      };
      const accept=(path,body,requestBody)=>{
        if(!active || terminal() || !body || typeof body!=='object' || Array.isArray(body) || body.error) return false;
        authenticatedAt();
        if((path==='/api/caller-keys'||path==='/api/caller-keys/copy-key')&&!Array.isArray(body.keys)) {
          failure='invalid_config';return false;
        }
        if(path==='/api/settings' || path==='/api/state') {
          const s=path==='/api/state'?body.settings:body;
          if(s && typeof s==='object') base=address(s.publicURL)||address(s.gateway)||base;
        }
        if(path==='/api/providers' && body.gateway && typeof body.gateway==='object') {
          base=address(body.gateway.publicURL)||base;
        }
        if((path==='/api/caller-keys' || path==='/api/caller-keys/copy-key') && Array.isArray(body.keys)) {
          const current=body.keys.slice(0,256);
          if(path==='/api/caller-keys') failure='magpie_key_required';
          if(path.endsWith('/copy-key')) {
            let input;
            try {input=typeof requestBody==='string'?JSON.parse(requestBody):requestBody;} catch {}
            const matches=input?current.filter(r=>r&&r.id===input.key):[];
            if(!input || !keyID(input.key) || !keyValid(body.secret) ||
               matches.length!==1 || !ordinary(matches[0])) {failure='invalid_config';return false;}
            copied.set(input.key,body.secret);
          }
          rows=current;keyList=true;
          const wanted=candidates();
          keys=[...new Set(wanted.map(r=>r.secret||copied.get(r.id)).filter(keyValid))];
          candidatesReady=wanted.every(r=>keyValid(r.secret||copied.get(r.id)));
        }
        complete();
        return true;
      };
      const originalFetch=window.fetch;
      const wrappedFetch=async function(input,init){
        const path=pathOf(typeof input==='string'||input instanceof URL?String(input):input?.url);
        const method=String(init?.method||input?.method||'GET').toUpperCase();
        let sent=init?.body;
        if(path.endsWith('/copy-key') && sent===undefined && input?.clone) {
          try {sent=await input.clone().text();} catch {}
        }
        const response=await originalFetch.apply(this,arguments);
        if(path && (!response.url || pathOf(response.url)===path) && response.ok &&
           (method==='GET'||(method==='POST'&&path.endsWith('/copy-key')))) {
          try {const body=await response.clone().json();
            accept(path,body,sent);
          } catch {}
        }
        return response;
      };
      window.fetch=wrappedFetch;
      const proto=window.XMLHttpRequest?.prototype, oldOpen=proto?.open, oldSend=proto?.send;
      const requests=new WeakMap();
      const wrappedOpen=function(method,url){requests.set(this,{method:String(method).toUpperCase(),path:pathOf(url)});return oldOpen.apply(this,arguments);};
      const wrappedSend=function(body){
        const info=requests.get(this);
        if(info?.path && (info.method==='GET'||(info.method==='POST'&&info.path.endsWith('/copy-key')))) {
          this.addEventListener('load',()=>{if(this.status>=200&&this.status<300&&(!this.responseURL||pathOf(this.responseURL)===info.path)) {
            try {accept(info.path,this.responseType==='json'?this.response:JSON.parse(this.responseText),body);} catch {}
          }},{once:true});
        }
        return oldSend.apply(this,arguments);
      };
      if(proto){proto.open=wrappedOpen;proto.send=wrappedSend;}
      const read=async(path,body)=>{
        const options={credentials:'same-origin',redirect:'error',cache:'no-store',signal:controller.signal};
        if(body!==undefined) Object.assign(options,{method:'POST',headers:{'Content-Type':'application/json'},body});
        const response=await originalFetch.call(window,prefix+path,options);
        if(!active) return null;
        if(response.status===401) {loginRequired=true;state.reason='login_required';return null;}
        if(response.status===403) {
          if(!authenticated){loginRequired=true;state.reason='login_required';}
          failure='permission_denied';return null;
        }
        if(response.status===404){failure='unsupported_api';return null;}
        if(!response.ok){failure='service_unavailable';return null;}
        if(response.url && pathOf(response.url)!==path){failure='invalid_config';return null;}
        try{return await response.json();}catch{failure='invalid_config';return null;}
      };
      refresh=async()=>{
        if(!active||busy||terminal()||rounds>=3||totalRounds>=6||Date.now()<retryAt) return;
        busy=true;rounds++;totalRounds++;controller=new AbortController();
        timeout=setTimeout(()=>controller.abort(),10000);
        try {
          const paths=['/api/settings','/api/providers',...(needKey?['/api/caller-keys']:[])];
          for(const path of paths) {
            const body=await read(path);
            if(body) accept(path,body);
            if(!active||terminal()) return;
          }
          if(loginRequired) return;
          if(!authenticated) {state.reason=failure;return;}
          if(needBase&&!base){fail('magpie_api_required');return;}
          if(needKey&&keyList) {
            for(const row of candidates()) {
              if(!active||terminal()||copyCount>=8) break;
              const current=candidates().find(candidate=>candidate.id===row.id);
              if(!current||keyValid(current.secret||copied.get(current.id))) continue;
              const tried=copyTries.get(current.id)||0;
              if(tried>=2 || (tried>0&&!recovered)) continue;
              copyTries.set(current.id,tried+1);copyCount++;
              const sent=JSON.stringify({key:current.id});
              const body=await read('/api/caller-keys/copy-key',sent);
              if(body) accept('/api/caller-keys/copy-key',body,sent);
              if(!active||terminal()||loginRequired) return;
              if(failure==='permission_denied') break;
            }
          }
          candidatesReady=true;complete();
          if(!terminal()) fail(failure);
          retryAt=Date.now()+3000;
        } catch {if(active&&!terminal()){if(authenticated&&!loginRequired)fail('connection_failed');else state.reason='connection_failed';}}
        finally {clearTimeout(timeout);retryAt=Date.now()+3000;busy=false;}
      };
      Object.defineProperties(state,{
        refresh:{value:refresh},
        cleanup:{value:()=>{active=false;controller?.abort();clearTimeout(timeout);
          copied.clear();copyTries.clear();rows=[];keys=[];base='';delete state.keys;delete state.base_url;
          if(window.fetch===wrappedFetch)window.fetch=originalFetch;
          if(proto?.open===wrappedOpen)proto.open=oldOpen;if(proto?.send===wrappedSend)proto.send=oldSend;
          if(window.__magpieImportCapture===state)delete window.__magpieImportCapture;}}
      });
      refresh();
      return JSON.stringify(state);
    })()'''.replace("ORIGIN", json.dumps(origin)).replace("PREFIX", json.dumps(prefix.rstrip("/"))) \
        .replace("NEED_BASE", json.dumps(need_base)).replace("NEED_KEY", json.dumps(need_key))

"""
蓝奏云分享解析（匿名，无需登录）。

已对真实分享验证过的完整链路：

    ① GET  /<share_id>                    → fid / uid / puid / t / k
    ② POST /filemoreajax.php?file=<fid>   → 带密码 → 文件列表
    ③ GET  /<file_id>                     → 页面里的 <iframe src="/fn?token">
    ④ GET  /fn?token                      → wp_sign / ajaxdata / domain1 / down_3
    ⑤ POST <domain1> (apifile)            → {"zt":1,"dom":…,"url":…}
    ⑥ GET  <dom>/file/<url>&toolsdown     → 下载页（先过一次 acw 人机校验）
    ⑦ POST <下载页>/file/ajax.php          → {"zt":1,"url":"?…"}
    ⑧ GET  <dom>/file/?…                  → 文件本体

其中 ⑥⑦ 是 2026 年新加的一层，链接都是一次性的，所以失败只能整条重来。
只依赖标准库。
"""
from __future__ import annotations

import gzip
import http.cookiejar
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from urllib.parse import urlsplit

from . import acw
try:                                # 浏览器 TLS 指纹，绕开部分 CDN 的 JS 校验
    from curl_cffi import requests as _cffi_requests
except Exception:                   # noqa: BLE001
    _cffi_requests = None
from .errors import (CancelledError, CaptchaError, NetworkError, OnlineError,
                     SourceError)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

# 蓝奏域名会轮换，按顺序尝试
DOMAIN_POOL = ("lanzoul.com", "lanzou.com", "lanzoux.com", "lanzoui.com",
               "lanzoub.com", "lanzoue.com", "lanzoup.com", "lanzouj.com",
               "lanzouy.com", "lanzouw.com")

# 蓝奏对扩展名有白名单。真实账号实测：.json / .yaml / .toml / .ini /
# .xml 都会被拒绝，.cfg 可以上传。manifest 因此用 .cfg 后缀、JSON 内容，
# 读取时同时兼容旧版的 _pulses_manifest.txt（同样是 JSON）。
MANIFEST_NAME = "_pulses_manifest.cfg"
LEGACY_MANIFEST_NAMES = ("_pulses_manifest.txt",)
MANIFEST_NAMES = (MANIFEST_NAME,) + LEGACY_MANIFEST_NAMES


def is_manifest_name(name: str) -> bool:
    """这个名字是不是云端 manifest（新版 .cfg 或旧版 .txt）。

    网盘同名上传可能生成 ``_pulses_manifest(1).cfg``；这类副本也要识别，
    否则会漏读新清单、或在修复时把它当成多余的枪包文件。
    """
    lowered = str(name or "").lower()
    # 有的网盘/下载器会把副本号放在扩展名后：_pulses_manifest.cfg(1)
    whole = re.sub(r"(?:\s*\(\d+\)|\s*（\d+）)$", "", lowered)
    stem, ext = os.path.splitext(whole)
    stem = re.sub(r"(?:\s*\(\d+\)|\s*（\d+）)$", "", stem)
    candidate = stem + ext
    return any(candidate == item.lower() for item in MANIFEST_NAMES)


DOWNLOAD_CHUNK = 256 * 1024


class Response:
    """一次完整请求的结果。"""

    __slots__ = ("status", "headers", "body", "url")

    def __init__(self, status: int, headers, body: bytes, url: str):
        self.status = status
        self.headers = headers
        self.body = body
        self.url = url

    @property
    def text(self) -> str:
        charset = "utf-8"
        try:
            ctype = self.headers.get("Content-Type") or ""
            match = re.search(r"charset=([\w-]+)", ctype, re.I)
            if match:
                charset = match.group(1)
        except Exception:
            pass
        return self.body.decode(charset, "replace")


def _var(text: str, name: str) -> str:
    """取 ``var <name> = '…'`` / ``var <name> = 123`` 的值。

    同名变量可能先声明为空再赋值（蓝奏新版文件页就是这样），取最后一个非空值。
    """
    pattern = (rf"var\s+{re.escape(name)}\s*=\s*"
               r"(?:'([^']*)'|\"([^\"]*)\"|([^;]+));")
    values = []
    for match in re.finditer(pattern, text):
        for group in match.groups():
            if group is not None:
                values.append(group.strip())
                break
    for value in reversed(values):
        if value:
            return value
    return values[0] if values else ""


def _unescape(text: str) -> str:
    """处理 ``\\/`` 这类 JS 转义。"""
    return str(text or "").replace("\\/", "/")


class LanzouShare:
    """一个蓝奏文件夹分享（``/bXXXX``）。"""

    def __init__(self, share_url: str, password: str = "", *,
                 timeout: int = 30, retries: int = 3, sleep=None, log=None):
        self.share_url = str(share_url or "").strip().rstrip("/")
        self.password = str(password or "")
        self.timeout = timeout
        self.retries = max(1, int(retries))
        self._sleep = sleep or time.sleep
        self.log = log
        match = re.search(r"https?://([^/]+)/([A-Za-z0-9]+)", self.share_url)
        if not match:
            raise SourceError(f"无法解析分享链接: {share_url}",
                              hint="链接形如 https://xxx.lanzoul.com/b0123456")
        self.host_name = match.group(1)
        self.share_id = match.group(2)
        self.scheme = "http" if self.share_url.lower().startswith("http://") else "https"
        self.host = f"{self.scheme}://{self.host_name}"
        self._cj = http.cookiejar.CookieJar()
        self._op = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self._cj))
        self._params: dict | None = None
        self._files: list[dict] | None = None
        self._acw_done: set[str] = set()
        self._session = (_cffi_requests.Session(impersonate="chrome")
                         if _cffi_requests is not None else None)

    def clone(self):
        """复制一个独立会话，给并发下载的每个线程用。

        LanzouShare 内部有 cookie / 一次性令牌 / _acw_done 状态，不能跨线程
        共用；每个下载线程拿自己的 clone，避免令牌互相覆盖。
        """
        return LanzouShare(
            self.share_url, self.password, timeout=self.timeout,
            retries=self.retries, sleep=self._sleep, log=self.log)

    # ------------------------------------------------------------------
    # 基础请求
    # ------------------------------------------------------------------
    def _headers(self, referer: str | None = None, extra: dict | None = None):
        headers = {
            "User-Agent": UA,
            "Referer": referer or f"{self.host}/{self.share_id}",
            "Accept": "text/html,application/xhtml+xml,application/json,*/*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Accept-Encoding": "gzip",
        }
        if extra:
            headers.update(extra)
        return headers

    @staticmethod
    def _decode(resp) -> tuple[bytes, object]:
        raw = resp.read()
        encoding = (resp.headers.get("Content-Encoding") or "").lower()
        if "gzip" in encoding and raw[:2] == b"\x1f\x8b":
            try:
                raw = gzip.decompress(raw)
            except OSError:
                pass
        return raw, resp.headers

    def _request(self, url: str, *, data: dict | None = None,
                 referer: str | None = None, timeout: float | None = None,
                 extra_headers: dict | None = None) -> Response:
        body = None
        headers = self._headers(referer, extra_headers)
        if data is not None:
            body = urllib.parse.urlencode(data).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            headers["X-Requested-With"] = "XMLHttpRequest"
        if self._session is not None:
            # 交给 impersonate 生成完整浏览器头；覆盖 UA 会破坏 TLS/UA 一致性
            curl_headers = dict(headers)
            curl_headers.pop("User-Agent", None)
            try:
                resp = self._session.request(
                    "POST" if data is not None else "GET", url,
                    data=data if data is not None else None,
                    headers=curl_headers, timeout=timeout or self.timeout,
                    allow_redirects=True)
            except Exception as exc:          # curl_cffi errors
                # TLS impersonation 失败时退回 urllib；服务端请求失败仍由
                # _get/_post_json 按状态码分类，不把所有问题伪装成连接失败。
                try:
                    req = urllib.request.Request(url, data=body, headers=headers)
                    with self._op.open(req, timeout=timeout or self.timeout) as fallback:
                        raw, resp_headers = self._decode(fallback)
                        return Response(fallback.status, resp_headers, raw, url)
                except urllib.error.HTTPError as fallback_exc:
                    raw = fallback_exc.read()
                    if "gzip" in (fallback_exc.headers.get("Content-Encoding") or "").lower() and raw[:2] == b"\x1f\x8b":
                        try:
                            raw = gzip.decompress(raw)
                        except OSError:
                            pass
                    return Response(fallback_exc.code, fallback_exc.headers, raw, url)
                except Exception:
                    raise NetworkError(f"连接网盘失败: {exc}", detail=url,
                                       retryable=True) from exc
            return Response(resp.status_code, resp.headers, resp.content, url)
        req = urllib.request.Request(url, data=body, headers=headers)
        try:
            with self._op.open(req, timeout=timeout or self.timeout) as resp:
                raw, resp_headers = self._decode(resp)
                return Response(resp.status, resp_headers, raw, url)
        except urllib.error.HTTPError as exc:
            raw = b""
            try:
                raw = exc.read()
                if (exc.headers.get("Content-Encoding") or "").lower() == "gzip" \
                        and raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
            except Exception:
                pass
            if exc.code >= 500:
                raise NetworkError(f"网盘服务异常（HTTP {exc.code}）",
                                   detail=url, retryable=True) from exc
            return Response(exc.code, exc.headers, raw, url)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise NetworkError(f"连接网盘失败: {reason}", detail=url,
                               retryable=True) from exc

    def _solve_challenge(self, url: str, body: bytes) -> bool:
        """响应是 acw 校验页就解出来写进 cookie，返回是否处理过。"""
        arg1 = acw.challenge_arg1(body)
        if not arg1:
            return False
        value = acw.solve(arg1)
        if not value:
            return False
        host = urlsplit(url).hostname or self.host_name
        cookie = http.cookiejar.Cookie(
            0, acw.COOKIE_NAME, value, None, False, host, False, False,
            "/", True, False, int(time.time()) + 3500, False, None, None, {})
        self._cj.set_cookie(cookie)
        if self._session is not None:
            try:
                self._session.cookies.set(acw.COOKIE_NAME, value, domain=host,
                                          path="/")
            except Exception:                     # noqa: BLE001
                pass
        self._acw_done.add(host)
        if self.log:
            self.log(f"通过网盘人机校验（{host}）", verbose=True)
        return True

    def _get(self, url: str, *, referer: str | None = None,
             allow_challenge: bool = True) -> Response:
        for attempt in range(2):
            resp = self._request(url, referer=referer)
            if allow_challenge and attempt == 0 \
                    and self._solve_challenge(url, resp.body):
                continue
            if resp.status >= 500:
                raise NetworkError(f"网盘服务异常（HTTP {resp.status}）",
                                   retryable=True)
            if resp.status >= 400:
                raise SourceError(f"网盘返回 HTTP {resp.status}",
                                  detail=url,
                                  hint="分享可能已失效。")
            return resp
        raise SourceError("网盘人机校验未通过", detail=url)

    def _get_html(self, url: str, *, referer: str | None = None) -> str:
        return self._get(url, referer=referer).text

    def _post_json(self, url: str, data: dict, *,
                   referer: str | None = None) -> dict:
        resp = self._request(url, data=data, referer=referer)
        # CDN 的 acw challenge 常以 403 返回，必须先解挑战再按状态码分类。
        if self._solve_challenge(url, resp.body):
            resp = self._request(url, data=data, referer=referer)
        if resp.status >= 500:
            raise NetworkError(f"网盘服务异常（HTTP {resp.status}）",
                               detail=url, retryable=True)
        if resp.status >= 400:
            raise SourceError(f"网盘返回 HTTP {resp.status}", detail=url)
        text = resp.text.strip()
        try:
            return json.loads(text)
        except ValueError:
            if "请刷新" in text:
                raise _StaleToken("token 过期")
            if self._solve_challenge(url, resp.body):
                resp = self._request(url, data=data, referer=referer)
                if resp.status >= 500:
                    raise NetworkError(f"网盘服务异常（HTTP {resp.status}）",
                                       detail=url, retryable=True)
                if resp.status >= 400:
                    raise SourceError(f"网盘返回 HTTP {resp.status}", detail=url)
                try:
                    return json.loads(resp.text.strip())
                except ValueError:
                    pass
            raise SourceError("网盘返回的不是 JSON", detail=text[:160],
                              hint="网盘接口可能改版了。")

    # ------------------------------------------------------------------
    # ① 分享页参数
    # ------------------------------------------------------------------
    def _candidate_hosts(self) -> list[str]:
        """域名轮换只在"这确实是蓝奏域名"时才启用。

        否则本地测试服务（127.0.0.1）连不上时会跑去连真实的 lanzoul.com，
        拿到一个 404 再报"分享失效"，错误原因就全错了。
        """
        bare = self.host_name.split(":")[0].lower()
        if not any(bare == domain or bare.endswith("." + domain)
                   for domain in DOMAIN_POOL):
            return [self.host_name]
        hosts = [self.host_name]
        for domain in DOMAIN_POOL:
            if domain != bare:
                hosts.append(domain)
        return hosts

    @staticmethod
    def _parse_share_page(html: str) -> dict:
        fid = (re.search(r"'fid'\s*:\s*'?(\d+)'?", html)
               or re.search(r"file=(\d+)", html))
        uid = re.search(r"'uid'\s*:\s*'?(\d+)'?", html)
        puid = re.search(r"'puid'\s*:\s*'([^']+)'", html)
        if not (fid and uid and puid):
            raise SourceError("分享页结构异常",
                              hint="分享可能已失效，或网盘改版了。")

        # t / k 的变量名每次刷新都变，必须先拿到名字再取值
        t_name = re.search(r"'t'\s*:\s*(\w+)", html)
        k_name = re.search(r"'k'\s*:\s*(\w+)", html)
        token_t = _var(html, t_name.group(1)) if t_name else ""
        token_k = _var(html, k_name.group(1)) if k_name else ""
        if not token_t or not token_k:
            # 兜底：按值的形状认（t 是 10 位时间戳，k 是 32 位十六进制）
            for name, value in re.findall(r"var\s+(\w+)\s*=\s*'?([^';\s]+)'?\s*;",
                                          html):
                if not token_k and re.fullmatch(r"[0-9a-f]{32}", value):
                    token_k = value
                elif not token_t and re.fullmatch(r"\d{9,11}", value):
                    token_t = value
        if not token_t or not token_k:
            raise SourceError("分享页缺少访问令牌",
                              hint="刷新重试；仍失败说明网盘改版了。")
        return {"fid": fid.group(1), "uid": uid.group(1),
                "puid": puid.group(1), "t": token_t, "k": token_k}

    def _load_params(self, force: bool = False) -> dict:
        if self._params and not force:
            return self._params
        last: Exception | None = None
        for host in self._candidate_hosts():
            try:
                html = self._get_html(f"{self.scheme}://{host}/{self.share_id}")
            except NetworkError as exc:
                last = exc
                continue
            params = self._parse_share_page(html)
            self.host_name = host
            self.host = f"{self.scheme}://{host}"
            self._params = params
            return params
        if isinstance(last, OnlineError):
            raise last
        raise NetworkError("所有蓝奏域名都连不上", retryable=True)

    # ------------------------------------------------------------------
    # ② 文件列表
    # ------------------------------------------------------------------
    def list_files(self, refresh: bool = False) -> list[dict]:
        """返回 ``[{name, size, size_bytes, file_id, raw_id}]``，按名字排序。"""
        if self._files is not None and not refresh:
            return list(self._files)
        params = self._load_params(force=refresh)
        collected: list[dict] = []
        seen_items: set[str] = set()
        page = 1
        retried = False
        page_retry = 0
        while page <= 50:
            payload = {"lx": 2, "fid": params["fid"], "uid": params["uid"],
                       "puid": params["puid"], "pg": page, "rep": 0,
                       "t": params["t"], "k": params["k"],
                       "up": 1, "ls": 1, "pwd": self.password}
            try:
                data = self._post_json(
                    f"{self.host}/filemoreajax.php?file={params['fid']}",
                    payload, referer=self.share_url)
                zt = str(data.get("zt"))
                info = str(data.get("info") or data.get("inf") or "")
                if "请刷新" in info or zt == "4":
                    # 蓝奏分页连续请求会触发风控，表现为“请刷新，重试0”。
                    # 先等一会儿重试当前页；只有第一页仍失败才刷新令牌。
                    if page > 1 and page_retry < 2:
                        page_retry += 1
                        self._sleep(1.4 * page_retry)
                        continue
                    raise _StaleToken("token 过期")
            except _StaleToken:
                if retried:
                    raise SourceError("网盘令牌反复失效", retryable=True,
                                      hint="稍后再试。")
                retried = True
                if self.log:
                    self.log(f"分享页令牌过期，刷新后重试第 {page} 页：{self.share_url}",
                             verbose=True)
                # 只刷新令牌，保留已取到的页，并从当前页重试；
                # 不能回到第 1 页，否则会重复抓取并把分页卡死。
                params = self._load_params(force=True)
                continue

            if zt not in ("1", "2"):
                raise self._error_from(data)
            items = data.get("text")
            if not isinstance(items, list):
                items = []
            added = 0
            for item in items:
                raw_id = str(item.get("id") or "")
                key = str(item.get("name_all") or raw_id).lower()
                if not key or key in seen_items:
                    continue
                seen_items.add(key)
                added += 1
                collected.append({
                    "name": str(item.get("name_all") or ""),
                    "size": str(item.get("size") or ""),
                    "size_bytes": parse_size(item.get("size")),
                    "file_id": raw_id.split("?")[0],
                    "raw_id": raw_id,
                })
            # 蓝奏分享页分页不保证“少于 50 条就是最后一页”：
            # 网页端也要点“加载更多”。必须继续按 pg 取，直到 zt==2
            # 或某一页没有新增（防止接口忽略 pg 导致死循环）。
            if zt == "2" or not items or added == 0:
                break
            page += 1
            page_retry = 0
            # 蓝奏分页接口对连续请求有风控；给浏览器一点间隔。
            self._sleep(0.9)
        self._files = sorted(collected, key=lambda x: x["name"].lower())
        if self.log:
            self.log(f"分享页分页完成：{len(self._files)} 个文件，"
                     f"共请求 {page} 页", "INFO")
        return list(self._files)

    @staticmethod
    def _error_from(data: dict) -> OnlineError:
        info = str(data.get("info") or data.get("inf") or "").strip()
        if "密码" in info:
            return SourceError("分享密码错误", hint="在预设的「来源」里改正密码。")
        if any(word in info for word in ("不存在", "已删除", "取消", "失效", "违规")):
            return SourceError(f"分享已失效：{info or '文件不存在'}")
        return SourceError(f"网盘返回：{info or data}", retryable=True)

    def find_file(self, name: str) -> dict | None:
        lowered = name.lower()
        for item in self.list_files():
            if item["name"].lower() == lowered:
                return item
        return None

    def find_manifests(self) -> list[dict]:
        """列出所有 manifest 候选（网盘可能留下同名重复文件）。

        不能只用 ``{name: item}`` 去重：蓝奏同名上传可能保留多条记录，
        最后一条未必是新的；调用方应逐个读取并选有效且 generation 最大的一份。
        """
        files = self.list_files()
        rank = {name.lower(): index for index, name in enumerate(MANIFEST_NAMES)}

        def rank_of(name: str) -> int:
            lowered = str(name or "").lower()
            stem, ext = os.path.splitext(lowered)
            stem = re.sub(r"(?:\(\d+\)|（\d+）)$", "", stem)
            return rank.get(stem + ext, 99)

        found = [item for item in files
                 if is_manifest_name(item.get("name"))]
        found.sort(key=lambda item: rank_of(item.get("name")))
        if self.log and not found:
            self.log(f"分享页没有找到 manifest；文件数={len(files)}，"
                     f"示例={[item.get('name') for item in files[:5]]}", "WARNING")
        return found

    def find_manifest(self) -> dict | None:
        """按优先级找 manifest：新版 .cfg 优先，旧版 .txt 兜底。"""
        found = self.find_manifests()
        return found[0] if found else None

    # ------------------------------------------------------------------
    # ③④⑤ 直链解析
    # ------------------------------------------------------------------
    def _resolve_via_ajaxfile(self, file_id: str, raw_id: str | None) -> str:
        """新版文件页：页面里给 isngis/kdns，POST ajaxfile.php 换直链。"""
        page_url = f"{self.host}/{raw_id or file_id}"
        page = ""
        sign = ""
        for attempt in range(3):
            try:
                page = self._get_html(page_url)
            except (SourceError, NetworkError):
                if attempt == 2:
                    raise
                self._sleep(1.5 * (attempt + 1))
                continue
            sign = _var(page, "isngis") or _var(page, "sign")
            if sign:
                break
            # CDN 偶尔先给一个空壳页；换个新会话再试
            if self._session is not None:
                self._session = _cffi_requests.Session(impersonate="chrome")
            self._sleep(1.2 * (attempt + 1))
        if not sign:
            raise SourceError("新版文件页缺少签名")
        kd = _var(page, "kdns") or "1"
        endpoint = re.search(r"url\s*:\s*'([^']*ajaxfile\.php[^']*)'", page)
        if not endpoint:
            id_match = re.search(r"ajaxfile\.php\?file=(\d+)", page)
            if not id_match:
                raise SourceError("新版文件页缺少接口")
            endpoint_url = f"https://apifile2.woozooo.com/ajaxfile.php?file={id_match.group(1)}"
        else:
            endpoint_url = endpoint.group(1)
        pwd = self.password
        if not pwd:
            m = re.search(r'id="pwd"[^>]*value="([^"]*)"', page)
            pwd = m.group(1) if m else ""
        info = self._post_json(endpoint_url, {
            "action": "downprocess", "sign": sign, "kd": kd, "p": pwd,
        }, referer=page_url)
        if str(info.get("zt")) == "1" and info.get("url"):
            dom = str(info.get("dom") or "").rstrip("/")
            if dom:
                return f"{dom}/file/{info['url']}"
        raise SourceError(f"取直链失败：{info.get('inf') or info}")

    def _resolve_via_iframe(self, file_id: str, raw_id: str | None) -> str:
        page_url = f"{self.host}/{raw_id or file_id}"
        page = self._get_html(page_url)
        match = re.search(r'<iframe[^>]*src="([^"]+)"', page)
        if not match:
            if "down_r(" in page or "'sign'" in page:
                return page_url          # 文件页本身就是下载页
            raise SourceError("文件页没有下载入口",
                              hint="可能是「文件带网页」类型，重新上传为普通文件即可。")
        frame_url = urllib.parse.urljoin(page_url, match.group(1))
        frame = self._get_html(frame_url, referer=page_url)
        wp_sign = _var(frame, "wp_sign")
        ajaxdata = _var(frame, "ajaxdata")
        down_suffix = _unescape(_var(frame, "down_3"))
        apis = [_unescape(_var(frame, "domain1")), _unescape(_var(frame, "domain2"))]
        fid = re.search(r"ajaxfiles\.php\?file=(\d+)", frame) or \
            re.search(r"ajaxfiles\.php\?file=(\d+)", page)
        if fid:
            apis.append(urllib.parse.urljoin(
                page_url, f"/ajaxfiles.php?file={fid.group(1)}"))
        if not (wp_sign and ajaxdata):
            raise SourceError("下载参数缺失", hint="网盘接口可能改版了。")
        last = ""
        for api in apis:
            if not api:
                continue
            try:
                info = self._post_json(api, {
                    "action": "downprocess", "websignkey": ajaxdata,
                    "signs": ajaxdata, "sign": wp_sign, "websign": "2",
                    "kd": 1, "ves": 1}, referer=page_url)
            except OnlineError as exc:
                last = str(exc)
                continue
            if str(info.get("zt")) == "1" and info.get("url"):
                dom = str(info.get("dom") or "").rstrip("/")
                if not dom:
                    continue
                return f"{dom}/file/{info['url']}{down_suffix}"
            last = str(info.get("inf") or info.get("info") or info)
        if "密码错误" in str(last):
            raise SourceError(
                "网盘拒绝了下载请求（签名校验未通过）",
                detail=last,
                hint="重新同步一次；仍失败说明网盘接口又改了。")
        raise SourceError(f"取直链失败：{last}", retryable=True)

    def _resolve_via_share_page(self, file_id: str, raw_id: str | None) -> str:
        """兜底：文件页直接给出 downprocess 参数时自己拼。"""
        page_url = f"{self.host}/{raw_id or file_id}"
        page = self._get_html(page_url)
        if "down_r(" in page:
            return page_url
        wp_sign = _var(page, "wp_sign")
        ajaxdata = _var(page, "ajaxdata")
        if not (wp_sign and ajaxdata):
            raise SourceError("文件页无法解析")
        api = _unescape(_var(page, "domain1")) or "https://apifile.woozooo.com/ajaxfile.php"
        info = self._post_json(api, {"action": "downprocess",
                                     "websignkey": ajaxdata, "signs": ajaxdata,
                                     "sign": wp_sign, "websign": "2",
                                     "kd": 1, "ves": 1}, referer=page_url)
        if str(info.get("zt")) == "1" and info.get("url"):
            dom = str(info.get("dom") or "").rstrip("/")
            return f"{dom}/file/{info['url']}"
        raise SourceError("取直链失败", retryable=True)

    def resolve(self, file_id: str, raw_id: str | None = None) -> str:
        """把文件 id 解析成"可以取到文件"的 URL（可能是下载页，也可能直接是文件）。"""
        errors = []
        for strategy in (self._resolve_via_iframe, self._resolve_via_ajaxfile,
                         self._resolve_via_share_page):
            try:
                return strategy(file_id, raw_id)
            except (SourceError, NetworkError) as exc:
                errors.append(exc)
        raise errors[0] if errors else SourceError("无法解析下载地址")

    # ------------------------------------------------------------------
    # ⑥⑦ 下载页 → 文件地址
    # ------------------------------------------------------------------
    def _file_url_from_page(self, page_url: str) -> str:
        """下载页里再点一次「验证并下载」，拿到真正的文件地址。"""
        resp = self._get(page_url, referer=self.host + "/")
        text = resp.text
        if "验证码" in text and "错误" in text:
            raise CaptchaError("网盘要求人机验证", detail=page_url)
        if "down_r(" not in text and "'sign'" not in text:
            return page_url                       # 已经是文件本体

        file_token = re.search(r"'file'\s*:\s*'([^']+)'", text)
        sign_token = re.search(r"'sign'\s*:\s*'([^']+)'", text)
        element = re.search(r"down_r\((\d+)\)", text)
        if not (file_token and sign_token):
            raise SourceError("下载页缺少参数", hint="网盘接口可能改版了。")
        ajax_url = urllib.parse.urljoin(page_url, "ajax.php")
        info = self._post_json(ajax_url, {
            "file": file_token.group(1),
            "el": element.group(1) if element else "1",
            "sign": sign_token.group(1)}, referer=page_url)
        if str(info.get("zt")) == "1" and info.get("url"):
            target = _unescape(str(info["url"]))
            return urllib.parse.urljoin(page_url, target)
        message = str(info.get("url") or info.get("info") or info)
        if "验证码" in message:
            raise CaptchaError("网盘要求人机验证", detail=page_url)
        raise SourceError(f"网盘拒绝下载：{message}", retryable=True)

    # ------------------------------------------------------------------
    # ⑧ 取文件
    # ------------------------------------------------------------------
    def _stream(self, url: str, dest: str, *, progress=None, cancel=None,
                expected_size: int = 0, referer: str | None = None) -> int:
        tmp = f"{dest}.part"
        os.makedirs(os.path.dirname(os.path.abspath(dest)) or ".", exist_ok=True)
        for attempt in range(2):
            headers = self._headers(referer or self.host + "/",
                                    {"Accept": "*/*",
                                     "Accept-Encoding": "identity"})
            if self._session is not None:
                curl_headers = dict(headers)
                curl_headers.pop("User-Agent", None)
                try:
                    with self._session.stream(
                            "GET", url, headers=curl_headers,
                            timeout=max(self.timeout, 120),
                            accept_encoding=None) as resp:
                        ctype = (resp.headers.get("Content-Type") or "").lower()
                        if resp.status_code >= 400 or "text/html" in ctype:
                            body = resp.content
                            if self._solve_challenge(url, body):
                                continue
                            if resp.status_code >= 500:
                                raise NetworkError(f"下载失败（HTTP {resp.status_code}）",
                                                   detail=url, retryable=True)
                            raise SourceError("网盘返回网页而不是文件",
                                              detail=body[:120].decode("utf-8", "replace"))
                        header_total = int(resp.headers.get("Content-Length") or 0)
                        gzipped = "gzip" in (resp.headers.get("Content-Encoding") or "").lower()
                        exact_total = header_total > 0 and not gzipped
                        total = 0 if gzipped else (header_total or int(expected_size or 0))
                        done = 0
                        inflater = (zlib.decompressobj(16 + zlib.MAX_WBITS)
                                    if gzipped else None)
                        with open(tmp, "wb") as out:
                            for block in resp.iter_content():
                                if cancel is not None and cancel():
                                    raise CancelledError("下载已取消")
                                if not block:
                                    continue
                                if inflater is not None:
                                    block = inflater.decompress(block)
                                    if not block:
                                        continue
                                out.write(block)
                                done += len(block)
                                if progress is not None:
                                    progress(done, total)
                            if inflater is not None:
                                tail = inflater.flush()
                                if tail:
                                    out.write(tail)
                                    done += len(tail)
                                if not inflater.eof:
                                    raise NetworkError(
                                        "下载不完整（gzip 数据被截断）",
                                        retryable=True)
                        if done == 0:
                            raise NetworkError("下载返回空文件", retryable=True)
                        if exact_total and done != total:
                            raise NetworkError(f"下载不完整（{done}/{total}）",
                                               retryable=True)
                        os.replace(tmp, dest)
                        return done
                except (CancelledError, SourceError, NetworkError):
                    raise
                except Exception as exc:          # noqa: BLE001
                    # curl_cffi 的 native TLS/stream 失败时降级到标准库，
                    # 不要让一次 TLS 指纹故障直接结束整个下载。
                    self._session = None
                    if self.log:
                        self.log(f"浏览器传输失败，改用标准网络栈重试：{exc}",
                                 verbose=True)
                    continue
            req = urllib.request.Request(url, headers=headers)
            try:
                resp = self._op.open(req, timeout=max(self.timeout, 120))
            except urllib.error.HTTPError as exc:
                body = b""
                try:
                    body = exc.read()
                    if "gzip" in (exc.headers.get("Content-Encoding") or "").lower() and body[:2] == b"\x1f\x8b":
                        body = gzip.decompress(body)
                except Exception:
                    pass
                if self._solve_challenge(url, body):
                    continue
                if exc.code >= 500:
                    raise NetworkError(f"下载失败（HTTP {exc.code}）",
                                       retryable=True) from exc
                raise SourceError(f"下载失败（HTTP {exc.code}）",
                                  detail=url) from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                raise NetworkError(f"下载中断: {getattr(exc, 'reason', exc)}",
                                   retryable=True) from exc

            with resp:
                ctype = (resp.headers.get("Content-Type") or "").lower()
                encoding = (resp.headers.get("Content-Encoding") or "").lower()
                if "text/html" in ctype:
                    body = resp.read()
                    if "gzip" in encoding and body[:2] == b"\x1f\x8b":
                        try:
                            body = gzip.decompress(body)
                        except OSError:
                            pass
                    if self._solve_challenge(url, body):
                        continue
                    text = body.decode("utf-8", "replace")
                    if "验证码" in text:
                        raise CaptchaError("网盘要求人机验证", detail=url)
                    raise SourceError("网盘返回网页而不是文件",
                                      detail=text[:120])
                header_total = int(resp.headers.get("Content-Length") or 0)
                exact_total = header_total > 0 and "gzip" not in encoding
                total = 0 if "gzip" in encoding else (
                    header_total or int(expected_size or 0))
                source = resp
                if "gzip" in encoding:
                    source = gzip.GzipFile(fileobj=resp)
                done = 0
                try:
                    with open(tmp, "wb") as out:
                        while True:
                            if cancel is not None and cancel():
                                raise CancelledError("下载已取消")
                            block = source.read(DOWNLOAD_CHUNK)
                            if not block:
                                break
                            out.write(block)
                            done += len(block)
                            if progress is not None:
                                progress(done, total)
                except (urllib.error.URLError, TimeoutError, OSError,
                        EOFError, zlib.error) as exc:
                    raise NetworkError(f"下载中断: {exc}", retryable=True) from exc
                if done == 0:
                    raise NetworkError("下载返回空文件", retryable=True)
                if exact_total and done != total:
                    raise NetworkError(f"下载不完整（{done}/{total}）",
                                       retryable=True)
                os.replace(tmp, dest)
                return done
        raise SourceError("网盘人机校验未通过", detail=url)

    def download(self, file_id: str, dest: str, *, raw_id: str | None = None,
                 progress=None, cancel=None, expected_size: int = 0) -> int:
        """下载一个文件到 dest，返回字节数。失败自动换一条链路重试。"""
        errors: list[OnlineError] = []
        for attempt in range(self.retries):
            try:
                page_url = self.resolve(file_id, raw_id)
                final_url = self._file_url_from_page(page_url)
                return self._stream(final_url, dest, progress=progress,
                                    cancel=cancel, expected_size=expected_size,
                                    referer=page_url)
            except (CancelledError, CaptchaError):
                raise
            except (NetworkError, SourceError) as exc:
                errors.append(exc)
                if self.log:
                    self.log(f"下载重试（{attempt + 1}/{self.retries}）：{exc}",
                             verbose=True)
                if attempt + 1 < self.retries:
                    self._sleep(min(8.0, 1.2 ** attempt))
        if errors:
            raise errors[-1]
        raise SourceError("下载失败")

    def fetch_bytes(self, file_id: str, *, raw_id: str | None = None,
                    limit: int = 8 * 1024 * 1024) -> bytes:
        """取一个小文件的内容（manifest 之类）。"""
        import tempfile
        handle, temp_path = tempfile.mkstemp(prefix="pulses_fetch_")
        os.close(handle)
        try:
            size = self.download(file_id, temp_path, raw_id=raw_id,
                                 expected_size=0)
            if size > limit:
                raise SourceError("文件过大", detail=f"{size} > {limit}")
            with open(temp_path, "rb") as fh:
                return fh.read()
        finally:
            try:
                os.unlink(temp_path)
            except OSError:
                pass

    # ------------------------------------------------------------------
    # 诊断
    # ------------------------------------------------------------------
    def probe(self) -> dict:
        """测试连接：返回文件数 / 总体积 / 是否带 manifest。"""
        files = self.list_files(refresh=True)
        manifest_file = self.find_manifest()
        return {
            "host": self.host_name,
            "count": len(files),
            "total_bytes": sum(f["size_bytes"] for f in files),
            "has_manifest": manifest_file is not None,
            "manifest_name": manifest_file["name"] if manifest_file else "",
            "manifest_legacy": bool(
                manifest_file and
                manifest_file["name"].lower() != MANIFEST_NAME.lower()),
            "files": files,
        }


class _StaleToken(Exception):
    """内部信号：分享页令牌过期，需要重新取。"""


_SIZE_UNITS = {"B": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}


def parse_size(text) -> int:
    """把 ``131.8 K`` / ``1.2M`` 这类字符串变成字节数。"""
    if isinstance(text, (int, float)):
        return int(text)
    match = re.search(r"([\d.]+)\s*([KMGTB]?)", str(text or "").upper())
    if not match:
        return 0
    try:
        number = float(match.group(1))
    except ValueError:
        return 0
    return int(number * _SIZE_UNITS.get(match.group(2) or "B", 1))


def format_size(num) -> str:
    """字节数 → ``131.8 KB``。"""
    try:
        value = float(num)
    except (TypeError, ValueError):
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


if __name__ == "__main__":       # 手工冒烟：python -m online.provider_lanzou <url> <pwd>
    import sys

    target = sys.argv[1] if len(sys.argv) > 1 else ""
    secret = sys.argv[2] if len(sys.argv) > 2 else ""
    share = LanzouShare(target, secret)
    listing = share.list_files()
    print(f"共 {len(listing)} 个文件：")
    for row in listing:
        print(f"  {row['size']:>8}  {row['name']}  ({row['file_id']})")

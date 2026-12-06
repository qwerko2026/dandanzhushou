# -*- coding: utf-8 -*-
"""网页自动化（基于 Microsoft Edge WebView2 内核，无需浏览器驱动）。

能力：打开网址、自动填表、点击、整页截图、文本与属性提取、搜索与候选跟进。

⚠️ 线程约束：WebView2 控件只能在内部那个独立 STA 线程里创建与使用。
   ``WebAutomation`` 暴露阻塞式方法，任务引擎（工作线程）在后台线程调用
   即可，不会冻结界面；浏览器窗口自带的地址栏/前进后退由该线程自行处理。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from dandanzhushou.config import EXPORT_DIR, WEB_DATA_DIR
from dandanzhushou.core import Step
from dandanzhushou.core.automation.wv2_browser import (
    WebView2Browser, interpret_address,
)
from dandanzhushou.security import audit

_LOAD_TIMEOUT_MS = 20_000
_JS_TIMEOUT_MS = 8_000

# 外链安全提示/中转页（「你即将离开 XX，是否继续访问」类）的通用识别，
# 不维护任何站点名单，只看 URL 形态与页面结构：
# 线索一——中转 URL 把真实目标放在查询参数里，参数名是全网通用的少数几个；
# 线索二——提示页正文极薄，且页面上只有「继续访问」这一个按钮。
_REDIRECT_PARAM_NAMES = (
    "target", "url", "u", "to", "link", "dest", "destination",
    "redirect", "redirect_url", "redirect_uri", "continue",
)


def extract_redirect_target(url: str) -> str:
    """从中转/提示页 URL 的查询参数里取出真实目标地址；取不到返回空串。

    参数值最多做两次 URL 解码（嵌套编码在中转页里很常见）；解码后必须是
    http(s) 绝对地址、且主机与当前页不同——同主机的同名参数往往是分页/
    筛选参数（如论坛帖 ?url=...），不能当成跳转目标。
    """
    try:
        parsed = urlparse(url)
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    current_host = parsed.netloc.split("@")[-1].split(":")[0].lower()
    try:
        query = parse_qs(parsed.query)
    except ValueError:
        return ""
    for name in _REDIRECT_PARAM_NAMES:
        for raw in query.get(name, []):
            value = raw.strip()
            for _ in range(2):
                if value.startswith(("http://", "https://")):
                    break
                decoded = unquote(value)
                if decoded == value:
                    break
                value = decoded
            if not value.startswith(("http://", "https://")):
                continue
            host = urlparse(value).netloc.split("@")[-1].split(":")[0].lower()
            if host and host != current_host:
                return value
    return ""


class WebAccessError(RuntimeError):
    """网页访问失败。异常消息已含原因诊断与可操作建议，直接面向用户展示。"""


def _web_proxy() -> str:
    """启动内置浏览器时用的代理（由 app.py 在启动时写入环境变量）。

    Chromium 系内核的代理参数只在浏览器进程启动时读取，所以必须在第一次
    打开网页之前就确定；用户在设置里改代理后需重启软件生效。
    """
    return (os.environ.get("DDZS_WEB_PROXY") or "").strip()


class WebAutomation:
    """网页自动化控制器（可在工作线程调用，内部浏览器跑在独立 STA 线程）。"""

    def __init__(self) -> None:
        self._browser: WebView2Browser | None = None
        # 静默模式：镜像搜索等「后台找网址」过程中不显示窗口，进度只走任务
        # 简述日志；避免窗口反复弹出/闪烁打扰用户。
        self._silent: bool = False
        # 最近一次搜索结果页的地址：逐条尝试候选时，点开上一条会让页面
        # 离开结果页，下一次点击前必须先回到这里（否则序号对到新页面，
        # 实测报「结果页上只有 0 条可点击结果」）
        self._search_page_url = ""

    # ------------------------------------------------------------------
    def set_silent(self, silent: bool) -> None:
        """开启/关闭静默模式。开启后立即隐藏窗口，关闭后恢复显示。"""
        self._silent = bool(silent)
        browser = self._browser
        if browser is not None:
            if self._silent:
                browser.hide()
            else:
                browser.show()

    def _ensure_browser(self) -> WebView2Browser:
        if self._browser is None:
            browser = WebView2Browser(WEB_DATA_DIR / "edge", proxy=_web_proxy())
            browser.start()
            if self._silent:
                browser.hide()
            self._browser = browser
        return self._browser

    def _require_page(self) -> None:
        if self._browser is None:
            raise RuntimeError(
                "请先添加「打开网页」步骤（若「打开网页」一步已失败，"
                "请按上一条日志提示在本机浏览器中手动打开目标网站）")

    def execute_dict(self, step: dict) -> dict:
        """供阻塞排队调用的 dict 入口。

        除普通步骤外还支持三个「智能镜像」内部步骤（不暴露给模型白名单）：
        - ``web_search`` + ``collect``：只打开搜索结果页并回传候选链接，
          由执行引擎把候选交给 AI 挑选；
        - ``web_result_click``：在结果页上按序号真实点击第 N 条结果链接
          （走浏览器自身的点击/跳转链，而不是直接按提取到的 href 导航）；
        - ``web_page_digest``：回传当前页标题与正文节选，供 AI 校验页面
          是否真的是可用镜像/替代入口；``scroll=1`` 时先逐屏向下滚动，
          让懒加载内容渲染出来再整体取正文（只看首屏容易误判）；
        - ``web_link_click``：在当前页面内按序号真实点击第 N 条正文链接，
          供 AI 判断「这个页面只是介绍，真正入口是它里面的某条链接」时
          跟进进入。若该条是页面上以纯文本写出的网址（无法点击），传
          ``url`` 与 ``kind=text_url``，则直接在本窗口打开该网址；
        - ``web_set_silent``：切换静默模式（``silent=1`` 隐藏窗口，
          ``silent=0`` 恢复显示），镜像搜索全程在后台进行，不打扰用户。
        """
        try:
            step_obj = Step.from_dict(step)
            p = step_obj.params
            if step_obj.type == "web_set_silent":
                silent = str(p.get("silent", "0")).strip() in ("1", "true", "yes")
                self.set_silent(silent)
                return {"ok": True,
                        "message": "静默模式：" + ("开" if silent else "关")}
            if step_obj.type == "web_search" and str(
                    p.get("collect") or "").strip():
                limit = max(1, int(str(p.get("collect"))))
                head, links = self._open_search(
                    p.get("query", ""), p.get("site", ""), limit)
                return {"ok": True, "message": head, "candidates": links}
            if step_obj.type == "web_result_click":
                index = max(1, int(str(p.get("index", "1"))))
                return {"ok": True, "message": self._click_result(index)}
            if step_obj.type == "web_link_click":
                index = max(1, int(str(p.get("index", "1"))))
                url = str(p.get("url") or "").strip()
                kind = str(p.get("kind") or "").strip()
                return {"ok": True,
                        "message": self._click_page_link(index, url, kind)}
            if step_obj.type == "web_page_digest":
                chars = max(100, min(8000, int(str(p.get("chars", 1200)))))
                self._require_page()
                scrolled = 0
                if str(p.get("scroll") or "").strip().lower() in (
                        "1", "true", "yes"):
                    # 用户要求：打开候选页后要往下滑、读完整篇再做语义判断。
                    # 长页面首屏常常只有导航和标题，不滚动就拿不到整篇内容。
                    scrolled = self._scroll_to_read()
                # 结构化解析而不是原样返回原始 HTML：优先取 main/article 正文，
                # 附带标题层级、正文链接触表、表单/密码框/iframe 计数——既给
                # AI 理解页面核心信息的材料，也为可信度评估提供恶意特征信号。
                data = self._run_js_object(
                    "(function(){var main=document.querySelector("
                    "'main,article,[role=main]')||document.body;"
                    "var heads=[].slice.call(document.querySelectorAll('h1,h2'))"
                    ".slice(0,8).map(function(h){return (h.innerText||'')"
                    ".replace(/\\s+/g,' ').trim();}).filter(Boolean);"
                    "var text=((main&&main.innerText)||'').slice(0,%d);"
                    "var links=[],seen={};"
                    "document.querySelectorAll('a[href]').forEach(function(a){"
                    "var h=a.href||'';"
                    "if(!/^https?:/i.test(h)||seen[h])return;"
                    "var r=a.getBoundingClientRect();"
                    "if(r.width<1||r.height<1)return;"
                    "var t=(a.innerText||a.textContent||'')"
                    ".replace(/\\s+/g,' ').trim();"
                    "if(!t)return;seen[h]=1;"
                    "links.push({text:t.slice(0,60),href:h,kind:'link'});});"
                    # 镜像站经常把入口地址用纯文本写在页面里（需复制粘贴到
                    # 地址栏），不是 <a> 链接。把正文里出现的 http(s) 网址
                    # 也收进来，标 kind=text_url，引擎/AI 据此直接打开而非点击。
                    "var raw=(document.body.innerText||''),re=/https?:\\/\\/"
                    "[^\\s<>\\\"']+/gi,m;"
                    "while((m=re.exec(raw))!==null){var u=m[0]"
                    ".replace(/[.,;:!?\\)\\]]+$/,'');"
                    "if(!/^https?:/i.test(u)||seen[u])continue;seen[u]=1;"
                    "links.push({text:u.slice(0,60),href:u,kind:'text_url'});}"
                    "return JSON.stringify({text:text,heads:heads,"
                    "links:links.slice(0,24),"
                    "forms:document.forms.length,"
                    "passwords:document.querySelectorAll("
                    "'input[type=password]').length,"
                    "iframes:document.querySelectorAll('iframe').length});})()"
                    % chars)
                title = self._browser.title()
                return {"ok": True, "message": title, "title": title,
                        "text": str(data.get("text") or ""),
                        "heads": data.get("heads") or [],
                        "links": [x for x in (data.get("links") or [])
                                  if isinstance(x, dict)][:24],
                        "scrolled": scrolled,
                        "forms": int(data.get("forms") or 0),
                        "passwords": int(data.get("passwords") or 0),
                        "iframes": int(data.get("iframes") or 0),
                        "url": self._browser.current_url()}
            message = self.execute(step_obj)
            return {"ok": True, "message": message}
        except Exception as exc:  # noqa: BLE001 - 跨线程需把异常带回
            return {"ok": False, "message": str(exc)}

    def execute(self, step: Step) -> str:
        p = step.params
        if step.type == "web_open":
            return self._open(p["url"])
        if step.type == "web_search":
            return self._search(p.get("query", ""), p.get("site", ""),
                                p.get("open", ""))
        if step.type == "web_fill":
            return self._fill(p["selector"], p.get("value", ""))
        if step.type == "web_click":
            return self._click(p["selector"])
        if step.type == "web_screenshot":
            return self._screenshot(p.get("path") or "")
        if step.type == "web_extract":
            return self._extract(p.get("selector", ""), p.get("attr", ""),
                                 p.get("save_path", ""))
        raise ValueError(f"网页模块不支持的步骤类型：{step.type}")

    # ------------------------------------------------------------------
    def _normalize_url(self, url: str) -> str:
        url = url.strip()
        if not url:
            raise ValueError("网址不能为空")
        if not urlparse(url).scheme:
            url = "https://" + url
        return url

    def _diagnose(self, url: str) -> tuple[str, str]:
        """打开失败后做一次短时链路探测，返回 (原因码, 位置说明)。

        - 原因码为空串表示本机链路正常（多为区域限制/站点故障）；
        - 探测全程为 Qt 异步，不阻塞界面；探测异常时返回空码，绝不误判。
        """
        from dandanzhushou.core.automation import net_diag
        code = net_diag.diagnose_network(url)
        _scheme, host, port = net_diag.split_url(url)
        detail = f"（目标：{host}:{port}）" if host else ""
        return code, detail

    def _fail_open(self, url: str, default_code: str) -> None:
        """记录审计并抛出含原因与建议的用户可见错误。"""
        from dandanzhushou.core.automation import net_diag
        code, detail = self._diagnose(url)
        code = code or default_code
        audit.record("WEB_ACCESS_FAIL", category=code,
                     ref_digest=audit.digest(url))
        raise WebAccessError(net_diag.build_failure_message(url, code, detail))

    def _reset_view(self) -> None:
        """加载/脚本超时后停掉当前导航，把页面交回可用状态（下次重新导航）。

        WebView2 不会像 Qt WebEngine 那样「超时一次后渲染进程永久假死」，
        但仍需显式 Stop，避免后台半截导航和下一次导航互相打断。
        """
        if self._browser is not None:
            self._browser.stop()

    def _open(self, url: str) -> str:
        """打开网址；单次失败会自动重试并尝试写法变体（内置加速的一环）。

        「有时能打开、有时打不开」的站点大多是瞬时抖动或解析落到了坏节点：
        同一地址稍后重试、或换成 http/www 的另一种写法，往往就能进。重试
        只在快速失败（连接被重置/立刻报错）时扩展变体——真正的超时说明
        目标就是不响应，换写法只会白白多等几十秒。
        """
        full = self._normalize_url(url)
        browser = self._ensure_browser()
        # 每次显式打开网址都是一次新的页面会话：重新允许下载一个文件
        browser.reset_download_guard()
        retry_timeout = min(_LOAD_TIMEOUT_MS, 12_000)
        attempts: list[tuple[str, int]] = [(full, _LOAD_TIMEOUT_MS)]
        succeeded = False
        target, attempt_index, timed_out = full, 0, False

        while attempt_index < len(attempts) and attempt_index < 4:
            target, timeout_ms = attempts[attempt_index]
            started = time.monotonic()
            ok, timed_out = self._open_once(target, timeout_ms)
            elapsed = time.monotonic() - started
            if ok:
                succeeded = True
                break
            if attempt_index == 0:
                attempts.append((full, retry_timeout))
                if elapsed < 6.0:
                    attempts.extend(
                        (v, retry_timeout) for v in self._url_variants(full)
                        if v != full)
                self._wait_ms(400)
            elif attempt_index < 3:
                self._wait_ms(800)
            attempt_index += 1

        if not succeeded:
            self._fail_open(full, "load_timeout" if timed_out else "blocked")

        # 仅首次加载完成后显示并置前；后续步骤在同一窗口内导航，不再重复
        # show/activate——否则每次跳页都会抢焦点并加重白屏跳动感。
        # 静默模式（后台找镜像）下不显示窗口，进度只走任务简述日志。
        if not self._silent and not browser.is_visible():
            browser.show()
        note = ""
        if target != full:
            note = f"；原地址打不开，已自动改用 {target}"
        if attempt_index:
            note += f"（第 {attempt_index + 1} 次尝试成功）"
        return f"已打开：{target}（当前页面：{browser.title()}{note}）"

    def _open_once(self, url: str, timeout_ms: int) -> tuple[bool, bool]:
        """单次导航；返回 (是否成功, 是否超时)。超时后停掉导航。"""
        browser = self._ensure_browser()
        ok, timed_out = browser.open(url, timeout_ms)
        if timed_out:
            self._reset_view()
            return False, True
        return bool(ok), False

    @staticmethod
    def _wait_ms(ms: int) -> None:
        """等待一小段时间（浏览器在自己的线程里跑，这里直接睡眠即可）。"""
        if ms > 0:
            time.sleep(ms / 1000.0)

    @staticmethod
    def _url_variants(url: str) -> list[str]:
        """常见写法变体：换 http/https、加/去 www。"""
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return []
        host = parsed.netloc
        if "@" in host or ":" in host:
            return []
        if "." not in host or host.replace(".", "").isdigit():
            return []
        path = parsed.path or "/"
        query = f"?{parsed.query}" if parsed.query else ""
        alt_scheme = "http" if parsed.scheme == "https" else "https"
        www_host = (host[4:] if host.lower().startswith("www.") else "www." + host)
        return [
            f"{alt_scheme}://{host}{path}{query}",
            f"{parsed.scheme}://{www_host}{path}{query}",
        ]

    def _run_js(self, script: str):  # noqa: ANN202
        browser = self._ensure_browser()
        try:
            return browser.run_js(script, _JS_TIMEOUT_MS)
        except TimeoutError:
            # 超时与加载超时同样会让页面进入异常态；先停掉导航再抛错。
            self._reset_view()
            raise TimeoutError("JavaScript 执行超时")

    def _result_links(self, limit: int = 10, timeout_ms: int = 6000,
                      min_links: int = 2) -> list[dict]:
        """从当前搜索结果页提取「标题链接」（h1/h2/h3 里的链接）。

        通用结构判断而非站点关键词：主流搜索引擎都把结果标题包在标题标签
        里，因此换任何搜索引擎/站点都走同一套提取，不维护「站点→选择器」
        清单。只保留可见且可点击的 http(s) 绝对地址；结果页普遍是异步渲染，
        因此在 ``timeout_ms`` 内轮询，凑够 ``min_links`` 条即提前返回。
        返回 [{"text","href","promoted"}]；``promoted`` 是该条目附近文本里
        出现「广告/推广/赞助」标记，仅作排序提示，不在这里丢弃。
        """
        self._require_page()
        script = (
            "(function(){const out=[],seen=new Set();"
            "document.querySelectorAll('h1 a[href],h2 a[href],h3 a[href]')"
            ".forEach(function(a){const h=a.href||'',r=a.getBoundingClientRect();"
            "if(!/^https?:/i.test(h)||seen.has(h))return;"
            "if(r.width<1||r.height<1)return;"
            "const t=(a.innerText||'').replace(/\\s+/g,' ').trim();"
            "if(!t)return;seen.add(h);"
            # 搜索结果里的推广位通常带「广告/推广」小字：向上取几层容器文本
            # 做通用标记（到整页层级就停，避免把全页文字都算进来），让调用
            # 方把广告排到最后——不写死任何站点选择器
            "let box=a,ctx='';"
            "for(let i=0;i<3;i++){const up=box.parentElement;"
            "if(!up||up.tagName==='BODY'||up.tagName==='HTML')break;"
            "const txt=(up.innerText||'').replace(/\\s+/g,' ').trim();"
            "if(txt.length>600)break;box=up;ctx=txt;}"
            "const promoted=/\u5e7f\u544a|\u63a8\u5e7f|\u8d5e\u52a9|"
            "\u5e7f\u544a\u4f4d/.test(ctx);"
            "out.push({text:t,href:h,promoted:promoted});});"
            "return JSON.stringify({links:out.slice(0,%d)});})()"
        ) % max(1, int(limit))
        spent = 0
        while True:
            data = self._run_js_object(script)
            links = data.get("links")
            links = links if isinstance(links, list) else []
            if len(links) >= max(1, int(min_links)) or spent >= timeout_ms:
                return links
            self._wait_ms(300)
            spent += 300

    def _click_result(self, index: int) -> str:
        """在搜索结果页上真实点击第 N 条结果，并返回跳转后的网址。

        与 ``_result_links`` 使用完全相同的「标题里的可见链接」判定，保证
        序号对齐；点击走浏览器自身的导航/跳转链（含搜索站的重定向页），
        而不是直接按提取到的 href 另开一次导航。若链接是 ``target=_blank``
        这类会点开新标签、主视图不跟随的，退回在主窗口打开该链接。
        """
        if self._browser is None and self._search_page_url:
            # 上一条候选打开失败时 _open 会停掉导航。不先恢复就会让剩余
            # 候选全部报「请先添加打开网页步骤」。回到结果页后序号不变。
            self._open(self._search_page_url)
        self._require_page()
        current = self._browser.current_url()
        if (self._search_page_url and current
                and not current.startswith(self._search_page_url)):
            # 上一条候选点击后已经离开结果页：先回到结果页，保证序号
            # 对应的是同一批搜索结果，而不是新页面上的链接
            self._open(self._search_page_url)
            current = self._browser.current_url()
        before = current
        script = (
            "(function(){const links=[],seen=new Set();"
            "document.querySelectorAll('h1 a[href],h2 a[href],h3 a[href]')"
            ".forEach(function(a){const h=a.href||'',r=a.getBoundingClientRect();"
            "if(!/^https?:/i.test(h)||seen.has(h))return;"
            "if(r.width<1||r.height<1)return;"
            "const t=(a.innerText||'').replace(/\\s+/g,' ').trim();"
            "if(!t)return;seen.add(h);links.push(a);});"
            "const i=%d-1;"
            "if(i<0||i>=links.length){return JSON.stringify({ok:false,"
            "count:links.length});}"
            "const el=links[i];el.scrollIntoView({block:'center'});"
            "const href=el.href;"
            # 必须延后到本次脚本回调返回之后再点击：同步 click() 会立刻触发
            # 导航、销毁脚本上下文，导致 JS 回调永不返回（实测报超时）。
            "setTimeout(function(){try{el.click();}catch(e){}},100);"
            "return JSON.stringify({ok:true,count:links.length,href:href});})()"
        ) % max(1, int(index))
        r = self._run_js_object(script)
        if not r.get("ok"):
            raise RuntimeError(
                f"结果页上只有 {r.get('count', 0)} 条可点击结果，"
                f"没有第 {index} 条（页面可能已变化）")
        href = str(r.get("href", ""))
        current = self._settle_url(before)
        if current and current != before:
            self._wait_load()
            note = self._pass_safety_interstitial()
            return (f"已点击第 {index} 条搜索结果并跳转到：{current}"
                    f"（页面：{self._browser.title()}）{note}")
        # 新标签链接：点击没有让主视图跳转，兜底在同一窗口打开
        opened = self._open(href)
        note = self._pass_safety_interstitial()
        return (f"已点击第 {index} 条搜索结果，但主窗口未跟随跳转，"
                f"已改为同一窗口打开：{href}。{opened}{note}")

    def _click_page_link(self, index: int, url: str = "",
                         kind: str = "") -> str:
        """在当前页面内跟进第 N 条入口。

        - ``kind=text_url``：该条是页面上以纯文本写出的网址（无法点击，
          镜像站常见），直接在本窗口打开 ``url``，模拟「复制粘贴到地址栏」；
        - 否则按真实链接处理：优先找到 href 与 ``url`` 一致的 ``<a>`` 点击，
          走浏览器自身跳转链；找不到或点击不跟随就退回同窗打开。
        """
        self._require_page()
        if kind == "text_url" and url:
            # 页面纯文本里的网址：没有可点击元素，直接打开即可
            opened = self._open(url)
            note = self._pass_safety_interstitial()
            return (f"页面上以文本给出的入口地址无法点击，"
                    f"已直接打开：{url}。{opened}{note}")
        before = self._browser.current_url()
        # 优先按 url 精确匹配 <a>（digest 的 links 里混了文本网址，序号
        # 不再与纯 <a> 列表对齐，所以用 href 匹配最稳）
        target = (url or "").strip()
        js_url = json.dumps(target)
        script = (
            "(function(){const target=%s;"
            "const links=[],seen=new Set();"
            "document.querySelectorAll('a[href]').forEach(function(a){"
            "const h=a.href||'',r=a.getBoundingClientRect();"
            "if(!/^https?:/i.test(h)||seen.has(h))return;"
            "if(r.width<1||r.height<1)return;"
            "const t=(a.innerText||a.textContent||'')"
            ".replace(/\\s+/g,' ').trim();"
            "if(!t)return;seen.add(h);links.push(a);});"
            "let el=null;"
            "if(target){for(const a of links){if(a.href===target)"
            "{el=a;break;}}}"
            "if(!el){const i=%d-1;"
            "if(i<0||i>=links.length){return JSON.stringify({ok:false,"
            "count:links.length});}el=links[i];}"
            "el.scrollIntoView({block:'center'});"
            "const href=el.href;"
            "setTimeout(function(){try{el.click();}catch(e){}},100);"
            "return JSON.stringify({ok:true,count:links.length,href:href});})()"
        ) % (js_url, max(1, int(index)))
        r = self._run_js_object(script)
        if not r.get("ok"):
            # <a> 列表里找不到目标，且没给可点击的 url：退回直接打开 url
            if target:
                opened = self._open(target)
                note = self._pass_safety_interstitial()
                return (f"第 {index} 条入口未找到可点击元素，"
                        f"已直接打开：{target}。{opened}{note}")
            raise RuntimeError(
                f"当前页面上只有 {r.get('count', 0)} 条可点击链接，"
                f"没有第 {index} 条（页面可能已变化）")
        href = str(r.get("href", "")) or target
        current = self._settle_url(before)
        if current and current != before:
            self._wait_load()
            note = self._pass_safety_interstitial()
            return (f"已点击第 {index} 条页面链接并跳转到：{current}"
                    f"（页面：{self._browser.title()}）{note}")
        self._open(href)
        note = self._pass_safety_interstitial()
        return (f"已点击第 {index} 条页面链接，但主窗口未跟随跳转，"
                f"已改为同一窗口打开：{href}{note}")

    def _pass_safety_interstitial(self, max_rounds: int = 2) -> str:
        """若当前页是外链安全提示/中转页，自动通过它；返回附在步骤消息后的说明。

        不是提示页时原样返回空串。通过方式按可靠性排序：
        1. URL 查询参数里就有真实目标（``extract_redirect_target``），且页面
           很薄或带「离开/安全提示」措辞——直接取出目标地址打开；
        2. 页面上有且仅有一个「继续访问」类按钮/链接——真实点击它。
        ``max_rounds`` 允许连环中转；``seen`` 防止视图未跳转时死循环。
        """
        note = ""
        seen: set[str] = set()
        for _ in range(max(1, int(max_rounds))):
            if self._browser is None:
                break
            current = self._browser.current_url()
            if current in seen:
                break
            seen.add(current)
            target = extract_redirect_target(current)
            if target and self._page_is_thin_or_warning():
                self._open(target)
                note = f"（已自动通过外链安全提示页，真实地址：{target}）"
                continue
            if self._click_continue_button():
                note = "（已自动通过外链安全提示页）"
                continue
            break
        return note

    def _page_is_thin_or_warning(self) -> bool:
        """当前页是否「正文极薄或带安全提示措辞」——中转提示页的结构特征。

        正常文章页正文都很长；只有薄页/提示页才允许走参数直取，防止把
        带同名参数的正常页面（如论坛帖 ?url=...）误判成中转页。
        """
        data = self._run_js_object(
            "(function(){var t=(document.body?document.body.innerText:'')"
            ".replace(/\\s+/g,' ').trim();return JSON.stringify({len:t.length,"
            "warn:/\u79bb\u5f00|\u5916\u90e8\u94fe\u63a5|\u5b89\u5168\u63d0\u793a|"
            "\u98ce\u9669|\u5373\u5c06\u8df3\u8f7c|\u7ee7\u7eed\u8bbf\u95ee/i"
            ".test(t)});})()")
        return bool(data.get("warn")) or int(data.get("len") or 0) < 400

    def _click_continue_button(self) -> bool:
        """点击页面上唯一的「继续访问」类按钮/链接；发生跳转返回 True。

        文案清单是「继续访问/仍要访问/Continue」这类通用按钮文案，与具体
        站点无关；要求全页只有一条匹配，避免误点正常页面里的同名按钮
        （例如文章页的「继续阅读」不在清单内，且有多条候选时宁可不动）。
        """
        if self._browser is None:
            return False
        before = self._browser.current_url()
        script = (
            "(function(){const cand=[];"
            "document.querySelectorAll('a[href],button').forEach(function(el){"
            "const r=el.getBoundingClientRect();if(r.width<1||r.height<1)return;"
            "const t=(el.innerText||el.textContent||'')"
            ".replace(/\\s+/g,' ').trim();"
            "if(!t||t.length>12)return;"
            "if(!/^(\u7ee7\u7eed\u8bbf\u95ee|\u7ee7\u7eed\u524d\u5f80|"
            "\u7ee7\u7eed\u6253\u5f00|\u8bbf\u95ee\u8be5\u7f51\u7ad9|"
            "\u4ecd\u8981\u8bbf\u95ee|\u4ecd\u8981\u7ee7\u7eed|"
            "\u5ffd\u7565\u98ce\u9669.*|\u5ffd\u7565\u8b66\u544a.*|"
            "\u7ee7\u7eed|continue.*|proceed.*)$/i.test(t))return;"
            "cand.push(el);});"
            "if(cand.length!==1){return JSON.stringify({ok:false});}"
            "const el=cand[0];el.scrollIntoView({block:'center'});"
            "const href=el.href||'';"
            "setTimeout(function(){try{el.click();}catch(e){}},100);"
            "return JSON.stringify({ok:true,href:href});})()"
        )
        r = self._run_js_object(script)
        if not r.get("ok"):
            return False
        current = self._settle_url(before)
        if current and current != before:
            self._wait_load()
            return True
        # 点击没让主视图跳转（如 target=_blank）：退回同窗打开按钮的 href
        href = str(r.get("href") or "")
        if href.startswith(("http://", "https://")):
            self._open(href)
            return True
        return False

    def _scroll_to_read(self, max_steps: int = 6,
                        pause_ms: int = 150) -> int:
        """逐屏向下滚动，让懒加载内容渲染出来；返回实际滚动次数。

        长文章/汇总页的正文往往要滚动后才加载，只看首屏会把「整页语义」
        判错。滚到页面底部、或位置不再变化就停，避免死循环。
        """
        steps = 0
        last_y = -1
        for _ in range(max(1, int(max_steps))):
            data = self._run_js_object(
                "(function(){var d=document.documentElement;"
                "window.scrollBy(0,Math.max(300,"
                "Math.floor((window.innerHeight||600)*0.9)));"
                "return JSON.stringify({y:Math.round(window.scrollY||0),"
                "h:Math.max(d.scrollHeight,(document.body||d).scrollHeight),"
                "vh:window.innerHeight||0});})()")
            self._wait_ms(pause_ms)
            y = int(data.get("y") or 0)
            h = int(data.get("h") or 0)
            vh = int(data.get("vh") or 0)
            steps += 1
            if y <= last_y or (vh and y + vh >= h - 2):
                break
            last_y = y
        return steps

    def _open_search(self, query: str, site: str = "",
                     limit: int = 10) -> tuple[str, list[dict]]:
        """打开站内搜索结果页并返回 (面向用户的消息, 候选链接)。"""
        query = (query or "").strip()
        if not query:
            raise ValueError("搜索关键词不能为空")
        # site_knowledge 是无内部依赖的纯站点事实模块，core 层可安全引用
        from dandanzhushou.ai.site_knowledge import build_search_url, normalize_search_site
        url = build_search_url(query, site)
        msg = self._open(url)
        # 记录结果页地址：同一次搜索里连续点击多条候选时，用于点前回位
        self._search_page_url = (self._browser.current_url()
                                 if self._browser is not None else url)
        head = f"已在{normalize_search_site(site)}搜索「{query}」。{msg}"
        return head, self._result_links(limit=max(1, int(limit)))

    def _search(self, query: str, site: str = "",
                open_result: str = "") -> str:
        """一步打开站内搜索结果页：URL 由站点事实表确定性构造，
        不再靠模型臆造搜索框选择器，也省去 打开→填表→点击 的多步等待。

        ``open_result`` 为数字时直接打开第 N 条真实结果；为 ``"ai"`` 时
        由执行引擎先收集候选、交给 AI 挑选并校验（见 ``_exec_web_search_ai``），
        本方法不处理该分支，避免在后台线程里等待模型推理。
        """
        query = (query or "").strip()
        if not query:
            raise ValueError("搜索关键词不能为空")
        wanted = str(open_result or "").strip()
        if wanted.lower() == "ai":
            raise RuntimeError("open=ai 需要由执行引擎完成候选选择，不能直接调用搜索")
        index = 0
        if wanted:
            try:
                index = int(wanted)
            except ValueError as exc:
                raise ValueError(
                    f"open 参数必须是数字或 ai（1 为第一条）：{open_result}"
                ) from exc
            if index < 1:
                raise ValueError(f"open 参数从 1 开始：{open_result}")
        # 候选只抽取一次：数字 open 直接复用这里的结果，避免两次加载导致
        # 搜索结果排序抖动、打开条目与回报条目不一致（专项测试实测）。
        if not index:
            # 只停在结果页时不要抽取候选：抽取要轮询等待异步渲染，白白多花
            # 数秒，还会在「只打开搜索页」的调用里引入无关失败。
            from dandanzhushou.ai.site_knowledge import (
                build_search_url, normalize_search_site)
            opened = self._open(build_search_url(query, site))
            return f"已在{normalize_search_site(site)}搜索「{query}」。{opened}"
        head, links = self._open_search(query, site, max(index, 10))
        if not links:
            raise RuntimeError(
                f"搜索结果页里没有找到可打开的链接（第 {index} 条），"
                "请改为只打开搜索结果页或换一种做法")
        target = links[min(index, len(links)) - 1]
        opened = self._open(target["href"])
        return (f"{head}\n已打开第 {min(index, len(links))} 条结果"
                f"「{target['text']}」。{opened}")

    def _run_js_object(self, script: str) -> dict:
        """执行预期返回对象的 JS 并解析为 dict。

        约定 JS 侧统一 ``JSON.stringify``，避免跨运行时把对象封送成
        Python dict 时的行为差异。
        """
        raw = self._run_js(script)
        try:
            data = json.loads(raw) if isinstance(raw, str) else raw
        except (json.JSONDecodeError, TypeError) as exc:
            raise RuntimeError(f"网页脚本返回了无法解析的结果：{raw!r}") from exc
        if not isinstance(data, dict):
            raise RuntimeError(f"网页脚本返回的不是对象：{raw!r}")
        return data

    def _fill(self, selector: str, value: str) -> str:
        self._require_page()
        script = (
            "(function(){const el=document.querySelector(%s);"
            "if(!el){return JSON.stringify({ok:false,error:'元素未找到: '+%s});}"
            "el.focus();"
            "const proto=Object.getPrototypeOf(el);"
            "const desc=Object.getOwnPropertyDescriptor(proto,'value');"
            "if(desc&&desc.set){desc.set.call(el,%s);}else{el.value=%s;}"
            "el.dispatchEvent(new Event('input',{bubbles:true}));"
            "el.dispatchEvent(new Event('change',{bubbles:true}));"
            "return JSON.stringify({ok:true,value:el.value});})()"
        ) % (json.dumps(selector), json.dumps(selector),
             json.dumps(value), json.dumps(value))
        r = self._run_js_object(script)
        if not r.get("ok"):
            raise RuntimeError(f"填表失败：{r.get('error') or r}")
        return f"已填写 {selector}"

    def _settle_url(self, before: str, timeout_ms: int = 1500) -> str:
        """点击可能触发跳转：短暂等待网址变化后返回当前地址。

        重规划后的替代做法常是「点搜索结果进入镜像站」，用户需要知道最后
        真正打开的是哪个网址；因此点击结果统一附带当前网址。没有跳转时
        最多等 ``timeout_ms`` 后返回原地址，不拖慢普通按钮点击。
        """
        if self._browser is None:
            return before
        try:
            return self._browser.settle_url(before, timeout_ms)
        except (TimeoutError, RuntimeError):
            return self._browser.current_url() or before

    def _wait_load(self, timeout_ms: int = 8000) -> None:
        """点击触发导航后，等页面加载完再读标题/正文（有界等待）。"""
        if self._browser is None:
            return
        self._browser.wait_idle(timeout_ms)

    def _click(self, selector: str) -> str:
        self._require_page()
        script = (
            "(function(){const el=document.querySelector(%s);"
            "if(!el){return JSON.stringify({ok:false});}"
            "el.scrollIntoView();el.click();"
            "return JSON.stringify({ok:true});})()"
        ) % json.dumps(selector)
        # 必须在点击前取基准地址：同页锚点跳转在 click() 里同步完成，
        # 点完再取会把「跳转后的新地址」当成基准，永远检测不到变化。
        before = self._browser.current_url()
        r = self._run_js_object(script)
        if not r.get("ok"):
            raise RuntimeError(f"未找到可点击元素：{selector}")
        current = self._settle_url(before)
        if current == before:
            # 同页锚点跳转不会改变 core.Source，只能问页面自己的地址
            current = self._effective_location(before)
        if current and current != before:
            return f"已点击 {selector}，已跳转到：{current}"
        return f"已点击 {selector}（当前网址：{current or before}）"

    def _effective_location(self, fallback: str) -> str:
        """页面当前地址（含同页锚点）；取不到时退回已知地址。

        WebView2 的 ``Source`` 不反映 ``#fragment`` 变化，而 ``location.href``
        会。对 NavigateToString 生成的页面（地址是 about:blank）把 fragment
        拼回用户看到的那条 data: 地址。
        """
        try:
            loc = str(self._run_js("location.href") or "")
        except Exception:  # noqa: BLE001
            return fallback
        if loc.startswith("about:") and fallback.startswith("data:"):
            frag = loc[loc.index("#"):] if "#" in loc else ""
            return fallback.split("#", 1)[0] + frag
        return loc or fallback

    def _extract(self, selector: str, attr: str, save_path: str) -> str:
        self._require_page()
        if selector:
            if attr:
                script = "(function(){const el=document.querySelector(%s);" \
                         "return el?el.getAttribute(%s):null;})()" % (
                    json.dumps(selector), json.dumps(attr))
            else:
                script = "(function(){const el=document.querySelector(%s);" \
                         "return el?el.innerText:null;})()" % json.dumps(selector)
        else:
            script = "document.body.innerText"
        value = self._run_js(script)
        if value is None:
            raise RuntimeError("未提取到内容（选择器无匹配）")
        text = str(value)
        if save_path:
            path = Path(save_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            return f"已提取 {len(text)} 个字符并保存到 {path}"
        preview = text if len(text) <= 200 else text[:200] + "……"
        return f"提取成功（{len(text)} 字符）：{preview}"

    def _screenshot(self, path: str) -> str:
        self._require_page()
        # 等待渲染稳定
        self._wait_ms(300)
        if not path:
            path = str(EXPORT_DIR / f"web_{time.strftime('%Y%m%d_%H%M%S')}.png")
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        if not self._browser.screenshot(str(out)):
            raise RuntimeError(f"截图保存失败：{out}")
        return f"截图已保存：{out}"

    def close(self) -> None:
        if self._browser is not None:
            self._browser.close()
            self._browser = None


# 地址栏输入 → URL 的解析规则（浏览器工具栏复用同一套语义）
_interpret_address = interpret_address

"""NovelAI 直连 API 客户端（仅标准库，无第三方依赖）。

端点（2026-08 实测）：
- POST https://image.novelai.net/ai/generate-image   JSON 载荷，响应为 ZIP（内含 DEFLATE 压缩的 PNG）
- GET  https://image.novelai.net/user/subscription   订阅档位与 Anlas 余额
- 备用生成端点 https://api.novelai.net/ai/generate-image（部分地区不可达）

代理：优先显式传入，其次环境变量 NAI_PROXY；支持 http:// 代理（CONNECT 隧道）。
令牌只通过参数传入，本模块不打印、不落盘。
"""

import base64
import io
import json
import os
import time
import urllib.error
import urllib.request
import uuid
import zlib

from PIL import Image


def _say(*args, **kw):
    """打日志的兜底版本：控制台编码（GBK）编不出的字符替换成 ? 再打，绝不抛异常。

    为什么需要：print 遇到编不出的字符会抛 UnicodeEncodeError，
    而 ComfyUI 打印这个异常时又编不出来 —— 结果是执行线程直接死掉、
    任务永远卡在 0%（2026-09-25 那次日志里的 1024^2 就是这么挂的）。
    宁可日志里出现几个问号，也不能让出图挂掉。
    """
    try:
        print(*args, **kw)
    except UnicodeEncodeError:
        safe = [str(a).encode("gbk", "replace").decode("gbk", "replace") for a in args]
        print(*safe, **kw)
IMAGE_HOST = "https://image.novelai.net"
API_HOST = "https://api.novelai.net"
# 只走主端点。api.novelai.net 已被官方停用（2026-09 实测）：
#   · 出图 → 404「we announced the deprecation of api.novelai.net for image generation」
#   · V4.5/V5 模型名 → 400「model must be a valid enum value」
# 以前"连不上就换备用端点"，结果是代理抖一下就被切到这个废弃地址，
# 报出一句和真实原因无关的错。现在改成同端点重试（见 _http_retry_net）。
GENERATE_HOSTS = (IMAGE_HOST,)
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
_TIER_NAMES = {0: "Paper", 1: "Tablet", 2: "Scroll", 3: "Opus"}


class NAIError(Exception):
    """带 HTTP 状态码的 NovelAI 错误；status=0 表示网络/代理层失败。"""

    def __init__(self, message, status=0):
        super().__init__(message)
        self.status = status


def _proxy_url(proxy=None):
    p = (proxy or "").strip() or os.environ.get("NAI_PROXY", "").strip()
    if p and not p.startswith("http"):
        raise NAIError(f"代理地址需要以 http:// 开头，当前为: {p}")
    return p or None


def _multipart(body, attachments, boundary):
    """按官方客户端的形状拼 multipart/form-data：字段名 request 装 JSON，其余是图片块。

    参考图不能用 JSON 里的 base64 直接发（那样服务端会去调它内部的编码服务，报
    encode-director 失败）；必须作为文件块上传，JSON 里只留文件块的名字。
    """
    out = bytearray()
    parts = [("request", "request.json", body, "application/json")]
    parts += [(name, f"{name}.png", data, "image/png") for name, data in attachments.items()]
    for name, filename, data, ctype in parts:
        out += (f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
                f"Content-Type: {ctype}\r\n\r\n").encode("utf-8")
        out += data
        out += b"\r\n"
    out += f"--{boundary}--\r\n".encode("utf-8")
    return bytes(out)


def _http(url, token=None, body=None, proxy=None, timeout=120, method=None, attachments=None):
    """返回 (status, body_bytes, content_type)。HTTP >=400 不抛异常，由调用方处理。"""
    handlers = []
    p = _proxy_url(proxy)
    if p:
        handlers.append(urllib.request.ProxyHandler({"http": p, "https": p}))
    opener = urllib.request.build_opener(*handlers)
    headers = {"User-Agent": _UA, "Accept": "*/*"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        if attachments:
            boundary = "----NAIFormBoundary" + uuid.uuid4().hex
            data = _multipart(data, attachments, boundary)
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        else:
            headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.read(), resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers.get("Content-Type", "")
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        reason = getattr(e, "reason", e)
        hint = ("\n—— 本机无法直连 NovelAI：在节点代理框填 http://127.0.0.1:代理端口"
                "（Clash 常见 7890/7897），或在代理客户端开 TUN/系统代理模式") if not p else \
               (f"\n—— 经代理 {p} 的连接被中途断开（代理本身通常是好的，多为线路抖动）。"
                "直接再点一次「开始」就行；如果反复出现，去代理里换个节点或开 TUN 模式")
        raise NAIError(f"网络错误: {reason}{hint}", status=0) from e


# 连接被重置时的重试次数。比 429 的重试少：万一第一次其实已经出图并扣费，重试会再扣一次。
_NET_TRIES = 3

# 并发锁（"Concurrent generation is locked"）最多等多久。
# 这个锁是服务器那边"上一次生成还没结束"造成的，只能等它自己放开；
# 以前一共只等 15 秒就放弃（1+2+4+8），上一次稍微慢一点、或者上一轮请求被中断过，
# 后面几次点击就会全部失败 —— 2026-09-27 就是这么报的 429。
_LOCK_WAIT = 150.0
_LOCK_STEP = 5.0


def _http_retry_net(url, token=None, body=None, proxy=None, timeout=120, attachments=None):
    """网络层中断（status=0）自动重试；HTTP 错误码不在这里处理。"""
    for i in range(1, _NET_TRIES + 1):
        try:
            return _http(url, token=token, body=body, proxy=proxy, timeout=timeout,
                         attachments=attachments)
        except NAIError as e:
            if e.status != 0 or i == _NET_TRIES:
                raise
            wait = 1.5 * i
            _say(f"[NovelAI] 连接被中断，{wait:.1f} 秒后自动重试（第 {i}/{_NET_TRIES - 1} 次）：{e}",
                  flush=True)
            time.sleep(wait)


def parse_subscription(data):
    """从 /user/subscription 响应中提取档位、是否有效、是否有免费用量、Anlas 余额。

    Anlas 余额 = trainingStepsLeft.fixedTrainingStepsLeft（订阅每月送的额度）
              + trainingStepsLeft.purchasedTrainingSteps（自己买的，不过期）。
    只读前一项会漏掉已购的那部分 —— 本月的赠送额度用完后就会显示成 0（实际还有）。
    fixedTrainingStepsLeft 为负数时是"无限档"哨兵值。

    顺便带出账号的其它信息（官方接口里就这些，没有"某个模型专属额度"这种字段）：
      expires_at     订阅到期时间戳
      usage_percent  Opus 用量百分比（官方网页上也显示这个）
      usage_next_in  再过多少秒用量回落 1%
      priority_max   优先队列上限（perks.maxPriorityActions）
    """
    def find_int(obj, key):
        if isinstance(obj, dict):
            if key in obj and isinstance(obj[key], (int, float)):
                return int(obj[key])
            for v in obj.values():
                got = find_int(v, key)
                if got is not None:
                    return got
        elif isinstance(obj, list):
            for v in obj:
                got = find_int(v, key)
                if got is not None:
                    return got
        return None

    blank = {"tier": None, "tier_name": "unknown", "active": False, "opus": False,
             "anlas": None, "anlas_fixed": None, "anlas_purchased": None,
             "anlas_unlimited": False, "expires_at": None, "usage_percent": None,
             "usage_next_in": None, "priority_max": None}
    if not isinstance(data, dict):
        return blank
    tier = data.get("tier")
    active = bool(data.get("active"))
    fixed = find_int(data, "fixedTrainingStepsLeft")
    purchased = find_int(data, "purchasedTrainingSteps")
    unlimited = fixed is not None and fixed < 0
    if unlimited:
        anlas = None
    elif fixed is None and purchased is None:
        anlas = None
    else:
        anlas = max(0, fixed or 0) + max(0, purchased or 0)
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    perks = data.get("perks") if isinstance(data.get("perks"), dict) else {}
    return {
        "tier": tier,
        "tier_name": _TIER_NAMES.get(tier, "unknown"),
        "active": active,
        "opus": tier == 3 and active,
        "anlas": anlas,
        "anlas_fixed": fixed,
        "anlas_purchased": purchased,
        "anlas_unlimited": unlimited,
        "expires_at": data.get("expiresAt"),
        "usage_percent": usage.get("percent"),
        "usage_next_in": usage.get("timeUntilNextPercent"),
        "priority_max": perks.get("maxPriorityActions"),
    }


class NovelAIClient:
    def __init__(self, token, proxy=None, timeout=300, attempts=5):
        if not token or not token.strip():
            raise NAIError("未填写 NovelAI Token（网页右上角 Account → Get Persistent API Token，pst- 开头）")
        self.token = token.strip()
        self.proxy = _proxy_url(proxy)
        self.timeout = timeout
        self.attempts = max(1, attempts)

    # ---- 订阅 / 连通性 ----
    def subscription(self):
        """查订阅档位和 Anlas 余额。

        只在主端点重试：api.novelai.net 已经被官方停用（实测 /user/subscription 返回
        400「Please refresh NovelAI.net」，出图更是直接 404），换过去只会得到更难懂的报错。
        """
        return self._subscription_on(f"{IMAGE_HOST}/user/subscription")

    def _subscription_on(self, url):
        t0 = time.time()
        status, body, _ = _http_retry_net(url, token=self.token, proxy=self.proxy, timeout=30)
        latency_ms = int((time.time() - t0) * 1000)
        if status == 401:
            raise NAIError("令牌无效（401）——确认完整复制 pst- 开头的一整行，且未被重新生成吊销", status=401)
        if status != 200:
            raise NAIError(f"查询订阅失败 HTTP {status}: {body[:200].decode('utf-8', 'replace')}", status=status)
        info = parse_subscription(json.loads(body.decode("utf-8")))
        info["latency_ms"] = latency_ms
        info["proxy"] = self.proxy
        return info

    # ---- 生成 ----
    def generate(self, payload, attachments=None):
        """执行一次生成请求，返回 [png_bytes, ...]。

        attachments：要作为文件块一起上传的图片（精确参考的参考图走这里）。

        网络抖动 / 429 并发锁都在同一个端点上自动重试。
        注意：不再"连不上就换备用端点"—— api.novelai.net 已被官方停用
        （出图 404、模型名报 "model must be a valid enum value"），
        换过去只会把一次网络抖动变成一句看不懂的报错。
        """
        body = json.dumps(payload).encode("utf-8")
        return self._generate_on(f"{GENERATE_HOSTS[0]}/ai/generate-image", body, attachments)

    def _generate_on(self, url, body, attachments=None):
        """在指定端点上跑完重试逻辑。HTTP 层面的错误直接抛给上层决定要不要换端点。"""
        last_err = None
        lock_since = None
        attempt = 0
        while True:
            attempt += 1
            status, resp, ctype = _http_retry_net(url, token=self.token, body=body,
                                                  proxy=self.proxy, timeout=self.timeout,
                                                  attachments=attachments)
            if status == 200:
                return unzip_pngs(resp)
            text = resp[:500].decode("utf-8", "replace")
            if status == 401:
                raise NAIError("令牌失效（401）——请重新获取 Persistent API Token 并更新节点", status=401)
            if status == 402:
                raise NAIError("Anlas 不足（402）——改用 V4.5 Full 普通尺寸免费档，或充值/降低参数", status=402)
            if status == 403:
                raise NAIError(f"请求被拒绝（403，内容政策或权限）: {text}", status=403)
            if status == 429 or "concurrency" in text.lower():
                # 并发锁：服务器那边上一次生成还没结束。它会自己放开 —— 耐心等，
                # 而且这个等待**不占用** self.attempts 的次数（那是给别的错误的）。
                if lock_since is None:
                    lock_since = time.time()
                waited = time.time() - lock_since
                last_err = NAIError(
                    f"并发锁：服务器那边上一次生成还没结束（已等 {waited:.0f} 秒）。"
                    f"原样返回：{text}", status=429)
                if waited + _LOCK_STEP <= _LOCK_WAIT:
                    _say(f"[NovelAI] 上一次生成还没结束（并发锁），{_LOCK_STEP:.0f} 秒后再试"
                         f" —— 已等 {waited:.0f}/{_LOCK_WAIT:.0f} 秒", flush=True)
                    time.sleep(_LOCK_STEP)
                    continue
                last_err = NAIError(
                    f"并发锁：等了 {waited:.0f} 秒，服务器那边还是说上一次生成没结束。"
                    f"再等一两分钟重新点一次即可；如果一直这样，看看是不是别的地方"
                    f"（另一个浏览器窗口 / 手机 / 别的脚本）也在用同一个令牌出图。"
                    f"原样返回：{text}", status=429)
                break
            last_err = NAIError(f"生成失败 HTTP {status}: {text}", status=status)
            if "model must be a valid enum value" in text:
                last_err = NAIError(
                    "模型名不被服务器接受（model must be a valid enum value）——"
                    "通常是请求发到了已停用的 api.novelai.net。请更新节点后重试；"
                    "若仍报同一句，把节点里的「代理地址」清空或换个代理节点再试", status=status)
            elif status == 404 and "deprecat" in text.lower():
                last_err = NAIError(
                    "NovelAI 已停用这个接口地址（api.novelai.net）——请确认节点是最新版："
                    "出图只走 image.novelai.net", status=status)
            if status in (400, 404, 422, 500, 502, 503):
                break
            if attempt >= self.attempts:
                break
            time.sleep(min(8.0, 1.0 * (2 ** (attempt - 1))))
        raise last_err or NAIError("生成失败：未知错误")


# ---- 响应 ZIP 解包（PNG 为 DEFLATE 压缩，必须真解压） ----
def unzip_pngs(data):
    eocd = data.rfind(b"PK\x05\x06")
    pngs = []
    if eocd != -1:
        count = int.from_bytes(data[eocd + 10:eocd + 12], "little")
        ptr = int.from_bytes(data[eocd + 16:eocd + 20], "little")
        for _ in range(count):
            if ptr + 46 > len(data) or int.from_bytes(data[ptr:ptr + 4], "little") != 0x02014b50:
                break
            method = int.from_bytes(data[ptr + 10:ptr + 12], "little")
            csize = int.from_bytes(data[ptr + 20:ptr + 24], "little")
            usize = int.from_bytes(data[ptr + 24:ptr + 28], "little")
            name_len = int.from_bytes(data[ptr + 28:ptr + 30], "little")
            extra_len = int.from_bytes(data[ptr + 30:ptr + 32], "little")
            comment_len = int.from_bytes(data[ptr + 32:ptr + 34], "little")
            lho = int.from_bytes(data[ptr + 42:ptr + 46], "little")
            name = data[ptr + 46:ptr + 46 + name_len].decode("utf-8", "replace")
            ln_len = int.from_bytes(data[lho + 26:lho + 28], "little")
            le_len = int.from_bytes(data[lho + 28:lho + 30], "little")
            start = lho + 30 + ln_len + le_len
            if name.lower().endswith(".png"):
                if method == 8:
                    pngs.append(zlib.decompress(data[start:start + csize], -15))
                else:
                    pngs.append(data[start:start + usize])
            ptr += 46 + name_len + extra_len + comment_len
    if not pngs:  # 兜底：直接扫 PNG 签名（应对响应格式变化）
        sig = b"\x89PNG\r\n\x1a\n"
        pos = 0
        while True:
            s = data.find(sig, pos)
            if s == -1:
                break
            e = data.find(b"IEND", s)
            if e == -1:
                break
            pngs.append(data[s:e + 8])
            pos = e + 8
    if not pngs:
        head = data[:120].decode("latin1", "replace")
        raise NAIError(f"响应中没有 PNG 数据，head: {head!r}")
    return pngs


# ---- 载荷构造 ----
def build_payload(model_id, family, *, prompt, negative, width, height, steps, scale,
                  sampler, seed, n_samples=1, uc_preset_id="none", uc_preset_v3=4,
                  quality_preset_id="none", quality_toggle=True, cfg_rescale=0.0,
                  noise_schedule="karras", smea=False, smea_dyn=False, variety_plus=False,
                  decrisp=False, action="generate", image_b64=None, mask_b64=None,
                  strength=0.7, noise=0.0,
                  ref_b64=None, ref_type="character", ref_strength=1.0, ref_fidelity=1.0,
                  refs=None, characters=None):
    """构造生成载荷。V4+ 结构按 2026-08-30 抓包实测，V3 按社区成熟实现。

    characters：分角色提示词，形如 [{"prompt": "1girl, blue hair", "x": 0.3, "y": 0.5}, ...]
                x/y 为 None 表示不指定位置（交给 NovelAI 按顺序安排）。
    refs：多张精确参考图，形如 [{"b64": ..., "type": "character", "strength": 1.0,
          "fidelity": 1.0}, ...] —— 按顺序生成文件块 director_reference_0/1…
          （官方说明：多张参考图是"混合"生效，不是各自对应一个角色）
    ref_b64：老的单张写法；只有没给 refs 时才会用到它。
    """
    if family == "v3":
        if sampler == "ddim":
            sampler = "ddim_v3"
        params = {
            "width": width, "height": height,
            "steps": steps, "scale": scale, "sampler": sampler,
            "seed": seed, "n_samples": n_samples,
            "ucPreset": uc_preset_v3, "qualityToggle": quality_toggle,
            "autoSmea": False, "sm": bool(smea), "sm_dyn": bool(smea_dyn),
            "dynamic_thresholding": bool(decrisp),
            "legacy": False, "add_original_image": True,
            "cfg_rescale": cfg_rescale,
            "noise_schedule": noise_schedule if noise_schedule != "karras" else "native",
            "skip_cfg_above_sigma": 19 if variety_plus else None,
            "uc": negative,
        }
    else:
        params = {
            "params_version": 4,
            "width": width, "height": height,
            "scale": scale, "sampler": sampler, "steps": steps,
            "seed": seed, "n_samples": n_samples,
            "ucPresetId": uc_preset_id, "qualityPresetId": quality_preset_id,
            "autoSmea": False, "dynamic_thresholding": bool(decrisp),
            "controlnet_strength": 1, "legacy": False, "add_original_image": True,
            "cfg_rescale": cfg_rescale, "noise_schedule": noise_schedule,
            "legacy_v3_extend": False,
            "skip_cfg_above_sigma": 58 if variety_plus else None,
            "use_coords": False, "legacy_uc": False,
            "normalize_reference_strength_multiple": True,
            "inpaintImg2ImgStrength": strength if action == "inpaint" else 1,
            "characterPrompts": [],
            "tag_hint_qt": 1, "tag_hint_uc_preset": 2,
            "deliberate_euler_ancestral_bug": False, "prefer_brownian": True,
            "image_format": "png",
            "negative_prompt": negative,
            "v4_prompt": {"caption": {"base_caption": prompt, "char_captions": []},
                          "use_coords": False, "use_order": True},
            "v4_negative_prompt": {"caption": {"base_caption": negative, "char_captions": []},
                                   "legacy_uc": False},
        }
    if action in ("img2img", "inpaint"):
        params["image"] = image_b64
        params["strength"] = strength
        params["noise"] = noise
    if action == "inpaint":
        params["mask"] = mask_b64
        params["add_original_image"] = True
    if characters and family != "v3":
        # Character Prompts（分角色提示词）：每个角色一段自己的提示词，可以带一个位置。
        # 形状按官方 SDK 的 V4Caption/V4CharacterCaption + 社区成熟实现：
        #   caption.char_captions = [{"char_caption": 词, "centers": [{"x":..,"y":..}]}, ...]
        #   use_coords = 有没有人手动指定位置（都为 None 时不启用，让 NovelAI 按顺序排）
        #   负面那一侧要一一对应（同数量），所以按同样的位置补空字符串。
        use_coords = any(c.get("x") is not None for c in characters)

        def centers_of(c):
            # 没写位置的角色也给一个中心点（0.5,0.5）：官方要求每条 char_caption 都带 centers，
            # 具体用不用由 use_coords 决定。
            x, y = c.get("x"), c.get("y")
            return [{"x": float(0.5 if x is None else x), "y": float(0.5 if y is None else y)}]

        params["v4_prompt"]["caption"]["char_captions"] = [
            {"char_caption": c["prompt"], "centers": centers_of(c)} for c in characters
        ]
        params["v4_prompt"]["use_coords"] = use_coords
        params["v4_prompt"]["use_order"] = True
        params["v4_negative_prompt"]["caption"]["char_captions"] = [
            {"char_caption": c.get("negative", ""), "centers": centers_of(c)} for c in characters
        ]
        params["v4_negative_prompt"]["use_coords"] = use_coords
        params["use_coords"] = use_coords
    # 参考图统一成"一张或多张"来处理：老的单张 ref_b64 也走这条路
    ref_items = [r for r in (refs or []) if isinstance(r, dict) and r.get("b64")]
    if not ref_items and ref_b64:
        ref_items = [{"b64": ref_b64, "type": ref_type,
                      "strength": ref_strength, "fidelity": ref_fidelity}]

    if ref_items and family != "v3":
        # 图本身不放在这里 —— 每张图作为 multipart 文件块上传（director_reference_0/1…），
        # 这里只写文件块的名字。几个数组的长度必须一致，否则服务端直接报错。
        params["director_reference_images"] = [director_ref_field(i) for i in range(len(ref_items))]
        params["director_reference_descriptions"] = [{
            "caption": {"base_caption": r.get("type", "character"), "char_captions": []},
            "legacy_uc": False,
        } for r in ref_items]
        params["director_reference_strength_values"] = [
            float(r.get("strength", 1.0)) for r in ref_items]
        params["director_reference_secondary_strength_values"] = [
            1.0 - float(r.get("fidelity", 1.0)) for r in ref_items]
        params["director_reference_information_extracted"] = [1.0] * len(ref_items)

    return {"input": prompt, "model": model_id, "action": action, "parameters": params}


def image_to_b64_png(img):
    """PIL.Image → base64 PNG 字符串。"""
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


# 精确参考的参考图必须是官方那三种画布之一：等比缩放后居中贴在黑底上。
# （NovelAI 网页端就是这么发的；直接发原图，服务端编码参考图时会失败）
DIRECTOR_REF_SIZES = ((1024, 1536), (1536, 1024), (1472, 1472))


def director_ref_field(index):
    """第 index 张参考图对应的 multipart 文件块名字。"""
    return f"director_reference_{index}"


DIRECTOR_REF_FIELD = director_ref_field(0)      # 兼容老代码：第一张


def prepare_director_reference(img):
    """参考图 → 官方形状的 PNG 字节（给 multipart 文件块用）。"""
    ratio = img.width / img.height
    tw, th = min(DIRECTOR_REF_SIZES, key=lambda s: abs(s[0] / s[1] - ratio))
    scale = min(tw / img.width, th / img.height)
    w, h = max(1, round(img.width * scale)), max(1, round(img.height * scale))
    canvas = Image.new("RGB", (tw, th), "black")
    canvas.paste(img.convert("RGB").resize((w, h), Image.Resampling.LANCZOS),
                 ((tw - w) // 2, (th - h) // 2))
    buf = io.BytesIO()
    canvas.save(buf, format="PNG")
    return buf.getvalue()
